"""Cross-edition repeat filter for the Housing at Noon pipeline (owner, 3 Dec 2026).

Owner: "You've inserted the population theme three days in a row ... Same thing with the cost of maintaining
older homes ... Same thing with the affordability story in 13." The only guard before this was an advisory
line in the synthesis prompt (last 2 briefings, themes only). This module is the deterministic guard: every
candidate entry is compared with every entry of the previous N sent editions (pipeline first draft AND the
text that was sent AND the entries the owner deleted) and removed when it is a repeat. Removed entries are
returned with `_deleted_reason` so the editor shows them under "deleted" where the owner can restore them.

A candidate is a repeat of an earlier entry when
  (a) cosine similarity of "title + first paragraph" (OpenAI text-embedding-3-small, the same embedding the
      in-edition dedup uses) is at least REPEAT_COS, or
  (b) the two cite at least one common article URL (homepages, own pages and recurring data pages ignored) and
      the cosine is at least REPEAT_COS_WITH_URL.
Exception (narrow, see _new_figures_exception): a candidate whose opening paragraph states at least two figures that
appear nowhere in the matched earlier entry (and more than half of its opening-paragraph figures), and which shares no
article URL with it, survives unless it is nearly identical (cosine >= REPEAT_COS_STRICT). That is how a new weekly or monthly data release on a running topic
(MBA applications, home-price indexes) gets through while a re-telling of the same study or event does not.

Thresholds were calibrated on the 1-3 Dec 2026 repeats and checked for false positives on the editions of
9 Nov - 3 Dec (scripts 14-16 in OVH/2026_12_03_NoonTheme5/scripts).

Prior editions are read from the first source that answers: the drafts DB (on the server), the editor's
/api/recent-entries (from GitHub Actions), the pipeline's own briefings in pulse.db (fallback; misses the
owner's edits and deletions). Same pattern as own_callbacks.recent_callback_slugs.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from pathlib import Path
from urllib.parse import urlsplit

import numpy as np

logger = logging.getLogger("repeat_filter")

RECENT_EDITIONS = 5
RECENT_ENTRIES_URL = "https://noon.homeeconomics.us/api/recent-entries"

# Calibrated 3 Dec 2026 (see calibration notes at the bottom of the module and script 16 output).
REPEAT_COS = 0.74            # similar enough on its own
REPEAT_COS_WITH_URL = 0.72   # similar enough when the two also cite a common article
REPEAT_COS_STRICT = 0.88     # the new-figures exception never applies at or above this

_MD_LINK_RE = re.compile(r"\[[^\]]*\]\((https?://[^)\s]+)(?:\s+\"[^\"]*\")?\)")
_OWN_HOSTS = ("homeeconomics.us", "home-economics.us", "homeeconomics.substack.com", "noon.homeeconomics.us")
_RECURRING_HOSTS = ("fred.stlouisfed.org", "alfred.stlouisfed.org", "tradingeconomics.com", "finance.yahoo.com")
_RECURRING_PATHS = ("freddiemac.com/pmms",)   # weekly pages re-cited every week
_SOCIAL_HOSTS = ("x.com", "twitter.com", "linkedin.com", "bsky.app", "threads.net")


# ── fingerprints ────────────────────────────────────────────────────────

def _plain(md: str) -> str:
    md = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", md or "")
    md = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", md)
    md = re.sub(r":::\s*\w*", " ", md)
    return re.sub(r"\s+", " ", md).strip()


def first_paragraph(summary: str) -> str:
    """First paragraph of an entry's markdown summary, in plain text. A paragraph the writer broke mid-sentence
    (it ends without punctuation, as 'U.S.' / 'Census Bureau.' did on 3 Dec) is joined with the next one."""
    paras = [p for p in re.split(r"\n\s*\n", summary or "") if _plain(p)]
    if not paras:
        return ""
    out = _plain(paras[0])
    if len(paras) > 1 and not re.search(r"[.!?\"”)]$", out):
        out += " " + _plain(paras[1])
    return out[:1500]


def fingerprint_text(title: str, summary: str) -> str:
    return f"{(title or '').strip()}\n\n{first_paragraph(summary)}".strip()


def normalize_url(u: str) -> str:
    try:
        p = urlsplit((u or "").strip())
    except ValueError:
        return ""
    host = (p.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = (p.path or "").rstrip("/")
    return f"{host}{path}" if host else ""


def _host_matches(host: str, hosts: tuple[str, ...]) -> bool:
    return any(host == h or host.endswith("." + h) for h in hosts)


def article_urls(summary: str) -> set[str]:
    """Normalised URLs an entry cites that identify one article, post or tweet. Dropped: homepages, section
    pages (one short path segment), the owner's own pages, recurring data pages, social profile links, images."""
    out: set[str] = set()
    for u in _MD_LINK_RE.findall(summary or ""):
        n = normalize_url(u)
        if not n or "/" not in n:
            continue
        host, _, path = n.partition("/")
        segs = [s for s in path.split("/") if s]
        if _host_matches(host, _OWN_HOSTS) or _host_matches(host, _RECURRING_HOSTS) or n.startswith(_RECURRING_PATHS):
            continue
        if re.search(r"\.(png|jpe?g|gif|svg|webp)$", n):
            continue
        if _host_matches(host, _SOCIAL_HOSTS):
            if not any(s in ("status", "posts", "post", "pulse", "feed") for s in segs):
                continue
        elif len(segs) < 2 and len(path) < 20:
            continue
        out.add(n)
    return out


