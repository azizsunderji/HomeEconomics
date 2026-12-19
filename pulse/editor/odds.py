"""Ten themes and an "Odds and ends" list (owner, 19 Dec 2026: "I only want 10 themes every day, just to keep it easier
for people to read and for me to edit. Use only the top themes ... let's add an odds and ends section after the themes
but before the paper. It should have a left column with the name of the source ... and then a right column with the
headline, and that should be hyperlinked. All of those should be paywalled in the free edition and should flow through
to the actual source in the premium edition.")

Run at ingest, on the server, from the stored v4b brief (pulse.db, read only):
  cap_themes(draft)        keeps the top MAX_THEMES entries; the rest move to _deleted_entries (restorable in the editor)
  build(draft, rid)        picks the odds-and-ends pieces from the brief's corpus window and stores
                           draft["odds_ends"] = [{source, headline, url, item_id}]

Selection: corpus items in the brief's window that no kept theme uses or cites (the themes cut at ten come first), one
Claude call to choose distinct U.S. housing pieces not already covered and to write a plain headline for posts that have
none. Source names and URLs come from the database, never from the model. A failure leaves the list empty; the edition
then renders without the section."""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import paths
from delivery.email_lunch import _source_name_for_host, _host_of

logger = logging.getLogger("noon.odds")
MAX_THEMES = 10
MAX_ODDS = 12
MIN_RELEVANCE = 75
MAX_CANDIDATES = 160
MODEL = os.environ.get("NOON_ODDS_MODEL", "claude-opus-5-5")
OWN_HOSTS = ("homeeconomics.substack.com", "home-economics.us", "homeeconomics.us")
OWN_HANDLES = {"@azizsunderji"}
SOCIAL = {"twitter", "bluesky"}
_LINK_RE = re.compile(r"\]\((https?://[^)\s]+)\)")


def _norm(url: str) -> str:
    p = urlsplit(url or "")
    return ((p.hostname or "").lower().removeprefix("www.") + p.path.rstrip("/")).lower()


def cap_themes(draft: dict, keep: int = MAX_THEMES) -> list[dict]:
    """Keep the top `keep` entries (by rank); move the rest to _deleted_entries with a reason. Returns the moved ones."""
    es = sorted([e for e in draft.get("entries") or [] if isinstance(e, dict)],
                key=lambda e: (e.get("rank") is None, e.get("rank", 10**6)))
    if len(es) <= keep:
        return []
    kept, cut = es[:keep], es[keep:]
    for e in cut:
        e["_deleted_reason"] = f"below today's top {keep}"
        e["tier"] = e.get("tier") or "premium"
    draft["entries"] = kept
    draft["_deleted_entries"] = list(draft.get("_deleted_entries") or []) + cut
    return cut


def _item_ids(e: dict) -> set[int]:
    out: set[int] = set()
    for k in ("item_ids", "theme_item_ids", "attached_item_ids"):
        for i in e.get(k) or []:
            try:
                out.add(int(i))
            except (TypeError, ValueError):
                pass
    return out


def _public_url(url: str) -> str | None:
    """The address a reader can open, or None for private or useless links (mail, bare homepages)."""
    try:
        from links import _google_url, _awstrack, _strip_tracking
        url = _google_url(url) or _awstrack(url) or url
        url = _strip_tracking(url)
    except Exception:  # noqa: BLE001
        pass
    p = urlsplit(url or "")
    host = (p.hostname or "").lower()
    if not host or "mail.google.com" in host or host.endswith(OWN_HOSTS):
        return None
    if p.path in ("", "/") and not p.query:
        return None
    return url


def _source(row: dict, url: str) -> str:
    src, author, feed = row["source"], (row["author"] or "").strip(), (row["feed_name"] or "").strip()
    if src in SOCIAL:
        h = author if author.startswith("@") else ("@" + author if author else "")
        return h or ("X" if src == "twitter" else "Bluesky")
    if src == "linkedin":
        return author or "LinkedIn"
    if src == "substack" and feed and "substack.com/redirect" not in url:
        return re.sub(r"\s+Real Estate News?$", "", feed)
    host = _host_of(url)
    from delivery.email_lunch import _SOURCE_NAMES
    known = any(".".join(host.split(".")[i:]) in _SOURCE_NAMES for i in range(len(host.split(".")) - 1))
    if not known and src == "rss" and feed:  # the feed's own name ("The Urbanist") beats a guessed one ("Theurbanist")
        return re.sub(r"\s*\((?:via|from)\b[^)]*\)\s*$", "", feed, flags=re.I)   # "Inman (via Google News)"
    return _source_name_for_host(host) or feed or author


