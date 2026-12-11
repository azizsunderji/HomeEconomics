"""V4B runner: v1 themes as the news backbone, coherent clusters attached.

Why this revision exists. The v4 cluster-first run showed that embedding
clusters group by wording rather than by event: a multi-outlet news story
fragmented across entries, three single-outlet v1 themes fell out, and
single-item rescue entries padded the list. v1's wide-context call
consolidates events well but attaches social reaction weakly; the v3.1
cluster chain is the better finder of organic conversations. v4b keeps
both strengths:

  v1 conversation_themes are the news backbone. Coherent social/mixed
  clusters attach to the nearest theme and the theme is rewritten with
  them integrated. Clusters that attach to nothing become standalone
  entries. One ranked list. No rescue pass.

Pipeline (everything reusable is imported from v4_runner, v3_1_runner,
analysis/roundup_clustering and analysis/synthesize; none is modified):

  1. Scaffold: latest v1 `daily` briefing. conversation_themes kept as
     the backbone (T themes); v1's conversation_roundups dropped.
  2. Corpus -> embeddings -> HDBSCAN -> US-housing check -> sub-cluster
     by shared story -> same-author merge -> coherence gate. Identical
     call sequence to v4. No rescue pass.
  3. Attachment: embed each theme; cluster vector = centroid of its item
     embeddings; cosine to every theme + normalized-URL overlap with the
     theme's cited URLs. Attach to the best theme if
     cosine >= --attach-threshold OR url_overlap >= --attach-min-url-overlap.
  3b. Per-item relevance gate: one Haiku YES/NO call per attached item
     against the theme. NO items are dropped; a cluster that loses every
     item is detached and returned to the standalone pool.
  4. Rewrite each theme that has >= 1 attachment with ONE Opus call
     (V4B_REWRITE_PREFIX + v1 SYSTEM_PROMPT), returning a paragraphs
     list. Length / paragraph / bridge checks; at most ONE retry call;
     then keep_original. The model may also return keep_original.
     Themes with no attachments pass through untouched.
  5. Unattached (or detached) coherent clusters -> v4's
     V4_ENTRY_WRITER_PREFIX writer.
  6. Programmatic dedup across themes + standalone entries; a theme
     always beats a standalone entry.
  7. Rank with v4's formula; cap at --max-entries.
  8. Assemble / post-process / store (briefing_type daily_v4b_attach) /
     send ('[V4B SHADOW] ' subject prefix with --to).

Run:
    source ~/.pulse_dev_env
    python pulse/scripts/v4b_runner.py --no-send --no-store
    python pulse/scripts/v4b_runner.py --to aziz@home-economics.us --no-store
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "pulse" / "scripts"))

import anthropic
import numpy as np

from v3_1_runner import (  # noqa: E402
    DEFAULT_DB, OPUS_MODEL, HAIKU_MODEL,
    load_corpus_v3_1, coherence_check, merge_adjacent_clusters,
    load_historical_pool, historical_context_for_cluster,
    is_us_housing_relevant, subcluster_by_shared_story,
    _format_items_for_sonnet, _format_cluster_for_sonnet,
    load_v1_scaffold,
    _post_resend,
)
from config import corpus_lookback_hours  # noqa: E402
from analysis.roundup_clustering import (  # noqa: E402
    embed_corpus, cluster_items, Cluster, CorpusItem, MIN_CLUSTER_SIZE,
    OPENAI_EMBED_MODEL,
)
from analysis.synthesize import (  # noqa: E402
    SYSTEM_PROMPT as V1_SYSTEM_PROMPT,
    _split_sentences_for_validation,
    writer_request_kwargs, check_writer_refusal,
)
from analysis.anthropic_spend import record_usage as _record_usage, get_spend_cents  # noqa: E402
from analysis.market_rates import (  # noqa: E402  (owner, 26 Oct 2026: live rates)
    rates_prompt_block, fetch_live_rates, check_rate_mentions, notify_rate_warnings,
)

# v4 pieces reused verbatim (v4_runner.py is not modified).
from delivery.email_lunch import render_lunch_html  # noqa: E402
from delivery.own_posts import load_own_posts  # noqa: E402
from delivery.variants import make_free_variant, scrub_archive_links  # noqa: E402
from v3_1_runner import (  # noqa: E402
    get_subscribers, make_unsubscribe_url, RESEND_BATCH_LIMIT, PULSE_POSTAL_ADDRESS,
)
from v4_runner import (  # noqa: E402
    RunCostTracker, TrackedAnthropic, TrackedOpenAI,
    NEWS_SOURCES, SOCIAL_SOURCES,
    DEFAULT_MAX_ENTRIES, DEFAULT_DEDUP_THRESHOLD,
    V4_ENTRY_WRITER_PREFIX,  # noqa: F401  (the standalone writer's prompt)
    write_entry_for_cluster, _parse_json_object,
    news_outlet_name, cluster_sources, cluster_news_outlets, cluster_item_ids,
    rank_entries, entry_to_theme, postprocess_entries, build_v4_briefing,
)

logger = logging.getLogger("v4b_runner")

BRIEFING_TYPE = "daily_v4b_attach"
EMAIL_FROM = "Housing at Noon <pulse@home-economics.us>"
PRODUCT_NAME = "Housing at Noon"
OWN_DOMAINS = ("homeeconomics.substack.com", "home-economics.us", "homeeconomics.us")
SHADOW_SUBJECT_PREFIX = "[V4B SHADOW] "

DEFAULT_ATTACH_THRESHOLD = 0.55
DEFAULT_ATTACH_MIN_URL_OVERLAP = 1
THEME_ENTRY_ID_BASE = 700_000  # synthetic cluster_id for theme entries

# platforms[].name values that are social platforms rather than outlets
SOCIAL_PLATFORM_NAMES = {"twitter", "x", "bluesky", "hackernews", "hn",
                         "reddit", "threads", "mastodon", "linkedin",
                         "youtube", "tiktok"}

_MD_LINK_RE = re.compile(r"\[[^\]]*\]\((https?://[^)\s]+)\)")

# Rewrite guardrails (run 3). The prompt states the soft ceiling
# max(REWRITE_SOFT_RATIO * orig, orig + REWRITE_SOFT_SLACK); the code
# retries once above REWRITE_HARD_RATIO * orig and keeps the original if
# the retry is still over.
REWRITE_SOFT_RATIO = 1.35
REWRITE_SOFT_SLACK = 500
REWRITE_HARD_RATIO = 1.5
REWRITE_MAX_PARA_CHARS = 900
# Local forbidden-bridge check on rewrites, applied at paragraph starts
# only. Deliberately separate from synthesize.FORBIDDEN_BRIDGE_PATTERN
# (which is not edited): these four are the "bolt a sub-story on" forms
# seen in run 2 ("Separately on the GSEs, ...").
_REWRITE_BRIDGE_RE = re.compile(
    r"^\s*(?:Separately\b|In other news\b|On a related note\b|Meanwhile,)",
    re.IGNORECASE)

# Per-item relevance gate (stage 3b). Reuses the Haiku model string the
# v3.1 helpers use so analysis.anthropic_spend prices it.
GATE_MODEL = HAIKU_MODEL
GATE_THEME_SUMMARY_CHARS = 600
GATE_ITEM_BODY_CHARS = 800
GATE_SYSTEM = (
    "You check whether one collected item belongs with one entry of a daily "
    "US housing-economics briefing. Answer with a single word: YES if the "
    "item reports on, or reacts to, the same event or argument as the "
    "theme; NO if it is about a different event, data release, company, "
    "bill or argument, even if it comes from the same author or outlet or "
    "shares vocabulary with the theme. Output YES or NO and nothing else."
)


# ────────────────────────────────────────────────────────────────────────
# Rewrite prompt
# ────────────────────────────────────────────────────────────────────────

V4B_REWRITE_PREFIX = """You are REWRITING ONE existing entry of a daily housing-economics briefing so that newly attached material is integrated into it. You are not writing from scratch.
  - LONG-FORM FIRST: if the items include an author's newsletter or Substack post AND their tweets/Bluesky posts on the same point, cite the newsletter post as the source ('Conor Sen [argued](substack-url)…') and treat the social posts as reaction. Never cite a tweet in place of the same author's essay. Known identities: Bill McBride writes Calculated Risk and posts as @calculatedrisk.bsky.social on Bluesky and @BillMcBride4 on X; treat these as one voice, cite his post once, and drop the social version when it repeats the newsletter.
  - NAMED EMAIL VOICES: some items are a person's daily email (feed name like 'Leonard Steinberg (Compass)'). Leonard Steinberg is Compass's chief evangelist; his email mostly rounds up others' news and then gives his own view. Cite only his own view, as his: 'Leonard Steinberg of Compass argued that…' with NO link (his email has no public page; never link a mail.google.com address). Never attribute to him a news item he merely forwarded; cite the underlying outlet for that. His view earns a sentence when it adds a perspective the entry lacks, not every time he comments.
  - SOCIAL ATTRIBUTION: when citing a post, name the platform first: 'On X, @nickgerli1 [pushed back](url)…', 'On Bluesky, @handle [argued](url)…', 'On LinkedIn, Skylar Olsen [argued](url)…'. LinkedIn authors are display names, not @handles — never invent a handle for them. Never open with a bare @handle, and the name is never the link.
  - LINK ANCHORS: hyperlink ONLY the reporting verb, never a name or a phrase. Write 'Ned Resnikoff [argued](url) that…', 'Alex Stapp [made](url) a parallel point', 'HousingWire [reported](url)…'. Never '[Ned Resnikoff argued](url)' and never a multi-word anchor.

WHAT YOU RECEIVE:
  1. ORIGINAL THEME: an entry that was already written today from the day's news. It has a title, a summary with inline markdown links, and a `related_news_trigger` naming the dated news event it is anchored on. Treat it as correct and already edited.
  2. ATTACHED CLUSTERS: one or more small groups of items (news articles, newsletters, tweets, posts) that a clustering step judged to belong to the same story. They may add further reporting on the same event, social or newsletter reaction to it, or a closely related development.
  3. Optionally a PAST 6 DAYS context block of earlier items.

YOUR TASK: return a rewritten version of the theme in which the attached reporting and reaction are woven INTO the summary.

RULES (all are hard):
  - KEEP THE NEWS ANCHOR. The rewritten entry is still about the event named in the original `related_news_trigger`. Return that trigger unchanged (or with at most a trivial wording fix). Do not re-anchor the entry on the attached material.
  - PRESERVE THE ORIGINAL'S SUBSTANCE. Every specific number, named source, quotation and linked attribution in the original summary should survive unless the attached material directly contradicts it (then say so, with both sources linked). Do not drop the original's payment math, data points or arguments to make room. Do not delete a sentence of the original; you may tighten wording or move sentences.
  - KEEP THE ORIGINAL'S PARAGRAPH BREAKS. The original summary is split into paragraphs by blank lines. You return the rewritten summary as a JSON LIST of paragraph strings (`paragraphs`), one string per paragraph, in reading order. Every original paragraph boundary must survive as a boundary between list elements; add further elements for each new voice or data source you introduce. Never collapse the entry into one element; no element may exceed 900 characters.
  - DO NOT ADD NEW LINKS INTO THE ORIGINAL'S SENTENCES. A sentence that carries an original fact keeps only its original link(s). Put every new citation in its own new sentence. (A later URL check strips any sentence whose link cannot be verified; a new link inside an original sentence would take the original fact down with it.)
  - INTEGRATE, DO NOT APPEND. Place each attached voice where it belongs in the argument: further reporting next to the reporting it extends, reaction next to the claim it reacts to. Do NOT add a separate "reaction paragraph" or "social media responded" block at the end. The reader should not be able to tell which sentences were added.
  - CITE ONLY ALLOWED SOURCES. You may link ONLY (a) URLs already linked in the original summary or listed in its platforms, (b) URLs of items in the attached clusters, (c) `enrich_links` URLs carried by those items (use their `anchor_text` verbatim as link text), and (d) PAST 6 DAYS items when genuinely relevant, always with an explicit time stamp ("Earlier this week, ..."). No other outlets, handles or URLs. Never invent an item.
  - USE WHAT IS ATTACHED, ON MERIT. Cite an attached item when it adds a fact, a number, a named argument or a substantive disagreement. Skip attached items that merely repeat the original (say nothing about them), and skip promotional, private-correspondence or off-topic items. An attached cluster can contain an item on a different sub-story (the clustering merges same-author posts); leave such an item out rather than bolting it on as a final paragraph.
  - FIRST-SENTENCE RULE. The summary must stand alone: its first sentence restates the anchor event itself (entity, action, key number). Never open with "But", "And", "Meanwhile", "Still", "However", or any meta-statement about discourse ("The conversation...", "Voices are...", "The discourse...").
  - LENGTH CEILING (hard). The rewritten summary must be no longer than max(1.35 x the original summary's character count, the original + 500 characters). The user message states the exact ceiling in characters. Every sentence you add must add a specific fact, number, quotation or named reaction that is not already in the original; no scene-setting, no context sentences, no "the repricing is global"-style framing, no restating what the original already says in other words. If the attachments contain nothing that meets that bar, return keep_original. Keep the entry to 2-4 short paragraphs. Every paragraph obeys the SYSTEM_PROMPT rules: no paragraph longer than ~3 sentences / ~75 words; a new voice, new data source or time shift starts a new paragraph; the paragraph boundary is the transition.
  - NO BRIDGED SUB-STORIES. Never start a paragraph with "Separately", "In other news", "On a related note" or "Meanwhile,". If a paragraph would need such an opener, its content is a different story: leave it out entirely rather than bolting it on.
  - ONE RELEASE, ONE MEASURE PER PARAGRAPH (owner, 28 Oct 2026; overrides INTEGRATE where they conflict). Each paragraph covers one data release or one measure. Place an attached item only in the paragraph about the same release and measure. Never put a new-home item in an existing-home paragraph or the reverse, and never alternate between releases. If an attached item is about a different release or measure than every paragraph of the original, leave it out. Clarity beats a smooth narrative: no framing sentence that ties two releases together.
  - GOLDMAN FIRST ON ECONOMIC DATA (owner, 23 Nov 2026: Goldman should take priority over Realtor.com and other less intelligent sources when the theme covers an economic data release). If an attached item is a Goldman Sachs Research note (feed "Goldman Sachs Research" or a GS Macro Economics Research email) on the SAME data release as a paragraph, add it in that paragraph as the first of the added sentences, ahead of any Realtor.com, Zillow, Redfin or generic news item about the same release. This only orders what is attached; it is not a reason to attach or mention Goldman when no attached Goldman item matches the paragraph's release.
  - REAL ECONOMISTS ON MACRO RELEASES (owner, 11 Dec 2026: for macroeconomic data releases, "we should absolutely not be quoting people from the housing market ... like Jake Krimmel at Realtor.com ... we need to be citing real economists"). When a theme or paragraph is about a macroeconomic release or policy (CPI, PCE, unemployment, nonfarm payrolls, jobless claims, GDP, retail sales, the Fed), take the analysis ONLY from macro economists: investment-bank research (Goldman Sachs, Barclays, Citi, Bank of America, JPMorgan, Morgan Stanley, UBS, TD Securities, BMO and the like), former or current Fed, CEA, BEA, BLS and Treasury officials, established macro economists posting or writing under their own names (Jason Furman, Claudia Sahm, Ernie Tedeschi, Justin Wolfers, Robin Brooks, Torsten Slok, Employ America and people of that standing), and economists quoted by name in the New York Times, Wall Street Journal, Bloomberg, Financial Times or Reuters report on the release. Do NOT quote, cite or link housing-industry commentators on these releases: Realtor.com, Zillow, Redfin, NAR, NAHB / Eye on Housing, Bright MLS, HousingWire, mortgage lenders and brokers, brokerage or listing-site economists, whether in articles or on LinkedIn / X. Take the numbers from the primary source (BLS, BEA, the Fed) or a major news report. If no macro economist is available in the material, give the numbers without commentary; never fall back on a housing commentator. Housing-industry sources remain right for housing releases (home sales, starts, prices, rents, listings). If the original summary itself leans on a housing-industry commentator for a macro release, you may replace that commentary with an attached macro economist's (this overrides PRESERVE THE ORIGINAL'S SUBSTANCE for that sentence).
  - CITATION FORMAT. Inline `[anchor text](url)` markdown on every attributed claim; a second story from the same outlet gets its own second URL; never put square brackets inside link anchor text; pronoun chains stay tied to the linked speaker. All SYSTEM_PROMPT rules on attribution fidelity, technical precision, the privacy hard gate, no canonization and never narrating insufficient content apply.
  - TITLE. Keep the original title unless the integrated material makes a more specific, still headline-style (5-10 words) title clearly better.