_NUM_RE = re.compile(r"(?<![\w.])\$?\d[\d,]*(?:\.\d+)?(?:%|[kKmMbBtT]\b)?")


def numbers(summary: str) -> set[str]:
    """Figures quoted in an entry (4.4%, $181, 62, 2026 ...), normalised; years and bare 1-2 digit integers ignored.
    Two entries about the same event quote the same figures; a follow-up usually brings new ones."""
    out = set()
    for m in _NUM_RE.findall(_plain(summary)):
        t = m.replace(",", "").replace("$", "").lower().rstrip(".")
        core = re.sub(r"[%kmbt]$", "", t)
        # years and bare 1-2 digit integers ("30-year", "10-year", "5 states") are not figures that identify a story
        if not core or (re.fullmatch(r"(19|20)\d\d", core) and t == core) or re.fullmatch(r"\d{1,2}", t):
            continue
        out.add(t)
    return out


# ── prior editions ──────────────────────────────────────────────────────

def is_auto_repeat(e: dict) -> bool:
    """True for an entry this filter removed (never shown to readers), as opposed to one the owner deleted."""
    return bool(e.get("_repeat_of")) or str(e.get("_deleted_reason") or "").startswith("repeat of ")


def _record(e: dict, kind: str) -> dict:
    s = e.get("summary") or ""
    # An entry this filter removed was never published. Its title and opening paragraph still count (they repeat an
    # earlier entry anyway), but the articles it cited do not: a later entry built on one of them must not be caught
    # by the shared-URL rule (owner, 9 Dec 2026: the NYT A.I.-permits story was cited only inside a removed theme).
    urls = [] if is_auto_repeat(e) else sorted(article_urls(s))
    return {"title": e.get("title") or "", "para": first_paragraph(s), "urls": urls,
            "nums": sorted(numbers(s)), "kind": kind}


def _records_from_draft(final: dict, v1: dict | None) -> list[dict]:
    """Entries of one edition: pipeline first draft (v1), final entries, owner-deleted entries; de-duplicated by title."""
    recs: list[dict] = []
    seen: set[tuple[str, str]] = set()
    parts = [("final", final.get("entries")), ("deleted", final.get("_deleted_entries")),
             ("v1", (v1 or {}).get("entries"))]
    for kind, es in parts:
        for e in es or []:
            if not isinstance(e, dict):
                continue
            r = _record(e, kind)
            k = (kind if kind == "deleted" else "kept", r["title"])
            if r["title"] and k not in seen and (r["title"], r["para"]) not in {(x["title"], x["para"]) for x in recs}:
                seen.add(k)
                recs.append(r)
    return recs