def _candidates(draft: dict, rid: int, cut: list[dict]) -> list[dict]:
    conn = sqlite3.connect(f"file:{paths.PULSE_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        made, body = conn.execute("SELECT created_at, content_json FROM briefings WHERE id = ?", (rid,)).fetchone()
        brief = json.loads(body)
        hours = int(((brief.get("_v4b_meta") or {}).get("counts") or {}).get("lookback_hours") or 24)
        end = datetime.fromisoformat(made)
        end = end if end.tzinfo else end.replace(tzinfo=timezone.utc)
        start = end - timedelta(hours=hours)
        kept = draft.get("entries") or []
        used = set().union(*[_item_ids(e) for e in kept]) if kept else set()
        cited = {_norm(u) for e in kept for u in _LINK_RE.findall(e.get("summary") or "")}
        first = set().union(*[_item_ids(e) for e in cut]) if cut else set()
        rows = conn.execute(
            "SELECT id, source, feed_name, author, title, body, url, relevance_score FROM items "
            "WHERE collected_at >= ? AND collected_at <= ? AND relevance_score >= ? "
            "ORDER BY relevance_score DESC, id DESC",
            (start.isoformat(), end.isoformat(), MIN_RELEVANCE)).fetchall()
        extra = []
        if first:
            q = ",".join("?" * len(first))
            extra = conn.execute(f"SELECT id, source, feed_name, author, title, body, url, relevance_score FROM items "
                                 f"WHERE id IN ({q})", tuple(first)).fetchall()
    finally:
        conn.close()
    out, seen = [], set()
    for r in list(extra) + list(rows):
        r = dict(r)
        if r["id"] in used or r["id"] in seen:
            continue
        if (r["author"] or "").lower() in OWN_HANDLES:
            continue
        url = _public_url(r["url"])
        if not url or _norm(url) in cited:
            continue
        seen.add(r["id"])
        out.append({"id": r["id"], "kind": "post" if r["source"] in SOCIAL | {"linkedin"} else "article",
                    "source": _source(r, url), "title": " ".join((r["title"] or "").split())[:200],
                    "text": " ".join((r["body"] or "").split())[:300], "url": url,
                    "from_cut_theme": r["id"] in first})
        if len(out) >= MAX_CANDIDATES:
            break
    return out


SYSTEM = """You choose the "Odds and ends" list for Housing at Noon, a daily U.S. housing-market brief by Aziz Sunderji.
The brief's themes are listed first; the list collects other worthwhile pieces from the same day that the themes do not
cover. Choose at most {n} pieces from the candidates:
- about U.S. housing, real estate, homebuilding, mortgages, rents, land use or housing policy (local stories welcome);
- NOT about a story a theme already covers (the same release, deal, study or argument), and no two picks on one story;
- worth a reader's click: reporting, data, research, a substantive argument or a notable local development; skip event
  invitations, promotions, sales pitches, jokes, replies that make no sense alone, and anything off topic;
- a mix of outlets and voices; prefer candidates marked from_cut_theme when they are as good.
Order the picks from most to least important. For each pick give a headline:
- article: the publication's own headline, cleaned only (sentence case, no site name, no trailing punctuation);
- post: a plain, factual headline of at most 12 words saying what the post says, using only facts in the post, no
  hype, no quotation marks, no colon.
Return JSON only: {{"picks": [{{"id": <candidate id>, "headline": "..."}}]}}"""


def _choose(draft: dict, cands: list[dict], client=None) -> list[dict]:
    import anthropic
    client = client or anthropic.Anthropic()
    themes = "\n".join(f"- {e.get('title')}: {((e.get('scan') or {}).get('what_happened') or '').replace('==', '')}"
                       for e in draft.get("entries") or [])
    lines = "\n".join(json.dumps({k: c[k] for k in ("id", "kind", "source", "title", "text", "from_cut_theme")},
                                 ensure_ascii=False) for c in cands)
    msg = f"Today's themes:\n{themes}\n\nCandidates (one JSON object per line):\n{lines}"
    last = None
    for _ in range(2):
        r = client.messages.create(model=MODEL, max_tokens=4000, system=SYSTEM.format(n=MAX_ODDS),
                                   messages=[{"role": "user", "content": msg}])
        raw = "".join(b.text for b in r.content if getattr(b, "type", "") == "text")
        try:
            j = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
            return [p for p in j.get("picks") or [] if isinstance(p, dict)]
        except ValueError as e:
            last = e
    raise RuntimeError(f"odds and ends: unusable reply ({last})")


def build(draft: dict, rid: int, cut: list[dict] | None = None, client=None) -> list[dict]:
    """Fill draft["odds_ends"] (in place) and return it."""
    cands = _candidates(draft, rid, cut or [])
    if not cands:
        draft["odds_ends"] = []
        return []
    by_id = {c["id"]: c for c in cands}
    out, seen_urls = [], set()
    for p in _choose(draft, cands, client):
        try:
            c = by_id.get(int(p.get("id")))
        except (TypeError, ValueError):
            c = None
        head = " ".join(str(p.get("headline") or "").split()).rstrip(".")
        if not c or not head or not c["source"] or _norm(c["url"]) in seen_urls:
            continue
        seen_urls.add(_norm(c["url"]))
        out.append({"source": c["source"], "headline": head, "url": c["url"], "item_id": c["id"]})
        if len(out) >= MAX_ODDS:
            break
    _resolve_trackers(out)
    draft["odds_ends"] = out
    return out


_TRACKER_RE = re.compile(r"substack\.com/redirect/|/redirect/|click\.|links\.|track", re.I)


def _resolve_trackers(rows: list[dict]) -> None:
    """Newsletter click-trackers (Substack /redirect/ and the like) -> the article; the source then names its host
    unless the row already names a person or a feed."""
    from concurrent.futures import ThreadPoolExecutor
    try:
        import links
    except Exception:  # noqa: BLE001
        return
    todo = [r for r in rows if _TRACKER_RE.search(r["url"])]

    def one(r):
        new = links.resolve(r["url"])
        if new and new != r["url"]:
            r["url"] = new
            if r["source"] in ("", "Substack"):
                r["source"] = _source_name_for_host(_host_of(new)) or r["source"]
    with ThreadPoolExecutor(max_workers=6) as ex:
        list(ex.map(one, todo))