IF THE ATTACHED MATERIAL IS OFF-TOPIC. If, after reading it, none of the attached items belongs with this theme (different event, different country, only superficially similar wording), do not force it in. Return {"keep_original": true, "reason": "<one specific sentence>"} and the original entry will be published unchanged.

OUTPUT: a single JSON object, no prose preamble, no markdown fences. Either
{
  "title": "<headline-style title, 5-10 words>",
  "paragraphs": ["<paragraph 1 prose with inline markdown links>", "<paragraph 2>", ...],
  "trigger": "<the original related_news_trigger, unchanged>",
  "anchor_type": "news" | "mixed"
}
or
{"keep_original": true, "reason": "..."}

`paragraphs` is a JSON array of plain strings (no blank lines inside a string, no "summary" field). The strings are joined with blank lines programmatically.

anchor_type: "mixed" when the rewritten summary integrates substantive social/newsletter argument reacting to the event; "news" when the attachments are essentially further reporting of the same event.

Do not output heat_level, platforms, topics or related_news_trigger as separate fields; those are handled programmatically. Where the SYSTEM_PROMPT below distinguishes conversation_themes from conversation_roundups, ignore that distinction: this is one entry in a single ranked list.

================================================================
ORIGINAL BRIEFING SYSTEM PROMPT (for rule reference):
================================================================