def recent_entries_from_drafts_db(db_path: str | Path, before: str, n: int = RECENT_EDITIONS) -> list[dict]:
    """[{date, entries:[{title, para, urls, kind}]}] for the last n sent editions dated before `before`, newest first.
    kind: 'final' (text that was sent or held), 'deleted' (owner removed it), 'v1' (pipeline's first draft)."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = con.execute("SELECT date, json FROM drafts WHERE status = 'sent' AND date < ? ORDER BY date DESC LIMIT ?",
                           (before, n)).fetchall()
        out = []
        for date, js in rows:
            try:
                final = json.loads(js)
            except ValueError:
                continue
            v = con.execute("SELECT json FROM draft_versions WHERE date = ? AND version = 1", (date,)).fetchone()
            try:
                v1 = json.loads(v[0]) if v else None
            except ValueError:
                v1 = None
            out.append({"date": date, "entries": _records_from_draft(final, v1)})
    finally:
        con.close()
    return out


def _recent_from_pulse_db(before: str, n: int) -> list[dict]:
    db = os.environ.get("PULSE_DB")
    if not db or not Path(db).exists():
        return []
    con = sqlite3.connect(db)
    try:
        rows = con.execute("SELECT content_json FROM briefings WHERE briefing_type = 'daily_v4b_attach' "
                           "ORDER BY id DESC LIMIT ?", (n * 4,)).fetchall()
    finally:
        con.close()
    by_date: dict[str, list[dict]] = {}
    for (js,) in rows:
        try:
            obj = json.loads(js)
        except ValueError:
            continue
        d = str(obj.get("date") or "")[:10]
        if d and d < before and d not in by_date:      # newest run of each date
            by_date[d] = [_record(e, "v1") for e in obj.get("entries") or [] if isinstance(e, dict)]
            # the removed entries of that run are repeats of earlier ones; they count too
            by_date[d] += [_record(e, "deleted") for e in obj.get("_deleted_entries") or [] if isinstance(e, dict)]
    return [{"date": d, "entries": by_date[d]} for d in sorted(by_date, reverse=True)[:n]]


def recent_editions(as_of: str, n: int = RECENT_EDITIONS) -> tuple[list[dict], dict]:
    """(editions, log {source, errors, dates}); first source that answers wins."""
    drafts_db = Path(os.environ.get("NOON_DB") or Path.home() / "work" / "noon" / "noon_drafts.db")
    errors: list[str] = []
    eds, source = None, None
    if drafts_db.exists():
        try:
            eds, source = recent_entries_from_drafts_db(drafts_db, as_of, n), "drafts db"
        except Exception as e:  # noqa: BLE001
            errors.append(f"drafts db: {e}"[:200])
    token = _token_from_own_callbacks()
    if eds is None and token:
        try:
            import httpx
            r = httpx.get(os.environ.get("RECENT_ENTRIES_URL", RECENT_ENTRIES_URL), params={"before": as_of, "n": n},
                          headers={"x-refresh-token": token}, timeout=30)
            r.raise_for_status()
            eds, source = r.json().get("editions") or [], "editor api"
        except Exception as e:  # noqa: BLE001
            errors.append(f"editor api: {e}"[:200])
    if eds is None:
        try:
            eds, source = _recent_from_pulse_db(as_of, n), "pulse.db briefings (pipeline output only)"
        except Exception as e:  # noqa: BLE001
            errors.append(f"pulse.db: {e}"[:200])
            eds, source = [], "none"
    log = {"source": source, "errors": errors, "dates": [e["date"] for e in eds],
           "n_entries": sum(len(e["entries"]) for e in eds)}
    logger.info(f"repeat filter: prior editions from {source}: {log['dates']} ({log['n_entries']} entries)")
    return eds, log


def _token_from_own_callbacks() -> str:
    try:
        from analysis.own_callbacks import _refresh_token
        return _refresh_token() or ""
    except Exception:  # noqa: BLE001
        return ""


# ── matching ────────────────────────────────────────────────────────────

def _embed(texts: list[str], openai_client) -> np.ndarray:
    from analysis.roundup_clustering import CorpusItem, embed_corpus
    items = [CorpusItem(id=i, source="entry", url="", title=t.split("\n\n", 1)[0],
                        body=t.split("\n\n", 1)[1] if "\n\n" in t else "", author="", published_at="", feed_name="")
             for i, t in enumerate(texts)]
    return embed_corpus(items, openai_client=openai_client)


def _new_figures_exception(cand_summary: str, prior_nums: set[str], shared_urls: set[str], cos: float) -> bool:
    """Narrow exception, see the module docstring: >= 2 opening-paragraph figures absent from the matched
    earlier entry (more than half of all its opening-paragraph figures), no shared article URL, and cosine below REPEAT_COS_STRICT."""
    if shared_urls or cos >= REPEAT_COS_STRICT:
        return False
    first = numbers(first_paragraph(cand_summary))
    new = first - prior_nums
    return len(new) >= 2 and len(new) / len(first) > 0.5


def find_repeats(entries: list[dict], editions: list[dict], openai_client=None, embed_fn=None,
                 cos_threshold: float = REPEAT_COS, cos_with_url: float = REPEAT_COS_WITH_URL,
                 return_all_pairs: bool = False):
    """Compare candidate entries (dicts with title, summary) with the prior editions' entries.
    Returns {entry index: match dict} (and, with return_all_pairs, the best pair per entry whether or not it matched)."""
    embed = embed_fn or (lambda texts: _embed(texts, openai_client))
    prior = [(ed["date"], r) for ed in editions for r in ed["entries"]]
    if not entries or not prior:
        return ({}, {}) if return_all_pairs else {}
    cand_txt = [fingerprint_text(e.get("title"), e.get("summary")) for e in entries]
    prior_txt = [f"{r['title']}\n\n{r['para']}".strip() for _, r in prior]
    embs = embed(cand_txt + prior_txt)
    ce, pe = embs[:len(entries)], embs[len(entries):]
    sims = ce @ pe.T
    out: dict[int, dict] = {}
    best: dict[int, dict] = {}
    for i, e in enumerate(entries):
        cu = article_urls(e.get("summary") or "")
        top = None
        for j, (date, r) in enumerate(prior):
            cos = float(sims[i, j])
            shared = cu & set(r["urls"])
            rule = "cosine" if cos >= cos_threshold else ("url+cosine" if shared and cos >= cos_with_url else None)
            rec = {"date": date, "title": r["title"], "kind": r["kind"], "cos": round(cos, 3),
                   "shared_urls": sorted(shared), "rule": rule, "nums": r.get("nums") or []}
            if top is None or (rec["rule"] is not None, rec["cos"]) > (top["rule"] is not None, top["cos"]):
                top = rec
        best[i] = top
        if top["rule"]:
            if _new_figures_exception(e.get("summary") or "", set(top["nums"]), set(top["shared_urls"]), top["cos"]):
                top = dict(top, exception="new figures in the opening paragraph")
                best[i] = top
                continue
            out[i] = top
    return (out, best) if return_all_pairs else out


def filter_repeats(entries: list[dict], as_of: str, openai_client=None, n: int = RECENT_EDITIONS,
                   editions: list[dict] | None = None, embed_fn=None) -> tuple[list[dict], list[dict], dict]:
    """Remove entries that repeat an entry of the last n editions. Returns (kept, removed, log). Each removed entry
    is the original dict plus `_deleted_reason` ("repeat of 1 Dec 'Title'") and `_repeat_of`. Never raises: any failure
    leaves the edition unchanged and is recorded in the log."""
    log: dict = {"as_of": as_of, "removed": [], "exceptions": []}
    try:
        if editions is None:
            editions, src = recent_editions(as_of, n)
            log["prior"] = src
        matches, best = find_repeats(entries, editions, openai_client, embed_fn=embed_fn, return_all_pairs=True)
    except Exception as ex:  # noqa: BLE001
        logger.warning(f"repeat filter failed, edition left unchanged: {ex}")
        log["error"] = str(ex)[:300]
        return entries, [], log
    kept, removed = [], []
    for i, e in enumerate(entries):
        m = matches.get(i)
        if best.get(i, {}).get("exception"):
            log["exceptions"].append({**best[i], "title": e.get("title"), "matched_title": best[i]["title"]})
        if not m:
            kept.append(e)
            continue
        from datetime import date as _d
        d = _d.fromisoformat(m["date"])
        label = f"{d.day} {d.strftime('%b')}"
        e = dict(e)
        e["_deleted_reason"] = f"repeat of {label} '{m['title']}'"
        e["_repeat_of"] = {k: m[k] for k in ("date", "title", "kind", "cos", "shared_urls", "rule")}
        removed.append(e)
        log["removed"].append({"title": e.get("title"), "cluster_id": e.get("cluster_id"), "origin": e.get("origin"),
                               "reason": e["_deleted_reason"], **e["_repeat_of"]})
        logger.info(f"REPEAT dropped {e.get('title', '')[:70]!r}: {e['_deleted_reason'][:100]} "
                    f"(cos {m['cos']}, {m['rule']})")
    try:
        log["stranded"] = stranded_sources(removed, kept, editions)
    except Exception as ex:  # noqa: BLE001
        log["stranded_error"] = str(ex)[:300]
    return kept, removed, log


def stranded_sources(removed: list[dict], kept: list[dict], editions: list[dict]) -> list[dict]:
    """Articles cited by a removed entry that no kept entry cites and no earlier edition cited (owner, 9 Dec 2026:
    "a source is still eligible to be included later, even if the theme gets removed"). The 8 Dec first draft put
    the NYT story on A.I. and permitting at the end of a data-center theme; the theme was a repeat, so the story
    went with it and never ran. These are carried into the next synthesis pool (synthesize._carried_over_items).
    Returns [{url (as cited), norm, from_title, item_ids}]."""
    kept_urls: set[str] = set()
    for e in kept:
        kept_urls |= article_urls(e.get("summary") or "")
    prior_urls = {u for ed in editions for r in ed["entries"] for u in r.get("urls") or []}
    prior_text = {(ed["date"], r["title"]): f"{r['title']}\n\n{r['para']}".strip()
                  for ed in editions for r in ed["entries"]}
    out: list[dict] = []
    seen: set[str] = set()
    for e in removed:
        s = e.get("summary") or ""
        cited = article_urls(s)
        ro = e.get("_repeat_of") or {}
        for raw in _MD_LINK_RE.findall(s):
            n = normalize_url(raw)
            if n not in cited or n in kept_urls or n in prior_urls or n in seen:
                continue
            seen.add(n)
            out.append({"url": raw, "norm": n, "from_title": e.get("title") or "",
                        "item_ids": list(e.get("item_ids") or []),
                        "repeat_of_text": prior_text.get((ro.get("date"), ro.get("title")), ro.get("title") or "")})
    return out