"""


# ────────────────────────────────────────────────────────────────────────
# URL helpers
# ────────────────────────────────────────────────────────────────────────

def normalize_url(u: str) -> str:
    """Strip scheme, leading www., query, fragment and trailing slash;
    lower-case the host. Empty string for empty/invalid input."""
    u = (u or "").strip()
    if not u:
        return ""
    try:
        p = urlsplit(u)
    except ValueError:
        return u.lower()
    host = (p.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = (p.path or "").rstrip("/")
    if not host:  # bare string without scheme
        return u.lower().rstrip("/")
    return f"{host}{path}"


def theme_cited_urls(theme: dict) -> list[str]:
    """Distinct raw URLs a v1 theme cites: markdown links inside the
    summary plus platforms[].url."""
    seen: dict[str, str] = {}
    for u in _MD_LINK_RE.findall(theme.get("summary") or ""):
        seen.setdefault(normalize_url(u), u)
    for p in theme.get("platforms") or []:
        u = (p or {}).get("url") or ""
        if u:
            seen.setdefault(normalize_url(u), u)
    seen.pop("", None)
    return list(seen.values())


def cluster_norm_urls(c: Cluster) -> set[str]:
    return {normalize_url(u) for u in c.all_urls if normalize_url(u)}


def theme_news_outlets(theme: dict) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for p in theme.get("platforms") or []:
        name = ((p or {}).get("name") or "").strip()
        if not name or name.lower() in SOCIAL_PLATFORM_NAMES:
            continue
        if name.lower() in seen:
            continue
        seen.add(name.lower())
        out.append(name)
    return out


def build_url_to_item_map(items: list[CorpusItem], conn: sqlite3.Connection,
                          end_dt: datetime, days: int = 7) -> dict[str, int]:
    """normalized url -> item id. Corpus items first (their URLs are
    already unwrapped), then a raw DB lookup over the past `days` as a
    fallback for URLs v1 cited from outside the 24h corpus."""
    m: dict[str, int] = {}
    start = (end_dt - timedelta(days=days)).isoformat()
    for r in conn.execute(
            "SELECT id, url FROM items WHERE published_at >= ? AND url IS NOT NULL",
            (start,)):
        n = normalize_url(r["url"])
        if n:
            m.setdefault(n, int(r["id"]))
    for it in items:  # corpus wins (unwrapped URLs, thread-merged URLs)
        if it.url:
            m[normalize_url(it.url)] = it.id
        for mid, mu in zip(it.merged_ids or [], it.merged_urls or []):
            if mu:
                m.setdefault(normalize_url(mu), mid)
    m.pop("", None)
    return m


# ────────────────────────────────────────────────────────────────────────
# Stage 3 — attachment
# ────────────────────────────────────────────────────────────────────────

def embed_themes(themes: list[dict], openai_client) -> np.ndarray:
    """Embed `theme + "\\n" + related_news_trigger + "\\n" + summary` with
    the same model as the corpus. L2-normalized."""
    if not themes:
        return np.zeros((0, 1536), dtype=np.float32)
    texts = []
    for t in themes:
        txt = "\n".join([(t.get("theme") or "").strip(),
                         (t.get("related_news_trigger") or "").strip(),
                         (t.get("summary") or "").strip()]).strip()
        texts.append((txt or " ")[:8000])
    resp = openai_client.embeddings.create(model=OPENAI_EMBED_MODEL, input=texts)
    embs = np.array([d.embedding for d in resp.data], dtype=np.float32)
    return embs / np.clip(np.linalg.norm(embs, axis=1, keepdims=True), 1e-8, None)


def cluster_centroid(c: Cluster, embs: np.ndarray, id_to_row: dict[int, int]) -> np.ndarray:
    rows = [id_to_row[it.id] for it in c.items if it.id in id_to_row]
    if not rows:
        return np.zeros(embs.shape[1], dtype=np.float32)
    v = embs[rows].mean(axis=0)
    return v / max(float(np.linalg.norm(v)), 1e-8)


def attach_clusters(clusters: list[Cluster], themes: list[dict],
                    theme_embs: np.ndarray, embs: np.ndarray,
                    id_to_row: dict[int, int],
                    threshold: float, min_url_overlap: int
                    ) -> tuple[dict[int, list[Cluster]], list[dict]]:
    """For every cluster: cosine to every theme + URL overlap with every
    theme. Candidate themes are ordered by (url_overlap, cosine) so a
    shared URL outranks wording similarity; the first candidate is the
    'best theme'. Attach there if cosine >= threshold OR
    url_overlap >= min_url_overlap. Returns (theme_idx -> clusters,
    attach_log)."""
    theme_urls = [{normalize_url(u) for u in theme_cited_urls(t)} for t in themes]
    attached: dict[int, list[Cluster]] = {}
    log: list[dict] = []
    for c in clusters:
        rec = {"cluster_id": c.cluster_id, "size": c.size,
               "first_title": (c.items[0].title or c.items[0].body or "")[:80],
               "sources": cluster_sources(c)}
        if not themes:
            rec.update({"best_theme": None, "cosine": None, "url_overlap": 0,
                        "attached": False})
            log.append(rec)
            continue
        cen = cluster_centroid(c, embs, id_to_row)
        cos = theme_embs @ cen
        curls = cluster_norm_urls(c)
        overlaps = [len(curls & tu) for tu in theme_urls]
        order = sorted(range(len(themes)),
                       key=lambda i: (-overlaps[i], -float(cos[i])))
        best = order[0]
        top_cos = int(np.argmax(cos))
        rec.update({
            "best_theme": best,
            "best_theme_title": themes[best].get("theme"),
            "cosine": round(float(cos[best]), 3),
            "url_overlap": overlaps[best],
            "top_cosine_theme": top_cos,
            "top_cosine": round(float(cos[top_cos]), 3),
            "all_cosines": [round(float(x), 3) for x in cos],
        })
        ok_cos = float(cos[best]) >= threshold
        ok_url = overlaps[best] >= min_url_overlap
        rec["attached"] = bool(ok_cos or ok_url)
        rec["attach_reason"] = ("cosine" if ok_cos else "") + \
            ("+" if ok_cos and ok_url else "") + ("url" if ok_url else "")
        if rec["attached"]:
            attached.setdefault(best, []).append(c)
        log.append(rec)
        logger.info(
            f"ATTACH cluster {c.cluster_id} n={c.size} -> T{best} "
            f"cos={rec['cosine']} url={overlaps[best]} "
            f"{'ATTACHED' if rec['attached'] else 'standalone'}")
    return attached, log


# ────────────────────────────────────────────────────────────────────────
# Stage 4 — rewrite attached themes
# ────────────────────────────────────────────────────────────────────────

def _allowed_links(theme: dict, clusters: list[Cluster],
                   historical: list[CorpusItem]) -> set[str]:
    from v3_1_runner import _ITEM_META
    allowed = {normalize_url(u) for u in theme_cited_urls(theme)}
    for c in clusters:
        allowed |= cluster_norm_urls(c)
        for it in c.items:
            for l in (_ITEM_META.get(it.id, {}).get("enrich_links") or []):
                if l.get("url"):
                    allowed.add(normalize_url(l["url"]))
    for it in historical:
        if it.url:
            allowed.add(normalize_url(it.url))
        for l in (_ITEM_META.get(it.id, {}).get("enrich_links") or []):
            if l.get("url"):
                allowed.add(normalize_url(l["url"]))
    allowed.discard("")
    return allowed


def _split_paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n{2,}", text or "") if p.strip()]


def _opus_stream_text(anthropic_client, system_prompt: str, messages: list[dict],
                      tracker: Optional[RunCostTracker]) -> str:
    """One streamed Opus call (same model, token limit and prompt caching
    as v4's writer). Usage is recorded in the spend table and tracker."""
    response_text = ""
    with anthropic_client.messages.stream(
        **writer_request_kwargs(OPUS_MODEL, 4096),
        system=[{"type": "text", "text": system_prompt,
                 "cache_control": {"type": "ephemeral"}}],
        messages=messages,
    ) as stream:
        for text in stream.text_stream:
            response_text += text
        try:
            final = stream.get_final_message()
            _record_usage(OPUS_MODEL, final.usage)
            if tracker is not None:
                tracker.add_anthropic(OPUS_MODEL, final.usage)
        except Exception:
            pass
        check_writer_refusal(stream.get_final_message(), OPUS_MODEL, "theme rewrite")
    return response_text.strip()


def _rewrite_paragraphs_from_obj(obj: dict) -> list[str]:
    """`paragraphs` list preferred; a legacy `summary` string is split on
    blank lines. Empty strings dropped; blank lines inside a list element
    are treated as further breaks."""
    paras = obj.get("paragraphs")
    out: list[str] = []
    if isinstance(paras, list):
        for p in paras:
            if isinstance(p, str):
                out.extend(_split_paragraphs(p))
    elif isinstance(obj.get("summary"), str):
        out = _split_paragraphs(obj["summary"])
    return out


_NUMBER_TOKEN_RE = re.compile(r"\$?\d[\d,]*(?:\.\d+)?%?")


def _original_numbers(text: str) -> list[str]:
    """Distinct numeric tokens ($450,000, 6.87%, 16, 2021) in the original
    summary; every one must survive the rewrite verbatim."""
    seen: list[str] = []
    for tok in _NUMBER_TOKEN_RE.findall(text or ""):
        tok = tok.rstrip(".,")
        if tok and tok not in seen:
            seen.append(tok)
    return seen


def _check_rewrite(paras: list[str], orig_summary: str, orig_paras: int) -> list[str]:
    """Violations that trigger the single retry: length over the hard
    ratio, paragraph collapse / over-long paragraph, bridged sub-story
    at a paragraph start, an original number missing. Returns
    human-readable reasons ([] = clean)."""
    reasons: list[str] = []
    orig_len = len(orig_summary or "")
    summary = "\n\n".join(paras)
    hard_ceiling = max(REWRITE_HARD_RATIO * orig_len, orig_len + REWRITE_SOFT_SLACK)
    if len(summary) > hard_ceiling:
        reasons.append(f"length {len(summary)} > hard ceiling {int(hard_ceiling)} (original {orig_len})")
    missing = [n for n in _original_numbers(orig_summary) if n not in summary]
    if missing:
        reasons.append(f"original numbers missing: {missing[:6]}")
    if orig_paras >= 2 and len(paras) < 2:
        reasons.append(f"paragraphs collapsed: original {orig_paras}, rewrite {len(paras)}")
    too_long = [i + 1 for i, p in enumerate(paras) if len(p) > REWRITE_MAX_PARA_CHARS]
    if too_long:
        reasons.append(f"paragraph(s) {too_long} over {REWRITE_MAX_PARA_CHARS} chars")
    bridged = [i + 1 for i, p in enumerate(paras) if _REWRITE_BRIDGE_RE.match(p)]
    if bridged:
        reasons.append(f"bridge opener at paragraph(s) {bridged}")
    return reasons


def rewrite_theme_with_clusters(theme: dict, clusters: list[Cluster],
                                historical: Optional[list] = None,
                                anthropic_client: Optional[anthropic.Anthropic] = None,
                                tracker: Optional[RunCostTracker] = None,
                                ) -> tuple[Optional[dict], Optional[str], dict]:
    """ONE Opus call, plus at most ONE retry call when the first answer
    breaks a length / paragraph / bridge rule. Returns
    (rewrite_dict, None, prov) on success or (None, reason, prov) when
    the model kept the original, the call failed, or the retry still
    violates a rule. `prov` always carries orig_len, rewrite_len, ratio,
    retried, retry_reasons, original_paragraphs, rewritten_paragraphs,
    opus_calls."""
    if anthropic_client is None:
        anthropic_client = anthropic.Anthropic()
    # Live 30-year / 10-year numbers + the quoting rule (owner, 26 Oct 2026).
    system_prompt = V4B_REWRITE_PREFIX + V1_SYSTEM_PROMPT + rates_prompt_block()
    historical = historical or []
    orig_summary = theme.get("summary") or ""
    orig_len = len(orig_summary)
    orig_paras = len(_split_paragraphs(orig_summary))
    ceiling = int(max(REWRITE_SOFT_RATIO * orig_len, orig_len + REWRITE_SOFT_SLACK))
    prov: dict = {"orig_len": orig_len, "rewrite_len": None, "ratio": None,
                  "retried": False, "retry_reasons": [],
                  "original_paragraphs": orig_paras, "rewritten_paragraphs": None,
                  "length_ceiling": ceiling, "opus_calls": 0}
    original = {k: theme.get(k) for k in
                ("theme", "summary", "related_news_trigger", "platforms",
                 "heat_level", "topics")}
    cluster_blocks = "\n\n".join(
        f"Cluster ID: {c.cluster_id} (size={c.size})\n{_format_cluster_for_sonnet(c)}"
        for c in clusters)
    hist_block = (
        f"\n\nPAST 6 DAYS CONTEXT (topically related items from earlier in "
        f"the week — cite ONLY when directly relevant, with explicit time "
        f"stamps like 'Earlier this week,...' or 'Tuesday,...'; ignore if "
        f"none apply):\n{_format_items_for_sonnet(historical, max_body=600)}"
        if historical else ""
    )
    user_content = (
        f"ORIGINAL THEME (already published today; keep its anchor and substance):\n"
        f"{json.dumps(original, indent=2, ensure_ascii=False)}\n\n"
        f"The original summary is {orig_len} characters in {orig_paras} "
        f"paragraph(s). HARD LENGTH CEILING for the rewritten summary: "
        f"{ceiling} characters (joined paragraphs).\n\n"
        f"ATTACHED CLUSTERS (integrate these on merit):\n{cluster_blocks}"
        f"{hist_block}\n\n"
        f"Return the rewritten entry as the JSON object described (with a "
        f"`paragraphs` list), or {{\"keep_original\": true, \"reason\": \"...\"}}."
    )
    messages: list[dict] = [{"role": "user", "content": user_content}]

    def _one_call(label: str):
        try:
            prov["opus_calls"] += 1
            return _opus_stream_text(anthropic_client, system_prompt, messages, tracker), None
        except Exception as e:
            logger.warning(f"rewrite {label} of {theme.get('theme')!r} failed: {e}")
            return None, f"opus_call_failed: {e}"

    def _parse(text: str):
        """-> (obj, paras, reason). reason set only on hard failure."""
        obj = _parse_json_object(text)
        if obj is None:
            return None, [], "unparseable_json"
        if obj.get("keep_original"):
            return obj, [], f"keep_original: {obj.get('reason') or 'no reason given'}"
        paras = _rewrite_paragraphs_from_obj(obj)
        if not paras:
            return obj, [], "missing_paragraphs"
        return obj, paras, None

    response_text, err = _one_call("call 1")
    if err:
        return None, err, prov
    obj, paras, err = _parse(response_text)
    if err:
        return None, err, prov
    prov["rewrite_len"] = len("\n\n".join(paras))
    prov["ratio"] = round(prov["rewrite_len"] / max(orig_len, 1), 3)
    prov["rewritten_paragraphs"] = len(paras)

    violations = _check_rewrite(paras, orig_summary, orig_paras)
    if violations:
        prov["retried"] = True
        prov["retry_reasons"] = violations
        prov["first_attempt"] = {"rewrite_len": prov["rewrite_len"],
                                 "ratio": prov["ratio"],
                                 "paragraphs": len(paras)}
        logger.warning(f"rewrite of {theme.get('theme')!r} violates "
                       f"{violations}; one retry")
        fix_lines = []
        if any(v.startswith("length") for v in violations):
            fix_lines.append(
                f"- Tighten the summary to UNDER {ceiling} characters (joined "
                f"paragraphs; it was {prov['rewrite_len']}). Remove every "
                f"sentence that does not add a specific fact, number, quotation "
                f"or named reaction absent from the original. Cut scene-setting "
                f"and framing sentences first. Cut ONLY sentences you added: do "
                f"not remove, shorten or merge any sentence of the original.")
        if any(v.startswith("original numbers missing") for v in violations):
            fix_lines.append(
                "- Numbers from the original summary are missing. Restore every "
                "original sentence with its figures verbatim; the original's "
                "facts are not the place to save space.")
        if any(v.startswith("paragraphs collapsed") or v.startswith("paragraph(s)")
               for v in violations):
            fix_lines.append(
                f"- Return at least {max(orig_paras, 2)} paragraphs as separate "
                f"list elements, preserving every original paragraph boundary, "
                f"and keep every element under {REWRITE_MAX_PARA_CHARS} characters "
                f"(~3 sentences).")
        if any(v.startswith("bridge opener") for v in violations):
            fix_lines.append(
                "- A paragraph starts with 'Separately' / 'In other news' / 'On a "
                "related note' / 'Meanwhile,'. That paragraph is a bolted-on "
                "sub-story: REMOVE the sub-story entirely (do not just delete the "
                "opener). Keep only material about the anchor event.")
        messages.append({"role": "assistant", "content": response_text})
        messages.append({"role": "user", "content":
                         "Your rewrite breaks these hard rules:\n"
                         + "\n".join(f"  * {v}" for v in violations)
                         + "\n\nReturn the corrected JSON object only, same schema "
                           "(`paragraphs` list), or keep_original:\n"
                         + "\n".join(fix_lines)
                         + f"\n- The hard length ceiling of {ceiling} characters "
                           f"(joined paragraphs) still applies; every original "
                           f"sentence, number and link must remain."})
        response_text, err = _one_call("retry")
        if err:
            return None, err, prov
        obj, paras, err = _parse(response_text)
        if err:
            return None, err, prov
        prov["rewrite_len"] = len("\n\n".join(paras))
        prov["ratio"] = round(prov["rewrite_len"] / max(orig_len, 1), 3)
        prov["rewritten_paragraphs"] = len(paras)
        still = _check_rewrite(paras, orig_summary, orig_paras)
        if still:
            prov["retry_still_violates"] = still
            return None, f"retry_still_violates: {'; '.join(still)}", prov

    summary = "\n\n".join(paras)
    title = (obj.get("title") or "").strip() or (theme.get("theme") or "").strip()
    trigger = obj.get("trigger")
    trigger = (trigger or "").strip() if isinstance(trigger, str) else ""
    if not trigger:
        trigger = (theme.get("related_news_trigger") or "").strip()
    anchor_type = str(obj.get("anchor_type") or "").strip().lower()
    if anchor_type not in ("news", "mixed"):
        has_social = any((it.source or "") in SOCIAL_SOURCES
                         for c in clusters for it in c.items)
        anchor_type = "mixed" if has_social else "news"

    # Guardrail: every link must come from the allowed set. A foreign
    # link means the model reached outside its inputs; keep the original.
    allowed = _allowed_links(theme, clusters, historical)
    foreign = [u for u in _MD_LINK_RE.findall(summary)
               if normalize_url(u) not in allowed]
    if foreign:
        return None, f"foreign_links: {foreign[:3]}", prov

    return {"title": title, "summary": summary, "trigger": trigger,
            "anchor_type": anchor_type,
            "original_len": orig_len,
            "rewritten_len": len(summary),
            "original_paragraphs": orig_paras,
            "rewritten_paragraphs": len(paras),
            **{k: prov[k] for k in ("orig_len", "rewrite_len", "ratio", "retried",
                                    "retry_reasons")}}, None, prov


# ────────────────────────────────────────────────────────────────────────
# Stage 3b — per-item relevance gate (Haiku)
# ────────────────────────────────────────────────────────────────────────

def item_belongs_with_theme(theme: dict, it: CorpusItem, anthropic_client,
                            ) -> tuple[Optional[bool], str]:
    """One Haiku YES/NO call. Returns (verdict, raw_answer); verdict is
    None when the call failed (caller fails open and keeps the item)."""
    user = (
        f"THEME\n"
        f"Title: {(theme.get('theme') or '').strip()}\n"
        f"Trigger: {(theme.get('related_news_trigger') or '').strip()}\n"
        f"Summary (first {GATE_THEME_SUMMARY_CHARS} chars): "
        f"{(theme.get('summary') or '')[:GATE_THEME_SUMMARY_CHARS].strip()}\n\n"
        f"ITEM\n"
        f"Source: {it.source}{(' / ' + it.feed_name) if it.feed_name else ''}"
        f"{(' / ' + it.author) if it.author else ''}\n"
        f"Title: {(it.title or '').strip()[:300]}\n"
        f"Text (first {GATE_ITEM_BODY_CHARS} chars): "
        f"{(it.body or '')[:GATE_ITEM_BODY_CHARS].strip()}\n\n"
        f"Does this item report on, or react to, the same event or argument "
        f"as this theme? Answer YES or NO."
    )
    try:
        resp = anthropic_client.messages.create(
            model=GATE_MODEL, max_tokens=4, system=GATE_SYSTEM,
            messages=[{"role": "user", "content": user}],
        )
        text = (resp.content[0].text if resp.content else "").strip().upper()
        try:
            _record_usage(GATE_MODEL, resp.usage)
        except Exception:
            pass
        return text.startswith("YES"), text[:8]
    except Exception as e:
        logger.warning(f"relevance gate failed for item {it.id}: {e}")
        return None, f"error: {e}"


def gate_attached_items(theme_idx: int, theme: dict, clusters: list[Cluster],
                        anthropic_client) -> tuple[list[Cluster], list[Cluster], list[dict], int]:
    """Check every item of every attached cluster against the theme.
    Returns (kept_clusters, detached_clusters, drop_log, n_calls).
    kept_clusters are NEW Cluster objects (same cluster_id) holding only
    YES items; a cluster with no YES item is returned in detached_clusters
    unchanged so it can go to the standalone writer."""
    kept: list[Cluster] = []
    detached: list[Cluster] = []
    drops: list[dict] = []
    n_calls = 0
    for c in clusters:
        yes_items: list[CorpusItem] = []
        for it in c.items:
            n_calls += 1
            verdict, raw = item_belongs_with_theme(theme, it, anthropic_client)
            if verdict is None or verdict:
                yes_items.append(it)
                if verdict is None:
                    logger.warning(f"GATE item {it.id} kept (fail-open): {raw}")
                continue
            rec = {"theme_index": theme_idx, "theme": theme.get("theme"),
                   "cluster_id": c.cluster_id, "item_id": it.id,
                   "source": it.source, "author": it.author,
                   "title": (it.title or it.body or "")[:120], "answer": raw}
            drops.append(rec)
            logger.info(f"GATE DROP item {it.id} [{it.source}] "
                        f"{rec['title'][:70]!r} from T{theme_idx} "
                        f"{str(theme.get('theme'))[:50]!r} (cluster {c.cluster_id})")
        if yes_items:
            kept.append(c if len(yes_items) == c.size
                        else Cluster(cluster_id=c.cluster_id, items=yes_items))
        else:
            detached.append(c)
            logger.info(f"GATE DETACH cluster {c.cluster_id} (n={c.size}) from "
                        f"T{theme_idx}: every item answered NO; back to standalone pool")
    return kept, detached, drops, n_calls


# ────────────────────────────────────────────────────────────────────────
# Paragraph restoration after post-processing
# ────────────────────────────────────────────────────────────────────────

def _para_key(text: str) -> str:
    """Comparison form: markdown links reduced to anchor text, whitespace
    collapsed. Stable across _autolink_bare_handles (which wraps a bare
    @handle in a link) and URL corrections."""
    t = re.sub(r"\[([^\]]*)\]\((?:https?://[^)\s]+)\)", r"\1", text or "")
    return re.sub(r"\s+", " ", t).strip().lower()


def restore_paragraph_breaks(pre_summary: str, post_summary: str) -> tuple[str, bool]:
    """synthesize._validate_briefing_urls rejoins a summary with single
    spaces whenever it strips a sentence, losing every paragraph break.
    Rebuild the breaks by mapping each surviving sentence back to the
    paragraph of the pre-post-processing summary it came from. Returns
    (summary, restored)."""
    pre_paras = _split_paragraphs(pre_summary)
    post_paras = _split_paragraphs(post_summary)
    if len(pre_paras) < 2 or len(post_paras) >= len(pre_paras):
        return post_summary, False
    pre_keys = [_para_key(p) for p in pre_paras]
    groups: list[list[str]] = []
    cur_idx: Optional[int] = None
    for sent in _split_sentences_for_validation(post_summary):
        k = _para_key(sent)
        idx = next((i for i, pk in enumerate(pre_keys) if k and k in pk), None)
        if not groups:
            groups.append([sent])
            cur_idx = idx
        elif idx is None or idx == cur_idx:
            groups[-1].append(sent)  # unmatched sentences stay with the current paragraph
        elif cur_idx is None:
            groups[-1].append(sent)  # first matched sentence anchors the open group
            cur_idx = idx
        else:
            groups.append([sent])
            cur_idx = idx
    rebuilt = "\n\n".join(" ".join(g) for g in groups if g)
    if len(_split_paragraphs(rebuilt)) <= len(post_paras):
        return post_summary, False
    return rebuilt, True


# ────────────────────────────────────────────────────────────────────────
# Stage 8b — callbacks to the owner's prior work, and context boxes
# (owner, 14 Oct 2026)
# ────────────────────────────────────────────────────────────────────────
# One writer call over the finished, ranked edition. It sees every entry's
# paragraphs plus, where retrieval found one, the owner's best-matching
# earlier piece (analysis/own_callbacks.py). It returns insertions only; the
# code places them, so no sentence of the written entries is touched. The
# rules below were derived from the owner's own edits to the 12 editions
# sent 28 Sep - 14 Oct 2026 (NewsAtNoon/outputs/callback_context_study.md).

MAX_CALLBACKS = 3
MAX_CONTEXT_BOXES = 2
CONTEXT_MIN_WORDS, CONTEXT_MAX_WORDS = 35, 90   # the prompt asks for 40-80

V4B_CALLBACK_CONTEXT_PROMPT = """You are finishing today's edition of Housing at Noon, a daily US housing-economics briefing written by Aziz Sunderji, who also writes the Home Economics newsletter. The entries are already written and edited. You add three kinds of thing, sparingly, and return them as insertions. You never rewrite an existing sentence.

1. CALLBACKS TO AZIZ'S PRIOR WORK
Some entries come with CANDIDATE PIECE: an earlier Home Economics article of his that a screening step picked, with its summary, the caption of one chart from it, and a one-line note on why it may fit (check that note yourself). Add a callback only when the piece's finding genuinely bears on the point the entry makes (the same mechanism, market, policy or data question), so that a reader learns something about today's news from it. A shared keyword is not enough, but a piece that gives the reader the framework, mechanism or history behind the news does qualify even when today's news runs the other way: then the sentence says how today's news fits or departs from what the piece found ("rents in Austin fell for the reasons I laid out [here]; San Francisco is now the mirror image"). At most three callbacks in the edition; one or two is typical.

How Aziz writes callbacks (from his own edits to the last twelve editions):
  - First person, one sentence (two at most), stating what the piece found: a finding with its direction, not an opinion and not a summary of the news.
  - The sentence introduces the chart, which follows on its own line, so it usually ends with a colon. The code adds the chart line; do not write it.
  - When the piece's chart is out of date, the pipeline swaps in a refreshed version and rewords the sentence to end "(my original analysis is [here](URL "free") and my updated chart is below):", so put the link in that parenthetical form whenever a chart is involved.
  - The link sits on "here" in most of his callbacks, or on a short first-person phrase ("my work has found"). The link must carry the title "free": [here](URL "free"). The link is part of the sentence's grammar ("as I wrote [here]", "(my original analysis is [here])", "I wrote about this [here]"); never a bare "[here]" tacked on after a colon or a dash, and never two colons in one sentence.
  - Keep it short: at most about 40 words. One finding, not a recap of the piece.
  - Date the finding. The piece was written on the date given with the candidate, and its numbers are from then: say "in November I found that..." or "my analysis last spring showed...", in the past tense, and never present an old figure as today's. If the entry's news contradicts or updates the piece, say so in the same sentence ("...though volumes have since fallen below trend").
  - The chart shown after the sentence may be an updated version of the piece's chart, with data newer than the piece. So state the piece's finding with its date, never quote a number "the chart shows", and do not describe the chart's period.
  - It sits in the second half of the entry, after the news and the reactions: never as the entry's first paragraph.
  His own sentences, verbatim:
    "My chart here shows the surge in transactions during the pandemic has turned into a deficit, compared to the trend (my original analysis is [here](https://homeeconomics.substack.com/p/the-housing-hangover-has-cleared "free")):"
    "Housing is not quite a luxury good in this sense, ... but [my work has found](https://homeeconomics.substack.com/p/sunderjis-paradox "free") that, within each income quintile, housing is "homothetic"—demand for it grows 1-for-1 with income."
    "My map of the exodus-of-children-from-city dynamic, from my article [here](https://homeeconomics.substack.com/p/an-exodus-of-children-from-new-york "free"):"
    "But, in most times and places, more building goes hand in hand with higher, not lower, home prices and rents, as I wrote [here](https://homeeconomics.substack.com/p/why-did-home-prices-and-rents-fall "free")."
  Use only the candidate piece's URL, exactly as given. Do not invent findings: state only what the piece's summary or chart caption says. Refer to its timing only if the date makes it true ("My article last week ..." only for a piece from the last 7-10 days).

2. CONTEXT BOXES
A context box gives readers the background they need to interpret a news item: what a program, law, ballot measure, index, institution or term is, and why it matters for the news. Aziz's example (14 Oct, on a change to the Community Reinvestment Act), verbatim:
    "The Community Reinvestment Act is a 1977 federal law, passed to counter redlining, that pushes banks to lend and invest in the communities where they take deposits, especially lower-income neighborhoods. It doesn't require any particular loan. Instead, regulators grade each bank on how well it serves those communities, and a bad grade can block the bank from merging, buying another bank or opening branches. To protect their grades, banks put money into activities that count toward the score, such as affordable housing."
  Pattern: what it is (with when and why it was created, if that matters) -> what it does and how it works -> the link to today's news. Elsewhere he glosses terms in a few words ("KB Home, the 7th-largest single-family builder"; "Ed Glaeser, the godfather of YIMBYism"; "Section 9 (public housing, deeply underfunded)").
  Rules: at most two boxes in the edition, at most one per entry; 40 to 80 words each; plain, factual background that a non-specialist needs and the entry does not already give; no opinion, no news from today, no first person, no links, no numbers you are not sure of (a wrong fact is worse than no box). Choose the items where most readers would not know the thing being discussed (a statute by name or acronym, a numbered ballot question, a little-known index or agency program); prefer higher-ranked entries. Never add one for something every reader knows (the Fed, mortgage rates, Zillow). Place it right after the paragraph that first mentions the thing.

3. PULL QUOTES
Some entries come with SOURCE TEXTS: the text of items the entry is built on, each with an item number. A pull quote sets a named person's own words apart from the entry. Rules: only a sentence or two (15 to 60 words) copied verbatim, character for character, from one source text, from inside quotation marks there, spoken or written by a person the source names (not a headline, not the outlet's own paraphrase or summary, not an unnamed spokesperson). Choose words that are vivid or carry the argument, and that the entry introduces that person for. At most two pull quotes in the edition, at most one per entry; none is often right. Place it right after the paragraph that first introduces that person. Give the attribution as plain text, "Name, Organisation" (the organisation only if the source gives it); the code links the name to the source item. Copy the words exactly; do not add quotation marks, ellipses or brackets, and do not join pieces that are not next to each other in the source.

OUTPUT: a single JSON object, no preamble, no markdown fences:
{
  "callbacks": [{"rank": <entry rank>, "after_paragraph": <1-based paragraph number>, "mode": "append" | "new_paragraph", "text": "<the sentence with the [anchor](URL \\"free\\") link>", "why": "<one line: the point in the entry the piece bears on>"}],
  "context_boxes": [{"rank": <entry rank>, "after_paragraph": <1-based paragraph number>, "text": "<40-80 words>"}],
  "pull_quotes": [{"rank": <entry rank>, "after_paragraph": <1-based paragraph number>, "item": <source item number>, "text": "<the verbatim words>", "attribution": "<Name, Organisation>"}]
}
"append" adds the callback to the end of that paragraph; "new_paragraph" puts it in a paragraph of its own after it. The chart line goes right after. Empty lists are fine and often right.
"""

# Pull quotes (owner, 20 Oct 2026): a third kind of insertion. At most MAX_PULL_QUOTES per edition, one
# per entry, 15-60 words, verbatim from a source item's text (checked in code after whitespace and
# straight/curly-quote normalisation; dropped and logged otherwise), rendered as a "::: quote" fence.
MAX_PULL_QUOTES = 2
QUOTE_MIN_WORDS, QUOTE_MAX_WORDS = 15, 60
QUOTE_SOURCE_CHARS = 3000          # per source text shown to the writer
QUOTE_SOURCE_TOTAL_CHARS = 60000   # all source texts in one call
_QUOTED_SPAN_RE = re.compile(r"[“\"][^“”\"]{40,}[”\"]")


def _norm_quote(s: str) -> str:
    """Whitespace collapsed, curly quotes and apostrophes made straight, case folded."""
    s = (s or "").translate(str.maketrans({"“": '"', "”": '"', "„": '"', "″": '"',
                                           "‘": "'", "’": "'", "‚": "'", "′": "'", " ": " "}))
    return " ".join(s.split()).casefold()


def _quote_is_verbatim(quote: str, source: str) -> bool:
    """The quote, without wrapping quotation marks or its final punctuation, is a substring of the source."""
    q = _norm_quote(quote).strip(" \"'")
    q = re.sub(r"[.,;:!?]+$", "", q).strip()
    return bool(q) and q in _norm_quote(source)


def _quote_sources(entries: list[dict], item_text) -> dict[int, list[dict]]:
    """entry idx -> the source texts shown to the writer for pull quotes: items of the entry whose body
    holds at least one quoted passage of 40+ characters, rank order, capped in total."""
    out: dict[int, list[dict]] = {}
    if item_text is None:
        return out
    total = 0
    for i, e in enumerate(entries):
        for iid in (e.get("item_ids") or [])[:6]:
            it = item_text(iid)
            body = (it or {}).get("body") or ""
            if not _QUOTED_SPAN_RE.search(body):
                continue
            if total >= QUOTE_SOURCE_TOTAL_CHARS:
                return out
            text = body[:QUOTE_SOURCE_CHARS]
            total += len(text)
            out.setdefault(i, []).append({"item": iid, "author": it.get("author") or "", "url": it.get("url") or "", "text": text})
    return out



def _word_updated_chart(sent: str, url: str) -> str:
    """Owner, 16 Oct 2026: when the chart shown is a refreshed or rebuilt version rather than the one in the original
    piece, the callback must say so. Target form: "... (my original analysis is [here](URL "free") and my updated chart
    is below):". A writer's link placed elsewhere in the sentence stays (it already points at the original analysis)
    and the sentence gets "; my updated chart is below:" appended."""
    if "updated chart is below" in sent:
        return sent
    link = f'[here]({url} "free")'
    url_re = re.escape(url) + r"(?:\s+\"[^\"]*\")?"
    # "(my original analysis is [here](URL "free"))" or "([here](URL))" at the end of the sentence
    pat = re.compile(r"\(\s*(?:my original analysis is\s+|see\s+)?\[[^\]]+\]\(" + url_re + r"\)\s*\)\s*[.:]*\s*$")
    if pat.search(sent):
        return pat.sub(lambda _m: f"(my original analysis is {link} and my updated chart is below):", sent.rstrip())
    out = re.sub(r"[.:,;]*\s*$", "", sent.rstrip())
    return f"{out}; my updated chart is below:"

def _summary_paragraphs(summary: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n{2,}", summary or "") if p.strip()]


def _md_link_urls(text: str) -> list[str]:
    return re.findall(r"\]\((https?://[^)\s]+)", text or "")


_CALLBACK_PHRASE_RE = re.compile(
    r"\b(I (?:found|showed|wrote|argued|laid out|documented|noted|looked at|made the case)|"
    r"my (?:analysis|work|piece|article|chart|research)(?: has)?(?: found| showed| shows)?)\b")


def _add_callback_link(sent: str, url: str) -> str:
    """Put the piece's link on the first first-person phrase of a callback sentence that has none;
    failing that, append '(my analysis is [here](url "free"))' before a trailing colon."""
    m = _CALLBACK_PHRASE_RE.search(sent)
    if m:
        return sent[:m.start()] + f'[{m.group(0)}]({url} "free")' + sent[m.end():]
    body = sent.rstrip()
    tail = ""
    if body.endswith(":"):
        body, tail = body[:-1].rstrip(), ":"
    body = body.rstrip(".")
    return f'{body} (my analysis is [here]({url} "free")){tail or "."}'


def add_callbacks_and_context(entries: list[dict], as_of: str, oai, anthropic_client,
                              tracker: Optional[RunCostTracker] = None, item_text=None) -> dict:
    """Retrieval (analysis/own_callbacks) then one writer call; applies at most MAX_CALLBACKS
    callbacks (each followed by the piece's chart as ![caption](url) on its own line), at most
    MAX_CONTEXT_BOXES context boxes (::: context ... :::) and at most MAX_PULL_QUOTES pull quotes
    (::: quote ... -- attribution ... :::) to the entries' summaries in place. `item_text(id)` returns
    {"author", "title", "body"} for a corpus item; without it no pull quotes are offered.
    Non-fatal: any failure leaves the entries as they were. Returns a log for _v4b_meta."""
    from analysis.own_callbacks import find_callbacks, recent_callback_slugs, resolve_callback_chart
    log: dict = {"as_of": as_of, "retrieval": [], "applied_callbacks": [], "applied_context": [],
                 "applied_quotes": [], "rejected": []}
    # owner, 22 Oct 2026: "You've put in the mortgage payments versus higher home prices driving higher affordability
    # costs repeatedly in every edition this week." Pieces used in the last 10 sent editions are never picked.
    try:
        recent, log["recent_usage"] = recent_callback_slugs(as_of)
    except Exception as ex:  # noqa: BLE001
        recent, log["recent_usage"] = set(), {"error": str(ex)[:300]}
    matches, rlog = find_callbacks(entries, oai, as_of, anthropic_client, recent_slugs=recent)
    log["retrieval"] = rlog
    try:
        qsources = _quote_sources(entries, item_text)
    except Exception as ex:  # noqa: BLE001  (pull quotes are optional; never lose the pass over them)
        logger.warning(f"pull-quote sources not loaded: {ex}")
        qsources = {}
    blocks = []
    for i, e in enumerate(entries):
        paras = _summary_paragraphs(e.get("summary"))
        b = {"rank": e.get("rank", i + 1), "title": e.get("title"),
             "paragraphs": {str(k + 1): p for k, p in enumerate(paras)}}
        m = matches.get(i)
        if m:
            b["CANDIDATE PIECE"] = {"title": m["title"], "date": m["date"], "url": m["url"], "fit": m["reason"],
                                    "summary": m["summary"], "chart_caption": m["chart"]["caption"]}
        if qsources.get(i):
            b["SOURCE TEXTS"] = qsources[i]
        blocks.append(b)
    user = (f"Today is {as_of}. The edition's entries, in rank order (paragraphs numbered):\n\n"
            + json.dumps(blocks, indent=1, ensure_ascii=False)
            + "\n\nReturn the JSON object with your callbacks, context boxes and pull quotes.")
    text = _opus_stream_text(anthropic_client, V4B_CALLBACK_CONTEXT_PROMPT + rates_prompt_block(),
                             [{"role": "user", "content": user}], tracker)
    obj = _parse_json_object(text) or {}
    by_rank = {e.get("rank", i + 1): (i, e) for i, e in enumerate(entries)}
    inserts: dict[int, list[tuple[int, str, str]]] = {}   # entry idx -> [(after_para, mode, block)]

    cbs = [c for c in (obj.get("callbacks") or []) if isinstance(c, dict)]
    cbs.sort(key=lambda c: -(matches.get(by_rank.get(c.get("rank"), (-1, None))[0], {}).get("score") or 0))
    seen_entries: set[int] = set()
    used_pieces: set[str] = set()   # one use per own piece per edition (owner, 3 Dec 2026)
    for c in cbs:
        idx, e = by_rank.get(c.get("rank"), (None, None))
        m = matches.get(idx) if idx is not None else None
        sent = str(c.get("text") or "").strip()
        why = None
        if m is None:
            why = "no candidate piece for that entry"
        elif idx in seen_entries:
            why = "second callback in one entry"
        elif m["slug"] in used_pieces:
            why = f"piece {m['slug']} already used elsewhere in this edition"
        elif len(log["applied_callbacks"]) >= MAX_CALLBACKS:
            why = f"over the edition cap of {MAX_CALLBACKS}"
        elif not re.search(r"\b(?:I|my|My|me)\b", sent):
            why = "not in the first person"
        elif re.search(r"[:\u2014-]\s*\[here\]", sent) or re.sub(r"\]\([^)]*\)", "]", sent).rstrip().rstrip(":").count(":") > 1:
            why = "bare [here] after a colon or dash, or more than one internal colon"
        else:
            urls = _md_link_urls(sent)
            if not urls:
                sent = _add_callback_link(sent, m["url"])
                urls = _md_link_urls(sent)
            if [u for u in urls if u.rstrip("/") != m["url"].rstrip("/")]:
                why = f"links other than the candidate piece: {urls}"
        if why:
            log["rejected"].append({"kind": "callback", "rank": c.get("rank"), "text": sent, "reason": why})
            continue
        # every own-work link carries the "free" title (stays live in the free edition)
        sent = re.sub(r"\]\(" + re.escape(m["url"]) + r"(?:\s+\"[^\"]*\")?\)", f'](' + m["url"] + ' "free")', sent)
        paras = _summary_paragraphs(e.get("summary"))
        after = min(max(int(c.get("after_paragraph") or len(paras)), 2 if len(paras) >= 2 else 1), len(paras))
        # owner, 16 Oct 2026: an out-of-date time-series chart is refreshed first (server updater); if no current
        # chart can be had, the sentence goes in without one
        chart, chart_why = resolve_callback_chart(m, as_of)
        if chart is None:
            # owner, 19 Oct 2026: the writer may pre-shape the sentence for a refreshed chart; with no chart to show,
            # drop that clause rather than reject the whole callback or leave a promise the email cannot keep
            sent = re.sub(r"\s+and my updated (?:chart|map|graph) is below(?=\s*\))", "", sent, flags=re.I)
            sent = re.sub(r";\s*my updated (?:chart|map|graph) is below\s*:?\s*$", ".", sent, flags=re.I)
            if re.search(r"\b(?:my|this|the|that) (?:\w+ )?(?:chart|map|graph)\b|\b(?:chart|map|graph) (?:here|below)\b", sent, re.I):
                log["rejected"].append({"kind": "callback", "rank": c.get("rank"), "text": sent,
                                        "reason": f"points at a chart that cannot be shown ({chart_why})"})
                continue
            sent = re.sub(r":\s*$", ".", sent.rstrip())
            img = ""
        else:
            img = f'![{chart["caption"].replace("[", "(").replace("]", ")")}]({chart["url"]})'
            if chart.get("updated"):
                sent = _word_updated_chart(sent, m["url"])
        mode = "append" if c.get("mode") == "append" else "new_paragraph"
        block = (sent + ("\n\n" + img if img else "")) if mode == "new_paragraph" else sent + "\x00" + img
        inserts.setdefault(idx, []).append((after, mode, block))
        seen_entries.add(idx)
        used_pieces.add(m["slug"])
        log["applied_callbacks"].append({"rank": c.get("rank"), "title": e.get("title"), "piece": m["slug"],
                                         "score": m["score"], "after_paragraph": after, "mode": mode,
                                         "text": sent, "chart": m["chart"], "chart_shown": chart["url"] if chart else None,
                                         "chart_why": chart_why, "why": c.get("why")})

    ctx_entries: set[int] = set()
    for c in [c for c in (obj.get("context_boxes") or []) if isinstance(c, dict)]:
        idx, e = by_rank.get(c.get("rank"), (None, None))
        body = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", str(c.get("text") or "")).strip()   # no links in boxes
        body = re.sub(r"\s*\n+\s*", " ", body)
        n_words = len(body.split())
        why = None
        if e is None:
            why = "unknown rank"
        elif idx in ctx_entries:
            why = "second box in one entry"
        elif len(log["applied_context"]) >= MAX_CONTEXT_BOXES:
            why = f"over the edition cap of {MAX_CONTEXT_BOXES}"
        elif not CONTEXT_MIN_WORDS <= n_words <= CONTEXT_MAX_WORDS:
            why = f"{n_words} words (allowed {CONTEXT_MIN_WORDS}-{CONTEXT_MAX_WORDS})"
        elif ":::" in body:
            why = "box marker inside the text"
        if why:
            log["rejected"].append({"kind": "context", "rank": c.get("rank"), "text": body, "reason": why})
            continue
        paras = _summary_paragraphs(e.get("summary"))
        after = min(max(int(c.get("after_paragraph") or 1), 1), len(paras))
        inserts.setdefault(idx, []).append((after, "new_paragraph", f"::: context\n{body}\n:::"))
        ctx_entries.add(idx)
        log["applied_context"].append({"rank": c.get("rank"), "title": e.get("title"), "after_paragraph": after,
                                       "words": n_words, "text": body})

    # pull quotes (owner, 20 Oct 2026): verbatim from the named source item, else dropped and logged
    pq_entries: set[int] = set()
    for c in [c for c in (obj.get("pull_quotes") or []) if isinstance(c, dict)]:
        idx, e = by_rank.get(c.get("rank"), (None, None))
        qt = re.sub(r"\s+", " ", str(c.get("text") or "")).strip()
        if len(qt) > 1 and qt[0] in "\"“" and qt[-1] in "\"”":
            qt = qt[1:-1].strip()
        who = re.sub(r"\s+", " ", str(c.get("attribution") or "")).strip().lstrip("-— ").strip()
        who = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", who).replace("[", "").replace("]", "")   # plain; the code adds the one link
        n_words = len(qt.split())
        try:
            iid = int(c.get("item"))
        except (TypeError, ValueError):
            iid = None
        src = next((s for s in qsources.get(idx, []) if s["item"] == iid), None) if idx is not None else None
        full = (item_text(iid) or {}) if (src and item_text) else {}
        source_text = (full.get("body") or src["text"]) if src else ""
        name = who.split(",")[0].strip()
        why = None
        if e is None:
            why = "unknown rank"
        elif idx in pq_entries:
            why = "second quote in one entry"
        elif len(log["applied_quotes"]) >= MAX_PULL_QUOTES:
            why = f"over the edition cap of {MAX_PULL_QUOTES}"
        elif not QUOTE_MIN_WORDS <= n_words <= QUOTE_MAX_WORDS:
            why = f"{n_words} words (allowed {QUOTE_MIN_WORDS}-{QUOTE_MAX_WORDS})"
        elif src is None:
            why = f"item {c.get('item')} is not one of that entry's source texts"
        elif not _quote_is_verbatim(qt, source_text):
            why = f"not verbatim in item {iid}"
        elif len(name.split()) < 2 or _norm_quote(name.split()[-1]) not in _norm_quote(source_text):
            why = f"attribution {who!r} does not name a person found in item {iid}"
        elif ":::" in qt or ":::" in who or "\n" in who:
            why = "fence marker inside the text"
        if why:
            log["rejected"].append({"kind": "quote", "rank": c.get("rank"), "text": qt, "attribution": who, "reason": why})
            logger.info(f"pull quote for #{c.get('rank')} dropped: {why}")
            continue
        qt = re.sub(r",\s*$", ".", qt)   # a quote cut before "she said" ends on a comma in the source
        paras = _summary_paragraphs(e.get("summary"))
        after = min(max(int(c.get("after_paragraph") or 1), 1), len(paras))
        # owner, 20 Oct 2026: the speaker's name links to the source the quote was verified against. The
        # writer's own "url", if any, is not trusted: the link is always the verified item's URL.
        src_url = (full.get("url") or src.get("url") or "").strip()
        who_md = who
        if re.match(r"https?://\S+$", src_url) and ")" not in src_url:
            rest = who[len(name):]
            who_md = f"[{name}]({src_url}){rest}"
        else:
            log["rejected"].append({"kind": "quote_link", "rank": c.get("rank"), "attribution": who,
                                    "reason": f"item {iid} has no usable URL ({src_url!r}); attribution left unlinked"})
        inserts.setdefault(idx, []).append((after, "new_paragraph", f"::: quote\n{qt}\n-- {who_md}\n:::"))
        pq_entries.add(idx)
        log["applied_quotes"].append({"rank": c.get("rank"), "title": e.get("title"), "after_paragraph": after,
                                      "item": iid, "words": n_words, "text": qt, "attribution": who,
                                      "url": src_url})

    def _order(t: tuple, ins: list) -> float:
        # at one position: a context box is placed first, so an appended callback's chart stays right
        # under its sentence; a pull quote goes last, so it lands right under the paragraph that
        # introduces the speaker (or under the chart of a callback appended to that paragraph)
        if t[2].startswith("::: context"):
            return 1
        if t[2].startswith("::: quote"):
            return 0.5 if any(o[0] == t[0] and o[1] == "append" and o[2].split("\x00")[-1] for o in ins) else -1
        return 0

    for idx, ins in inserts.items():
        e = entries[idx]
        paras = _summary_paragraphs(e.get("summary"))
        # insert from the bottom so earlier paragraph numbers stay valid
        for after, mode, block in sorted(ins, key=lambda t: (t[0], _order(t, ins)), reverse=True):
            if mode == "append":
                sent, img = block.split("\x00")
                paras[after - 1] = paras[after - 1].rstrip() + " " + sent
                if img:
                    paras.insert(after, img)
            else:
                paras.insert(after, block)
        e["summary"] = "\n\n".join(paras)
    return log


# ────────────────────────────────────────────────────────────────────────
# Entries
# ────────────────────────────────────────────────────────────────────────

def make_theme_entry(idx: int, theme: dict, attached: list[Cluster],
                     rewrite: Optional[dict], rewrite_status: str,
                     url_to_item: dict[str, int], attach_log_entries: list[dict]
                     ) -> dict:
    cited = theme_cited_urls(theme)
    theme_item_ids: list[int] = []
    unmatched: list[str] = []
    for u in cited:
        iid = url_to_item.get(normalize_url(u))
        if iid is None:
            unmatched.append(u)
        elif iid not in theme_item_ids:
            theme_item_ids.append(iid)

    attached_ids: list[int] = []
    for c in attached:
        for iid in cluster_item_ids(c):
            if iid not in attached_ids:
                attached_ids.append(iid)
    total_attached_items = sum(c.size for c in attached)

    sources = Counter()
    for c in attached:
        sources.update(cluster_sources(c))
    outlets = list(theme_news_outlets(theme))
    seen = {o.lower() for o in outlets}
    for c in attached:
        for o in cluster_news_outlets(c):
            if o.lower() not in seen:
                seen.add(o.lower())
                outlets.append(o)

    if rewrite is not None:
        title, summary = rewrite["title"], rewrite["summary"]
        trigger, anchor_type = rewrite["trigger"], rewrite["anchor_type"]
    else:
        title = (theme.get("theme") or "").strip()
        summary = (theme.get("summary") or "").strip()
        trigger = (theme.get("related_news_trigger") or "").strip() or None
        anchor_type = "news"

    return {
        "title": title,
        "summary": summary,
        "trigger": trigger,
        "anchor_type": anchor_type,
        "origin": "theme+attached" if attached else "theme",
        "v1_theme_index": idx,
        "v1_theme_title": theme.get("theme"),
        "attached_cluster_ids": [c.cluster_id for c in attached],
        "attach_log": attach_log_entries,
        "rewrite_status": rewrite_status,
        "item_ids": theme_item_ids + [i for i in attached_ids if i not in theme_item_ids],
        "theme_item_ids": theme_item_ids,
        "attached_item_ids": attached_ids,
        "v1_cited_urls": cited,
        "unmatched_urls": unmatched,
        "sources": dict(sources),
        "news_outlets": outlets,
        "n_news_sources": len(outlets),
        # size = distinct cited URLs in the v1 theme + attached items
        "cluster_size": len(cited) + total_attached_items,
        "cluster_id": THEME_ENTRY_ID_BASE + idx,
    }


def make_cluster_entry(entry: dict, c: Cluster, attach_rec: dict) -> dict:
    outlets = cluster_news_outlets(c)
    entry.update({
        "item_ids": cluster_item_ids(c),
        "sources": cluster_sources(c),
        "news_outlets": outlets,
        "n_news_sources": len(outlets),
        "cluster_id": c.cluster_id,
        "cluster_size": c.size,
        "origin": "cluster",
        "v1_theme_index": None,
        "attached_cluster_ids": [],
        "attach_log": [attach_rec],
        "rewrite_status": None,
    })
    return entry


def theme_entry_to_theme(e: dict, theme: dict, attached: list[Cluster]) -> dict:
    """Render-shape mirror for a theme-based entry: v1's platform badges
    kept, plus one badge per new outlet / social platform found in the
    attached clusters."""
    platforms = [dict(p) for p in (theme.get("platforms") or []) if p]
    seen = {(p.get("name") or "").lower() for p in platforms}
    for c in attached:
        for it in c.items:
            src = (it.source or "").lower()
            name = news_outlet_name(it) if src in NEWS_SOURCES else src
            if not name or name.lower() in seen:
                continue
            seen.add(name.lower())
            platforms.append({"name": name, "reply_count": 0,
                              "sentiment": "neutral", "url": it.url or ""})
    return {
        "theme": e["title"],
        "summary": e["summary"],
        "related_news_trigger": e.get("trigger") or "",
        "platforms": platforms,
        "heat_level": theme.get("heat_level") or "medium",
        "topics": list(theme.get("topics") or []),
        "_v4_rank": e["rank"],
        "_v4_cluster_id": e["cluster_id"],
        "_v4b_origin": e["origin"],
    }


# ────────────────────────────────────────────────────────────────────────
# Stage 6 — dedup (theme always beats standalone)
# ────────────────────────────────────────────────────────────────────────

def dedup_entries_v4b(entries: list[dict], threshold: float,
                      openai_client=None) -> tuple[list[dict], list[dict]]:
    """Same embedding and pairing as v4_runner.dedup_entries; the loser
    is chosen by (is_theme, cluster_size, n_news_sources, earlier index)
    so a theme-based entry never loses to a standalone cluster."""
    if len(entries) < 2:
        return entries, []
    pseudo = [CorpusItem(id=i, source="entry", url="", title=e["title"],
                         body=e["summary"], author="", published_at="",
                         feed_name="")
              for i, e in enumerate(entries)]
    embs = embed_corpus(pseudo, openai_client=openai_client)
    sims = embs @ embs.T
    n = len(entries)
    pairs = sorted(((float(sims[i, j]), i, j)
                    for i in range(n) for j in range(i + 1, n)
                    if sims[i, j] >= threshold), reverse=True)
    alive = [True] * n
    log: list[dict] = []

    def key(k: int):
        e = entries[k]
        return (1 if e["origin"] != "cluster" else 0,
                e["cluster_size"], e["n_news_sources"], -k)

    for score, i, j in pairs:
        if not (alive[i] and alive[j]):
            continue
        loser, winner = (j, i) if key(j) < key(i) else (i, j)
        alive[loser] = False
        log.append({"score": round(score, 3),
                    "kept": entries[winner]["title"],
                    "kept_id": entries[winner]["cluster_id"],
                    "kept_origin": entries[winner]["origin"],
                    "dropped": entries[loser]["title"],
                    "dropped_id": entries[loser]["cluster_id"],
                    "dropped_origin": entries[loser]["origin"]})
        logger.info(f"DEDUP cos={score:.3f}: kept {entries[winner]['title'][:60]!r} "
                    f"({entries[winner]['origin']}) / dropped "
                    f"{entries[loser]['title'][:60]!r} ({entries[loser]['origin']})")
    return [e for k, e in enumerate(entries) if alive[k]], log


# ────────────────────────────────────────────────────────────────────────
# Send
# ────────────────────────────────────────────────────────────────────────

def _protect_own_links(html: str) -> tuple[str, dict]:
    """make_free_variant walls every external href. Links to our own
    domains (the From Home Economics section, Pro Map) must survive in
    the free edition, so swap them for placeholders first and restore
    after walling. variants.py is not modified."""
    keep: dict = {}

    def _sub(m):
        href = m.group(1)
        if any(d in href for d in OWN_DOMAINS):
            key = f"__OWNLINK_{len(keep)}__"
            keep[key] = href
            return f'href="{key}"'
        return m.group(0)

    return re.sub(r'href="([^"]+)"', _sub, html), keep


def _restore_own_links(html: str, keep: dict) -> str:
    for key, href in keep.items():
        html = html.replace(f'href="{key}"', f'href="{href}"')
    return html


def _render_lunch_variants(v4b: dict) -> tuple[str, str, str]:
    """Housing at Noon premium + free variants. Premium: every entry,
    working links (archive.ph scrubbed). Free: tiered render (banner,
    top-N entries, withheld list) with every external link walled, except
    links to our own domains."""
    premium_html, top, _n = render_lunch_html(v4b, tier="premium")
    premium_html = scrub_archive_links(premium_html)
    free_raw, _t, _n2 = render_lunch_html(v4b, tier="free")
    free_raw = scrub_archive_links(free_raw)
    protected, keep = _protect_own_links(free_raw)
    free_html = _restore_own_links(make_free_variant(protected), keep)
    return premium_html, free_html, top or ""


def _noon_date_str() -> str:
    """'Thursday, September 3, 2026' in US Eastern time, matching the masthead."""
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/New_York")).strftime("%A, %B %-d, %Y")


def _lunch_subject(top_title: str | None = None) -> str:
    """Subject is date-based by the owner's decision: 'Housing at Noon: <date>'.
    top_title is accepted for call-site compatibility and ignored."""
    return f"{PRODUCT_NAME}: {_noon_date_str()}"


def _lunch_footer(html: str, unsub_url: str | None) -> str:
    """Compliance footer (visible unsubscribe + postal address) for News
    at Noon. Same placement and rules as v3_1_runner._with_unsub_footer,
    with the product name changed and no border line."""
    parts = []
    if unsub_url:
        parts.append(f'<a href="{unsub_url}" style="color:#888888;">Unsubscribe</a>')
    if PULSE_POSTAL_ADDRESS:
        parts.append(PULSE_POSTAL_ADDRESS)
    if not parts:
        return html
    footer = (
        '<div style="max-width:600px;margin:24px auto 0;padding:16px 0 24px;'
        'font-size:12px;color:#888888;text-align:center;">'
        f"You&rsquo;re receiving {PRODUCT_NAME} at this address. "
        + " &middot; ".join(parts) + "</div>"
    )
    idx = html.lower().rfind("</body>")
    return html[:idx] + footer + html[idx:] if idx != -1 else html + footer


def send_v4b_shadow_email(v4b: dict, to: str, source_v1_id: int,
                          tier: str = "premium") -> bool:
    api_key = os.environ.get("RESEND_API_KEY", "")
    if not api_key:
        logger.error("RESEND_API_KEY not set")
        return False
    premium_html, free_html, top = _render_lunch_variants(v4b)
    html = _lunch_footer(premium_html if tier == "premium" else free_html, None)
    entries = v4b.get("entries") or []
    n_theme = sum(1 for e in entries if e["origin"] != "cluster")
    subject = (f"{SHADOW_SUBJECT_PREFIX}{_lunch_subject(top)} "
               f"| {len(entries)} entries ({n_theme} theme, "
               f"{len(entries) - n_theme} standalone) | {tier} | vs v1 #{source_v1_id}")
    ok = _post_resend(api_key, "https://api.resend.com/emails",
                      {"from": EMAIL_FROM, "to": [to],
                       "subject": subject, "html": html})
    if ok:
        logger.info(f"v4b shadow email sent to {to}: {subject}")
    return ok


def send_lunch_to_subscribers(v4b: dict, source_v1_id: int) -> bool:
    """Subscriber-mode send, mirroring v3_1_runner.send_v3_email_to_subscribers
    but with the Housing at Noon template and footer. Free tier gets the
    tiered/walled variant, premium gets working links. Not exercised in
    shadow mode."""
    api_key = os.environ.get("RESEND_API_KEY", "")
    if not api_key:
        logger.error("RESEND_API_KEY not set")
        return False
    subscribers = get_subscribers()
    premium_html, free_html, top = _render_lunch_variants(v4b)
    subject = _lunch_subject(top)
    emails: list[dict] = []
    n_premium = n_free = 0
    for sub in subscribers:
        premium = bool(sub.get("premium"))
        unsub_url = make_unsubscribe_url(sub["user_id"]) if sub.get("user_id") else None
        if sub.get("user_id") and not unsub_url:
            logger.warning(f"no unsubscribe URL for user {sub['user_id']} "
                           f"(PULSE_UNSUB_SECRET missing?)")
        msg = {"from": EMAIL_FROM, "to": [sub["email"]], "subject": subject,
               "html": _lunch_footer(premium_html if premium else free_html, unsub_url)}
        if unsub_url:
            msg["headers"] = {"List-Unsubscribe": f"<{unsub_url}>",
                              "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
        if premium:
            n_premium += 1
        else:
            n_free += 1
        emails.append(msg)
    chunks = [emails[i:i + RESEND_BATCH_LIMIT]
              for i in range(0, len(emails), RESEND_BATCH_LIMIT)]
    sent = 0
    for chunk in chunks:
        if _post_resend(api_key, "https://api.resend.com/emails/batch", chunk):
            sent += len(chunk)
        else:
            logger.error(f"batch of {len(chunk)} failed")
    logger.info(f"{PRODUCT_NAME} sent: {sent}/{len(emails)} "
                f"({n_premium} premium, {n_free} free)")
    return sent > 0


# ────────────────────────────────────────────────────────────────────────
# main
# ────────────────────────────────────────────────────────────────────────

def _opus_cents(tracker: RunCostTracker) -> float:
    return tracker.anthropic[OPUS_MODEL]["microcents"] / 100 if OPUS_MODEL in tracker.anthropic else 0.0


def _set_writer_model(model: str) -> None:
    """Point every writer call (v4b rewrites, v4 standalone entries, v3.1 helpers, the v1
    synthesis) at `model`. Each module reads its own OPUS_MODEL/MODEL global at call time."""
    global OPUS_MODEL
    import v3_1_runner
    import v4_runner
    import analysis.synthesize as _synth
    OPUS_MODEL = model
    v3_1_runner.OPUS_MODEL = model
    v4_runner.OPUS_MODEL = model
    _synth.MODEL = model


# A stranded article is carried over only when it is about something other than the story its removed theme
# repeated: cosine(article title + opening, the earlier entry's title + first paragraph) below this. Calibrated on the
# 31 stranded articles of the 8 Dec first draft (scripts 87-88 in OVH/2026_12_04_NoonPayrolls): the NYT A.I.-permits
# story scored 0.465 against the data-center theme; articles on the repeated stories themselves (Fed hike coverage,
# the Zillow forecast, the BAAJA signing, Krugman on the shrinking workforce) scored 0.54-0.87. Ten of the 31 passed.
STRANDED_MAX_COS = 0.50


def resolve_stranded_items(conn: sqlite3.Connection, stranded: list[dict], embed_fn=None) -> list[dict]:
    """Map each stranded article URL (repeat_filter.stranded_sources) to its row in items (first among the removed
    entry's own item ids, then by exact URL), then keep only articles about a different story from the one their
    removed theme repeated (STRANDED_MAX_COS; embed_fn(texts) -> unit vectors). Without embed_fn, or if embedding
    fails, nothing is carried. Never raises."""
    from analysis.repeat_filter import normalize_url as _rf_norm
    found: list[dict] = []
    for s in stranded:
        try:
            row = None
            ids = [int(i) for i in s.get("item_ids") or [] if str(i).isdigit()]
            if ids:
                q = f"SELECT id, url, title, body FROM items WHERE id IN ({','.join('?' * len(ids))})"
                for r in conn.execute(q, ids).fetchall():
                    if _rf_norm(r[1] or "") == s["norm"]:
                        row = r
                        break
            if row is None:
                row = conn.execute("SELECT id, url, title, body FROM items WHERE url = ? ORDER BY id DESC LIMIT 1",
                                   (s["url"],)).fetchone()
            if row is not None:
                found.append({"item_id": row[0], "url": s["url"], "from_title": s.get("from_title") or "",
                              "_text": f"{row[2] or ''}\n\n{(row[3] or '')[:1500]}".strip(),
                              "_prior": s.get("repeat_of_text") or ""})
        except Exception as ex:  # noqa: BLE001
            logger.warning(f"stranded source {s.get('url')!r} not resolved: {ex}")
    if not found or embed_fn is None:
        return []
    try:
        embs = embed_fn([f["_text"] for f in found] + [f["_prior"] for f in found])
        n = len(found)
        out = []
        for k, f in enumerate(found):
            cos = round(float(embs[k] @ embs[n + k]), 3)
            if cos < STRANDED_MAX_COS:
                out.append({"item_id": f["item_id"], "url": f["url"], "from_title": f["from_title"], "cos": cos})
        return out
    except Exception as ex:  # noqa: BLE001
        logger.warning(f"stranded sources not carried (embedding failed): {ex}")
        return []


def main() -> None:
    p = argparse.ArgumentParser(description="Pulse v4b runner: v1 themes + attached clusters")
    p.add_argument("--db", default=DEFAULT_DB)
    p.add_argument("--lookback-hours", type=int, default=corpus_lookback_hours(),
                   help="corpus window; default 24, or 72 on Mondays so the edition covers the weekend")
    p.add_argument("--min-cluster-size", type=int, default=MIN_CLUSTER_SIZE)
    p.add_argument("--max-entries", type=int, default=DEFAULT_MAX_ENTRIES)
    p.add_argument("--dedup-threshold", type=float, default=DEFAULT_DEDUP_THRESHOLD)
    p.add_argument("--attach-threshold", type=float, default=DEFAULT_ATTACH_THRESHOLD,
                   help="min cosine(cluster centroid, theme) to attach")
    p.add_argument("--attach-min-url-overlap", type=int, default=DEFAULT_ATTACH_MIN_URL_OVERLAP,
                   help="min count of cluster URLs also cited by the theme to attach")
    p.add_argument("--tier", choices=["premium", "free"], default="premium",
                   help="which variant the --to shadow send uses")
    p.add_argument("--to", default=None,
                   help="single-recipient shadow send ('[V4B SHADOW]' subject)")
    p.add_argument("--no-send", action="store_true")
    p.add_argument("--no-store", action="store_true")
    p.add_argument("--dump-json", default=None)
    p.add_argument("--no-callbacks", action="store_true",
                   help="skip stage 8b (callbacks to the owner's prior work and context boxes)")
    p.add_argument("--no-repeat-filter", action="store_true",
                   help="skip stage 6b (removal of entries that repeat the last 5 editions)")
    # Shadow-test options (owner, 29 Sep 2026: three-edition Opus 5.5 shadow test)
    p.add_argument("--model", default=None,
                   help="writer model for the rewrites and standalone entries (and the v1 "
                        "themes with --rewrite-v1-themes); default PULSE_WRITER_MODEL, else "
                        "claude-opus-4-8")
    p.add_argument("--briefing-type", default=BRIEFING_TYPE,
                   help=f"briefing_type to store under (default {BRIEFING_TYPE}, the one the "
                        "noon server ingests); any other value is a shadow run")
    p.add_argument("--subject-prefix", default=None,
                   help=f"subject prefix for the --to send (default {SHADOW_SUBJECT_PREFIX!r})")
    p.add_argument("--rewrite-v1-themes", action="store_true",
                   help="re-run the v1 synthesis with the writer model (not stored) and use "
                        "its conversation_themes in place of the stored scaffold's")
    args = p.parse_args()
    if args.briefing_type != BRIEFING_TYPE and not (args.to or args.no_send):
        # a shadow run must never reach send_lunch_to_subscribers
        raise SystemExit(f"--briefing-type {args.briefing_type} needs --to or --no-send")
    if args.model:
        _set_writer_model(args.model)
    if args.subject_prefix is not None:
        globals()["SHADOW_SUBJECT_PREFIX"] = args.subject_prefix
    print(f"writer model: {OPUS_MODEL}; briefing_type: {args.briefing_type}")

    # Stream logs when stdout is redirected (tee / nohup).
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    t_start = time.time()
    timings: dict[str, float] = {}

    def mark(stage: str, t0: float) -> None:
        timings[stage] = round(time.time() - t0, 1)

    tracker = RunCostTracker()
    spend_before = get_spend_cents().get("total_cents", 0)

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row

    # 1. Scaffold — themes are the backbone
    v1_id, v1, v1_created = load_v1_scaffold(conn)
    v1["_briefing_id"] = v1_id
    if args.rewrite_v1_themes:
        # Shadow: the v1 synthesis again with the writer model, not stored; everything
        # else in the scaffold (paper, headlines, injected lists) stays production's.
        from analysis.synthesize import generate_daily_briefing
        t0 = time.time()
        shadow_v1 = generate_daily_briefing(conn, store_as=None, recent_themes_before_today=True)
        if "error" in shadow_v1 or not shadow_v1.get("conversation_themes"):
            raise SystemExit(f"shadow v1 synthesis failed: {shadow_v1.get('error') or 'no themes'}")
        print(f"shadow v1 synthesis ({OPUS_MODEL}): {len(shadow_v1['conversation_themes'])} themes "
              f"in {time.time() - t0:.0f}s, replacing the stored scaffold's "
              f"{len(v1.get('conversation_themes') or [])}")
        v1["_production_v1_theme_titles"] = [t.get("theme") for t in v1.get("conversation_themes") or []]
        v1["conversation_themes"] = shadow_v1["conversation_themes"]
        v1["_shadow_writer_model"] = OPUS_MODEL
    end_dt = datetime.fromisoformat(v1_created.replace("Z", "+00:00"))
    themes: list[dict] = list(v1.get("conversation_themes") or [])
    print(f"loaded v1 scaffold briefing #{v1_id} created at {v1_created}; "
          f"{len(themes)} v1 themes as backbone; dropping "
          f"{len(v1.get('conversation_roundups') or [])} v1 roundups")
    print(f"corpus window: {args.lookback_hours}h ending {end_dt.isoformat()}")

    # 2. Corpus + embeddings + HDBSCAN (same chain as v4)
    t0 = time.time()
    items = load_corpus_v3_1(conn, hours=args.lookback_hours, end=end_dt)
    print(f"corpus: {len(items)} items after filter")
    from openai import OpenAI
    oai = TrackedOpenAI(OpenAI(), tracker)
    embs = embed_corpus(items, openai_client=oai)
    clusters = cluster_items(items, embs, min_cluster_size=args.min_cluster_size)
    id_to_row = {it.id: i for i, it in enumerate(items)}
    clustered_ids = {it.id for c in clusters for it in c.items}
    print(f"clusters: {len(clusters)}; noise items: {len(items) - len(clustered_ids)}")
    mark("embed_cluster", t0)

    counts: dict = {
        "lookback_hours": args.lookback_hours,
        "min_cluster_size": args.min_cluster_size,
        "max_entries": args.max_entries,
        "dedup_threshold": args.dedup_threshold,
        "attach_threshold": args.attach_threshold,
        "attach_min_url_overlap": args.attach_min_url_overlap,
        "v1_themes": len(themes),
        "items_after_filter": len(items),
        "items_in_hdbscan_noise": len(items) - len(clustered_ids),
        "clusters_total": len(clusters),
    }

    anth_real = anthropic.Anthropic()
    anth = TrackedAnthropic(anth_real, tracker)

    t0 = time.time()
    us_clusters = [c for c in clusters if is_us_housing_relevant(c, anthropic_client=anth)]
    counts["us_housing_clusters"] = len(us_clusters)
    print(f"US-housing clusters: {len(us_clusters)} of {len(clusters)}")
    mark("us_housing_check", t0)

    t0 = time.time()
    sub_clusters: list[Cluster] = []
    for c in us_clusters:
        sub_clusters.extend(subcluster_by_shared_story(c, anthropic_client=anth))
    counts["sub_clusters_total"] = len(sub_clusters)
    print(f"sub-clusters: {len(sub_clusters)}")
    mark("subcluster", t0)

    pre_merge = len(sub_clusters)
    sub_clusters, merge_log = merge_adjacent_clusters(sub_clusters, embs, id_to_row)
    for e in merge_log:
        tag = "MERGED" if e["merged"] else "below-thresh"
        print(f"  [{tag}] {e['a']} + {e['b']} shared={e['shared_authors']} cos={e['cos']}")
    counts["sub_clusters_after_merge"] = len(sub_clusters)
    print(f"sub-clusters after author/topic merge: {len(sub_clusters)} (was {pre_merge})")

    t0 = time.time()
    coherent: list[Cluster] = []
    gate_fail: list[dict] = []
    for sc in sub_clusters:
        ok, reason = coherence_check(sc, anthropic_client=anth)
        if ok:
            coherent.append(sc)
        else:
            gate_fail.append({"cluster_id": sc.cluster_id, "size": sc.size, "reason": reason})
            print(f"  sub-cluster {sc.cluster_id} (n={sc.size}) -> GATE FAIL: {reason}")
    coherent.sort(key=lambda c: -c.size)
    counts["coherent_clusters"] = len(coherent)
    print(f"coherent clusters: {len(coherent)}")
    mark("coherence_gate", t0)

    # 3. Attachment
    t0 = time.time()
    theme_embs = embed_themes(themes, oai)
    attached_by_theme, attach_log = attach_clusters(
        coherent, themes, theme_embs, embs, id_to_row,
        args.attach_threshold, args.attach_min_url_overlap)
    attached_cids = {c.cluster_id for cs in attached_by_theme.values() for c in cs}
    standalone = [c for c in coherent if c.cluster_id not in attached_cids]
    counts["clusters_attached"] = len(attached_cids)
    counts["themes_with_attachments"] = len(attached_by_theme)
    counts["clusters_standalone"] = len(standalone)
    print(f"\nattachment (threshold={args.attach_threshold}, min_url_overlap="
          f"{args.attach_min_url_overlap}):")
    print(f"  {'cluster':>8} {'n':>2} {'best':>4} {'cos':>6} {'url':>3} {'attached':>9}  first item / theme")
    for r in attach_log:
        print(f"  {r['cluster_id']:>8} {r['size']:>2} T{r['best_theme']:<3} "
              f"{r['cosine']:>6} {r['url_overlap']:>3} "
              f"{('YES ' + r['attach_reason']) if r['attached'] else 'no':>9}  "
              f"{r['first_title'][:50]!r} -> {str(r.get('best_theme_title'))[:45]!r}"
              + (f"  (top-cos T{r['top_cosine_theme']}={r['top_cosine']})"
                 if r.get("top_cosine_theme") != r["best_theme"] else ""))
    mark("attach", t0)

    # 3b. Per-item relevance gate (Haiku) on every attached item
    t0 = time.time()
    haiku_before = (tracker.anthropic[GATE_MODEL]["microcents"]
                    if GATE_MODEL in tracker.anthropic else 0)
    gate_log: list[dict] = []
    gate_calls = 0
    gate_detached: list[Cluster] = []
    attach_by_cid_rec = {r["cluster_id"]: r for r in attach_log}
    print(f"\nrelevance gate ({GATE_MODEL}) on "
          f"{sum(c.size for cs in attached_by_theme.values() for c in cs)} attached items:")
    for idx in sorted(attached_by_theme):
        kept, detached, drops, n = gate_attached_items(
            idx, themes[idx], attached_by_theme[idx], anth)
        gate_calls += n
        gate_log.extend(drops)
        for d in drops:
            print(f"  DROP item {d['item_id']} [{d['source']}] {d['title'][:60]!r} "
                  f"from T{idx} (cluster {d['cluster_id']})")
        for c in detached:
            print(f"  DETACH cluster {c.cluster_id} n={c.size} from T{idx}: "
                  f"no item passed; back to standalone pool")
            rec = attach_by_cid_rec.get(c.cluster_id)
            if rec is not None:
                rec["attached"] = False
                rec["attach_reason"] = (rec.get("attach_reason") or "") + "; detached_by_gate"
                rec["gate_detached"] = True
        for c in kept:
            rec = attach_by_cid_rec.get(c.cluster_id)
            if rec is not None:
                orig_n = next((oc.size for oc in attached_by_theme[idx]
                               if oc.cluster_id == c.cluster_id), c.size)
                rec["gate_kept_items"] = c.size
                rec["gate_dropped_items"] = orig_n - c.size
        gate_detached.extend(detached)
        if kept:
            attached_by_theme[idx] = kept
        else:
            del attached_by_theme[idx]
    attached_cids = {c.cluster_id for cs in attached_by_theme.values() for c in cs}
    standalone = [c for c in coherent if c.cluster_id not in attached_cids]
    standalone.sort(key=lambda c: -c.size)
    haiku_gate_cents = round(((tracker.anthropic[GATE_MODEL]["microcents"]
                               if GATE_MODEL in tracker.anthropic else 0)
                              - haiku_before) / 100, 2)
    counts["gate_items_checked"] = gate_calls
    counts["gate_items_dropped"] = len(gate_log)
    counts["gate_clusters_detached"] = len(gate_detached)
    counts["gate_haiku_calls"] = gate_calls
    counts["clusters_attached_after_gate"] = len(attached_cids)
    counts["themes_with_attachments_after_gate"] = len(attached_by_theme)
    counts["clusters_standalone_after_gate"] = len(standalone)
    print(f"  gate: {gate_calls} items checked, {len(gate_log)} dropped, "
          f"{len(gate_detached)} cluster(s) detached; "
          f"{len(attached_cids)} clusters still attached to "
          f"{len(attached_by_theme)} theme(s); {len(standalone)} standalone; "
          f"haiku {haiku_gate_cents}c")
    mark("relevance_gate", t0)

    # Historical pool (embedded inside load_historical_pool; tokens estimated)
    t0 = time.time()
    hist_items, hist_embs = load_historical_pool(conn, end_dt)
    tracker.openai_tokens_estimated += sum(
        len(f"{it.title}\n\n{(it.body or '')[:1500]}") // 4 for it in hist_items)
    counts["historical_pool_size"] = len(hist_items)
    mark("historical_pool", t0)

    url_to_item = build_url_to_item_map(items, conn, end_dt)

    # 4. Rewrite attached themes; pass the rest through
    t0 = time.time()
    opus_before = _opus_cents(tracker)
    entries: list[dict] = []
    theme_by_entry_id: dict[int, tuple[dict, list[Cluster]]] = {}
    rewrite_log: list[dict] = []
    n_rewrite_calls = 0        # themes sent to the rewriter
    n_rewrite_opus_calls = 0   # actual Opus calls (first attempts + retries)
    n_rewrite_retries = 0
    for idx, theme in enumerate(themes):
        att = attached_by_theme.get(idx, [])
        att_recs = [r for r in attach_log if r["cluster_id"] in {c.cluster_id for c in att}]
        rewrite = None
        if att:
            all_items = [it for c in att for it in c.items]
            pseudo = Cluster(cluster_id=THEME_ENTRY_ID_BASE + idx, items=all_items)
            rows = [id_to_row[it.id] for it in all_items if it.id in id_to_row]
            c_embs = embs[rows] if rows else np.zeros((0, 1536), dtype=np.float32)
            ctx_items = historical_context_for_cluster(pseudo, c_embs, hist_items, hist_embs)
            print(f"  rewrite T{idx} {theme.get('theme')[:60]!r} with "
                  f"{len(att)} cluster(s) / {len(all_items)} items +{len(ctx_items)} hist -> Opus...")
            n_rewrite_calls += 1
            rewrite, reason, prov = rewrite_theme_with_clusters(
                theme, att, historical=ctx_items, anthropic_client=anth_real,
                tracker=tracker)
            n_rewrite_opus_calls += prov.get("opus_calls", 1)
            if prov.get("retried"):
                n_rewrite_retries += 1
            if rewrite is None:
                status = f"kept_original ({reason})"
                print(f"    KEPT ORIGINAL: {reason}"
                      + (f"  [retried: {prov['retry_reasons']}]" if prov.get("retried") else ""))
            else:
                status = "rewritten"
                print(f"    OK [{rewrite['anchor_type']}] {rewrite['title'][:70]!r} "
                      f"len {rewrite['original_len']} -> {rewrite['rewritten_len']} "
                      f"(x{prov['ratio']}, ceiling {prov['length_ceiling']}) "
                      f"paras {prov['original_paragraphs']} -> {prov['rewritten_paragraphs']}"
                      + (f"  RETRIED: {prov['retry_reasons']}" if prov.get("retried") else ""))
            rewrite_log.append({"theme_index": idx, "theme": theme.get("theme"),
                                "attached_cluster_ids": [c.cluster_id for c in att],
                                "attached_items": len(all_items),
                                "status": status,
                                "new_title": rewrite["title"] if rewrite else None,
                                "anchor_type": rewrite["anchor_type"] if rewrite else "news",
                                "orig_len": prov["orig_len"],
                                "rewrite_len": prov["rewrite_len"],
                                "ratio": prov["ratio"],
                                "length_ceiling": prov["length_ceiling"],
                                "retried": prov["retried"],
                                "retry_reasons": prov["retry_reasons"],
                                "retry_still_violates": prov.get("retry_still_violates"),
                                "first_attempt": prov.get("first_attempt"),
                                "opus_calls": prov["opus_calls"],
                                "original_paragraphs": prov["original_paragraphs"],
                                "rewritten_paragraphs": prov["rewritten_paragraphs"],
                                # kept for readers of run1/run2 JSON
                                "original_len": prov["orig_len"],
                                "rewritten_len": prov["rewrite_len"]})
        else:
            status = "no_attachments"
        e = make_theme_entry(idx, theme, att, rewrite, status, url_to_item, att_recs)
        if rewrite is not None:
            e["rewrite_provenance"] = {k: prov.get(k) for k in
                                       ("orig_len", "rewrite_len", "ratio", "retried",
                                        "retry_reasons", "length_ceiling",
                                        "original_paragraphs", "rewritten_paragraphs",
                                        "opus_calls")}
        theme_by_entry_id[e["cluster_id"]] = (theme, att)
        entries.append(e)
        if e["unmatched_urls"]:
            print(f"    T{idx}: {len(e['theme_item_ids'])} cited URLs matched to items, "
                  f"{len(e['unmatched_urls'])} unmatched")
    rewrite_cents = round(_opus_cents(tracker) - opus_before, 2)
    counts["theme_entries"] = len(entries)
    counts["rewrite_calls"] = n_rewrite_calls
    counts["rewrite_opus_calls"] = n_rewrite_opus_calls
    counts["rewrite_retries"] = n_rewrite_retries
    counts["themes_rewritten"] = sum(1 for r in rewrite_log if r["status"] == "rewritten")
    counts["themes_kept_original"] = n_rewrite_calls - counts["themes_rewritten"]
    mark("rewrite", t0)

    # 5. Standalone clusters
    t0 = time.time()
    opus_before = _opus_cents(tracker)
    skips: list[dict] = []
    cluster_by_id: dict[int, Cluster] = {}
    attach_by_cid = {r["cluster_id"]: r for r in attach_log}
    print(f"\nwriting {len(standalone)} standalone entries with Opus...")
    for i, c in enumerate(standalone, 1):
        rows = [id_to_row[it.id] for it in c.items if it.id in id_to_row]
        c_embs = embs[rows] if rows else np.zeros((0, 1536), dtype=np.float32)
        ctx_items = historical_context_for_cluster(c, c_embs, hist_items, hist_embs)
        print(f"  [{i}/{len(standalone)}] cluster {c.cluster_id} n={c.size} "
              f"+{len(ctx_items)} hist -> Opus...")
        entry, skip_reason = write_entry_for_cluster(
            c, historical=ctx_items, anthropic_client=anth_real, tracker=tracker)
        if entry is None:
            skips.append({"cluster_id": c.cluster_id, "size": c.size,
                          "reason": skip_reason,
                          "first_title": (c.items[0].title or c.items[0].body or "")[:80]})
            print(f"    SKIP ({c.cluster_id}): {skip_reason}")
            continue
        entries.append(make_cluster_entry(entry, c, attach_by_cid.get(c.cluster_id, {})))
        cluster_by_id[c.cluster_id] = c
        print(f"    OK [{entry['anchor_type']}]: {entry['title'][:70]!r}")
    standalone_cents = round(_opus_cents(tracker) - opus_before, 2)
    counts["standalone_calls"] = len(standalone)
    counts["standalone_written"] = len(cluster_by_id)
    counts["standalone_skips"] = len(skips)
    mark("standalone_write", t0)

    # 6. Dedup (theme wins)
    t0 = time.time()
    entries, dedup_log = dedup_entries_v4b(entries, args.dedup_threshold, openai_client=oai)
    counts["dedup_drops"] = len(dedup_log)
    mark("dedup", t0)

    # 6b. Cross-edition repeat filter (owner, 3 Dec 2026: population theme three days running, NAHB older-homes
    # study twice, the same affordability story again). Entries that repeat an entry of the last 5 editions
    # (pipeline first draft, sent text and the owner's deletions) are removed here and stored on the brief as
    # _deleted_entries with a _deleted_reason, so the editor lists them for restoring. Never fails the run.
    t0 = time.time()
    repeat_removed: list[dict] = []
    repeat_log: dict = {"skipped": "--no-repeat-filter"}
    if not args.no_repeat_filter:
        try:
            from analysis.repeat_filter import filter_repeats
            entries, repeat_removed, repeat_log = filter_repeats(entries, end_dt.date().isoformat(), oai)
        except Exception as ex:  # noqa: BLE001
            logger.warning(f"repeat filter failed: {ex}")
            repeat_log = {"error": str(ex)[:300]}
    counts["repeat_filter_drops"] = len(repeat_removed)
    print(f"\nrepeat filter: {len(repeat_removed)} removed, {len(repeat_log.get('exceptions') or [])} kept by the "
          f"new-figures exception; prior editions from {(repeat_log.get('prior') or {}).get('source')}")
    for r in repeat_removed:
        print(f"  REPEAT dropped {r.get('title', '')[:70]!r}: {r['_deleted_reason'][:110]}")
    # Articles cited only by removed entries stay eligible: the next synthesis adds them to its pool
    # (owner, 9 Dec 2026; see repeat_filter.stranded_sources and synthesize._carried_over_items).
    from analysis.repeat_filter import _embed as _rf_embed
    stranded = resolve_stranded_items(conn, repeat_log.get("stranded") or [],
                                      embed_fn=lambda texts: _rf_embed(texts, oai))
    counts["stranded_sources"] = len(stranded)
    for s in stranded:
        print(f"  STRANDED source kept eligible: item {s['item_id']} {s['url'][:90]} "
              f"(from {s['from_title'][:50]!r}, cos {s['cos']})")
    mark("repeat_filter", t0)

    # 7. Rank (v4 formula)
    entries = rank_entries(entries, args.max_entries)
    counts["entries_after_rank_cap"] = len(entries)

    # 8/9. Map to render shape, post-process, assemble
    t0 = time.time()
    themes_out: list[dict] = []
    for e in entries:
        if e["origin"] == "cluster":
            t = entry_to_theme(e, cluster_by_id[e["cluster_id"]])
            t["_v4b_origin"] = "cluster"
        else:
            th, att = theme_by_entry_id[e["cluster_id"]]
            t = theme_entry_to_theme(e, th, att)
        themes_out.append(t)
    pre_post_summaries = {e["cluster_id"]: e["summary"] for e in entries}
    entries, themes_out, post_stats = postprocess_entries(entries, themes_out, conn)
    # synthesize._validate_briefing_urls rejoins with single spaces when it
    # strips a sentence, which is what flattened the data-center entry in
    # runs 1 and 2. Put the paragraph breaks back from the pre-post text.
    themes_by_cid = {t["_v4_cluster_id"]: t for t in themes_out}
    restored: list[dict] = []
    for e in entries:
        pre = pre_post_summaries.get(e["cluster_id"], "")
        new_summary, ok = restore_paragraph_breaks(pre, e["summary"])
        if ok:
            restored.append({"cluster_id": e["cluster_id"], "title": e["title"],
                             "pre_paragraphs": len(_split_paragraphs(pre)),
                             "post_paragraphs": len(_split_paragraphs(e["summary"])),
                             "restored_paragraphs": len(_split_paragraphs(new_summary))})
            print(f"  restored paragraph breaks in {e['title'][:60]!r}: "
                  f"{restored[-1]['post_paragraphs']} -> {restored[-1]['restored_paragraphs']} "
                  f"(pre-postprocess {restored[-1]['pre_paragraphs']})")
            e["summary"] = new_summary
            if e["cluster_id"] in themes_by_cid:
                themes_by_cid[e["cluster_id"]]["summary"] = new_summary
    post_stats["paragraph_breaks_restored"] = restored
    counts["paragraph_breaks_restored"] = len(restored)
    for i, e in enumerate(entries, 1):
        e["rank"] = i
    for t in themes_out:
        t["_v4_rank"] = next(e["rank"] for e in entries if e["cluster_id"] == t["_v4_cluster_id"])
    mark("postprocess", t0)

    # 8b. Callbacks to the owner's prior work + context boxes (owner, 14 Oct 2026).
    # After post-processing, so the URL validator never sees the inserted text.
    callback_log: dict = {"skipped": "--no-callbacks"}
    if not args.no_callbacks:
        t0 = time.time()
        opus_before = _opus_cents(tracker)
        try:
            def _item_text(iid: int) -> Optional[dict]:
                # pull quotes (owner, 20 Oct 2026): the corpus item's own text, read from the open DB
                r = conn.execute("SELECT author, title, body, url FROM items WHERE id = ?", (int(iid),)).fetchone()
                return {"author": r[0], "title": r[1], "body": r[2], "url": r[3]} if r else None
            callback_log = add_callbacks_and_context(entries, end_dt.date().isoformat(), oai, anth, tracker,
                                                     item_text=_item_text)
            for e in entries:
                if e["cluster_id"] in themes_by_cid:
                    themes_by_cid[e["cluster_id"]]["summary"] = e["summary"]
        except Exception as ex:  # noqa: BLE001  (never lose the edition over this pass)
            logger.warning(f"callbacks/context pass failed: {ex}")
            callback_log = {"error": str(ex)[:300]}
        callback_log["cents"] = round(_opus_cents(tracker) - opus_before, 2)
        counts["callbacks"] = len(callback_log.get("applied_callbacks") or [])
        counts["context_boxes"] = len(callback_log.get("applied_context") or [])
        counts["pull_quotes"] = len(callback_log.get("applied_quotes") or [])
        print(f"\ncallbacks: {counts['callbacks']}, context boxes: {counts['context_boxes']}, "
              f"pull quotes: {counts['pull_quotes']}, rejected: {len(callback_log.get('rejected') or [])}")
        for c in callback_log.get("applied_quotes") or []:
            print(f"  QUOTE #{c['rank']} (item {c['item']}, {c['words']} words, {c['attribution']}): {c['text'][:140]}")
        for c in callback_log.get("applied_callbacks") or []:
            print(f"  CALLBACK #{c['rank']} -> {c['piece']} ({c['score']}): {c['text'][:140]}")
        for c in callback_log.get("applied_context") or []:
            print(f"  CONTEXT #{c['rank']} ({c['words']} words): {c['text'][:140]}")
        for r in callback_log.get("rejected") or []:
            print(f"  rejected {r['kind']} #{r['rank']}: {r['reason']}")
        mark("callbacks_context", t0)
    counts["final_entries"] = len(entries)
    counts["final_theme_entries"] = sum(1 for e in entries if e["origin"] != "cluster")
    counts["final_standalone_entries"] = sum(1 for e in entries if e["origin"] == "cluster")

    timings["total"] = round(time.time() - t_start, 1)
    cost = tracker.summary()
    cost["anthropic_spend_table_delta_cents"] = round(
        get_spend_cents().get("total_cents", 0) - spend_before, 2)
    cost["opus_calls"] = {"rewrites": n_rewrite_opus_calls,
                          "rewrite_themes": n_rewrite_calls,
                          "rewrite_retries": n_rewrite_retries,
                          "standalone_writes": len(standalone),
                          "total": n_rewrite_opus_calls + len(standalone)}
    cost["opus_cents_by_phase"] = {"rewrites": rewrite_cents, "standalone_writes": standalone_cents}
    cost["haiku_gate"] = {"model": GATE_MODEL, "calls": gate_calls, "cents": haiku_gate_cents}
    meta = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "pipeline": "v4b_attach",
        "writer_model": OPUS_MODEL,
        "briefing_type": args.briefing_type,
        "source_v1_briefing_id": v1_id,
        "v1_theme_titles": [t.get("theme") for t in themes],
        "counts": counts,
        "timings_seconds": timings,
        "attach_log": attach_log,
        "gate_log": gate_log,
        "rewrite_log": rewrite_log,
        "skips": skips,
        "dedup_drops": dedup_log,
        "repeat_filter": repeat_log,
        "coherence_gate_failures": gate_fail,
        "merge_log": merge_log,
        "postprocess": post_stats,
        "callbacks_context": callback_log,
        "cost": cost,
    }
    v4b = build_v4_briefing(v1, entries, themes_out, conn, meta, post_stats)
    v4b["_v4b_meta"] = v4b.pop("_v4_meta")
    v4b["_own_posts"] = load_own_posts(conn)   # owner's most-liked X posts, last 5 days
    v4b["_deleted_entries"] = repeat_removed   # repeats of the last 5 editions; the editor lists them for restoring
    v4b["_stranded_sources"] = stranded        # articles only those repeats cited; carried into the next pool

    print(f"\n=== v4b counts: {json.dumps(counts, indent=2)} ===")
    print(f"=== v4b timings (s): {json.dumps(timings)} ===")
    print(f"=== v4b cost: {json.dumps(cost, indent=2)} ===")
    print(f"\nrelevance gate: {gate_calls} items checked, {len(gate_log)} dropped, "
          f"{len(gate_detached)} cluster(s) detached:")
    for d in gate_log:
        print(f"  - item {d['item_id']} [{d['source']}] {d['title'][:60]!r} "
              f"dropped from T{d['theme_index']} {str(d['theme'])[:45]!r} "
              f"(cluster {d['cluster_id']})")
    print(f"\nrewrites ({len(rewrite_log)}):")
    for r in rewrite_log:
        print(f"  - T{r['theme_index']} {r['theme'][:55]!r} + clusters {r['attached_cluster_ids']}: "
              f"{r['status']}  len {r['orig_len']} -> {r['rewrite_len']} (x{r['ratio']}) "
              f"paras {r['original_paragraphs']} -> {r['rewritten_paragraphs']} "
              f"retried={r['retried']}"
              + (f" {r['retry_reasons']}" if r['retried'] else ""))
    print(f"\nstandalone skips ({len(skips)}):")
    for s in skips:
        print(f"  - {s['cluster_id']} n={s['size']}: {s['reason']}  [{s['first_title']!r}]")
    print(f"\ndedup drops ({len(dedup_log)}):")
    for d in dedup_log:
        print(f"  - cos={d['score']}: KEPT {d['kept']!r} ({d['kept_origin']}) / "
              f"DROPPED {d['dropped']!r} ({d['dropped_origin']})")
    print(f"\nv4b entries ({len(entries)}):")
    for e in entries:
        print(f"  {e['rank']:>2}. score={e['score']:>2} [{e['anchor_type']:<6}] "
              f"{e['origin']:<14} size={e['cluster_size']:<2} news={e['n_news_sources']} "
              f"att={e['attached_cluster_ids']} {e['title'][:70]}")

    from config import monday_week_phrasing
    v4b = monday_week_phrasing(v4b)  # Monday: "earlier this week" -> "last week"

    # 10. Live-rate check (owner, 26 Oct 2026). The entries are final here.
    # Any mortgage-rate / 10-year figure that is 0.05 points or more off the
    # live number and is not attributed to an article is reported: printed,
    # stored on the brief as _rate_warnings (noon ingest copies it into the
    # draft and sends the Telegram when this run had no tgnotify, as on the
    # GitHub runner), and sent via tgnotify here when this machine has it.
    # The prose is never rewritten here; the writer prompt handles that.
    rate_warnings, tg_sent = [], False
    try:
        live_rates = fetch_live_rates()
        extra = {k: v4b.get(k) for k in ("intro", "conversation_pulse")
                 if isinstance(v4b.get(k), str)}
        rate_warnings = check_rate_mentions(v4b.get("entries") or [], live_rates,
                                            extra_texts=extra)
    except Exception as ex:  # noqa: BLE001  (never lose the edition over this check)
        logger.warning(f"live-rate check failed: {ex}")
        live_rates = {"error": str(ex)[:300]}
    print(f"\nlive-rate check: {len(rate_warnings)} warning(s); live 30-yr "
          f"{(live_rates.get('mortgage_30y') or {}).get('value')}%, 10-yr "
          f"{(live_rates.get('treasury_10y') or {}).get('value')}%")
    for w in rate_warnings:
        print(f"  RATE #{w['entry_rank']} {str(w['entry_title'])[:60]!r}: {w['figure']}% "
              f"({w['kind']}) vs live {w['live']}% -- {w['sentence'][:160]!r}")
    if rate_warnings and not args.no_store and args.briefing_type == BRIEFING_TYPE:
        tg_sent = notify_rate_warnings(
            rate_warnings,
            f"Housing at Noon draft ({_noon_date_str()}): {len(rate_warnings)} rate figure(s) "
            f"differ from the live numbers. Not auto-fixed; check before sending.")
    v4b["_rate_warnings"] = rate_warnings
    v4b["_rate_check"] = {"checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                          "live": live_rates, "n_warnings": len(rate_warnings),
                          "telegram_sent": tg_sent}

    if args.dump_json:
        with open(args.dump_json, "w") as f:
            json.dump(v4b, f, indent=2, default=str)
        print(f"wrote {args.dump_json}")

    email_ok = False
    if not args.no_send:
        if args.to:
            email_ok = send_v4b_shadow_email(v4b, args.to, v1_id, tier=args.tier)
        else:
            email_ok = send_lunch_to_subscribers(v4b, v1_id)
        if not email_ok:
            sys.exit(1)
    else:
        print("--no-send set; skipping email")

    if not args.no_store:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(briefings)").fetchall()}
        if "briefing_type" in cols:
            now_iso = datetime.now(timezone.utc).isoformat()
            cur = conn.execute(
                "INSERT INTO briefings (briefing_type, content_json, created_at, "
                "email_sent, email_sent_at) VALUES (?, ?, ?, ?, ?)",
                (args.briefing_type, json.dumps(v4b, default=str), now_iso,
                 1 if email_ok else 0, now_iso if email_ok else None),
            )
            conn.commit()
            print(f"stored v4b briefing as id={cur.lastrowid} (type={args.briefing_type})")
    else:
        print("--no-store set; not writing to briefings")


if __name__ == "__main__":
    main()
