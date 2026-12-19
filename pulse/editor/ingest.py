"""Turn today's stored v4b brief into an editable draft.

Reads the synced production DB read-only, never writes it. Idempotent:
if today's draft exists nothing happens (unless replace=True).
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from datetime import datetime, timezone

import paths
import drafts
from delivery.email_lunch import FREE_ENTRY_COUNT, _intro_text, apply_house_style_md, _fix_sentence_starts
from delivery.own_posts import load_own_posts
from own_posts_apify import fetch_own_linkedin_posts, fetch_own_posts
from links import clean_draft

logger = logging.getLogger("noon.ingest")

# Keys the renderer or the editor use. Everything else in the stored brief
# (391 headlines, starred emails, journal lists…) is left out of the draft.
KEEP_KEYS = {
    "date", "intro", "entries", "paper_of_the_day", "conversation_pulse", "pulse",
    "_press_mentions", "_own_posts", "_briefing_id", "_v4b_meta", "_url_audit",
    "_rate_warnings", "_rate_check",  # live-rate check (owner, 26 Oct 2026)
}


def _et_date(created_at: str) -> str:
    dt = datetime.fromisoformat(created_at)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(drafts.ET).strftime("%Y-%m-%d")


def latest_brief_for(date: str) -> tuple[int, dict] | None:
    """Newest daily_v4b_attach row created on `date` (US Eastern)."""
    conn = sqlite3.connect(f"file:{paths.PULSE_DB}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT id, created_at FROM briefings WHERE briefing_type = 'daily_v4b_attach' "
            "ORDER BY id DESC LIMIT 10"
        ).fetchall()
        for rid, created in rows:
            if _et_date(created) == date:
                body = conn.execute("SELECT content_json FROM briefings WHERE id = ?", (rid,)).fetchone()[0]
                brief = json.loads(body)
                if "_own_posts" not in brief:
                    try:
                        brief["_own_posts"] = load_own_posts(conn)
                    except Exception as e:  # noqa: BLE001
                        logger.warning(f"own posts unavailable: {e}")
                        brief["_own_posts"] = []
                return rid, brief
        return None
    finally:
        conn.close()


_ABSTRACT_LABEL_RE = re.compile(r"^\s*(?:ABSTRACT|SUMMARY|(?:Abstract|Summary)(?=\s*[:.\u2014-]|\s+[A-Z]))\s*[:.\u2014-]?\s*")
_OWN_PNG_RE = re.compile(r"(https://noon\.homeeconomics\.us/images/own/[A-Za-z0-9_./-]+?\.png)")
CHART_WIDTH = 1920


def ensure_chart_width(draft: dict) -> list[tuple[str, int]]:
    """Owner rule (memory charts-1920-sharp): every chart image in an edition is 1920 px wide. Callback images of
    older own-publications are natively 1200-1332 px (Substack originals, or hand-made _hd copies), and went out at
    that size on 1-3 Dec 2026. Any hosted /images/own/*.png narrower than 1920 gets a sibling '<name>_w1920.png'
    (Lanczos resize; this gives uniform dimensions, it cannot add detail the original never had) and the draft links
    to it. The original file is never touched. Returns [(url, original_width)] for what was changed."""
    from PIL import Image
    from own_chart_meta import IMAGES_ROOT
    changed: list[tuple[str, int]] = []
    cache: dict[str, str] = {}

    def fix(url: str) -> str:
        if url in cache:
            return cache[url]
        out = url
        try:
            src = IMAGES_ROOT / url.split("/images/", 1)[1]
            if src.exists() and not src.stem.endswith("_w1920"):
                with Image.open(src) as im:
                    w, h = im.size
                    if w < CHART_WIDTH:
                        dest = src.with_name(src.stem + "_w1920.png")
                        if not dest.exists():
                            big = im.convert("RGBA" if im.mode in ("RGBA", "LA", "P") else "RGB")
                            big = big.resize((CHART_WIDTH, round(h * CHART_WIDTH / w)), Image.LANCZOS)
                            big.save(dest, "PNG", optimize=True)
                        out = url[: -len(src.name)] + dest.name
                        changed.append((url, w))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"chart width check skipped for {url}: {e}")
        cache[url] = out
        return out

    def walk(o):
        if isinstance(o, str):
            return _OWN_PNG_RE.sub(lambda m: fix(m.group(1)), o)
        if isinstance(o, list):
            return [walk(x) for x in o]
        if isinstance(o, dict):
            return {k: walk(v) for k, v in o.items()}
        return o

    for k in ("intro", "entries", "paper_of_the_day"):
        if k in draft:
            draft[k] = walk(draft[k])
    return changed


def build_draft(brief: dict, date: str) -> dict:
    entries = [e for e in (brief.get("entries") or []) if isinstance(e, dict)]
    entries.sort(key=lambda e: (e.get("rank") is None, e.get("rank", 10**6)))
    for i, e in enumerate(entries, start=1):
        e["rank"] = i
        # Explicit tiers from the start; the renderer's fallback (top-N) is
        # reproduced here so an unedited draft renders exactly as before.
        e.setdefault("tier", "free" if i <= FREE_ENTRY_COUNT else "premium")
    draft = {k: v for k, v in brief.items() if k in KEEP_KEYS}
    draft["entries"] = entries
    # Entries the v4b repeat filter removed (repeats of the last 5 editions) arrive with a _deleted_reason; the editor
    # lists them under "deleted" so the owner can restore one.
    draft["_deleted_entries"] = [dict(e, tier=e.get("tier") or "premium")
                                 for e in (brief.get("_deleted_entries") or []) if isinstance(e, dict)]
    # The masthead date is the send date, not the v1 brief's date field
    # (the stored brief carries the previous day's date).
    draft["_brief_date"] = brief.get("date")
    draft["date"] = date
    if not (isinstance(draft.get("intro"), str) and draft["intro"].strip()):
        draft["intro"] = _intro_text(brief, entries)[0]
    apply_house_style(draft)
    return draft


def apply_house_style(draft: dict) -> None:
    """House style, applied once when the draft is built (owner, 9 Dec 2026: "once you've generated the draft,
    you should not be applying these other rules"). Rendering a draft with _house_style_done shows it as written."""
    for e in draft.get("entries") or []:
        if isinstance(e, dict):
            t = (e.get("title") or "").strip()
            e["title"] = t[:1].upper() + t[1:]
            if isinstance(e.get("summary"), str):
                e["summary"] = apply_house_style_md(e["summary"])
    p = draft.get("paper_of_the_day")
    if isinstance(p, dict) and isinstance(p.get("summary"), str):
        # journal feeds often start the text with their own label ("ABSTRACT Rising wealth..."); drop it (owner, 15 Dec 2026)
        p["summary"] = _ABSTRACT_LABEL_RE.sub("", p["summary"], count=1)
        p["summary"] = apply_house_style_md(p["summary"])
    if isinstance(draft.get("intro"), str):
        draft["intro"] = _fix_sentence_starts(draft["intro"])
    draft["_house_style_done"] = True


def ingest(date: str | None = None, replace: bool = False) -> dict | None:
    date = date or drafts.today_et()
    existing = drafts.get(date)
    if existing and not replace:
        # 15 Dec 2026: the draft was built from a 4 am brief and never rebuilt from the 6:54 am one. An untouched
        # draft (version 1, still held) whose brief was written before 10:30 UTC is rebuilt once a newer brief exists.
        try:
            newer = latest_brief_for(date)
            if (newer and existing.get("source_id") and newer[0] > existing["source_id"]
                    and existing.get("version") == 1 and existing.get("status") == "held"):
                conn = sqlite3.connect(f"file:{paths.PULSE_DB}?mode=ro", uri=True)
                try:
                    made = conn.execute("SELECT created_at FROM briefings WHERE id = ?", (existing["source_id"],)).fetchone()
                finally:
                    conn.close()
                if made and datetime.fromisoformat(made[0]).astimezone(timezone.utc).strftime("%H%M") < "1030":
                    logger.info(f"draft {date} is untouched and came from early brief #{existing['source_id']}; "
                                f"rebuilding from brief #{newer[0]}")
                    return ingest(date, replace=True)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"stale-draft check skipped: {e}")
        return existing
    found = latest_brief_for(date)
    if not found:
        logger.info(f"no v4b brief in {paths.PULSE_DB} for {date} yet")
        return None
    rid, brief = found
    draft = build_draft(brief, date)
    try:
        clean_draft(draft)  # resolve tracking redirects, rebuild outlets
    except Exception as e:  # noqa: BLE001
        logger.warning(f"link cleaning skipped: {e}")
    if not draft.get("_own_posts"):
        # The list scrape cannot include the owner (X forbids adding yourself
        # to your own list), so pull the timeline directly when a key is set.
        draft["_own_posts"] = fetch_own_posts()
    if not any(p.get("platform") == "linkedin" for p in draft.get("_own_posts") or []):
        # Owner, 2026-09-17: include his LinkedIn posts alongside the X posts.
        draft["_own_posts"] = list(draft.get("_own_posts") or []) + fetch_own_linkedin_posts()
    try:
        # Owner, 2026-10-21: a theme about a data release gets a chart of the fresh data.
        import release_charts
        for r in release_charts.apply(draft, date):
            logger.info(f"release chart {r['key']}: {r.get('action')} {r.get('url') or r.get('note') or r.get('error') or ''}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"release charts skipped: {e}")
    try:
        for url, w in ensure_chart_width(draft):
            logger.info(f"chart {url} was {w} px wide; draft now links its {CHART_WIDTH} px copy")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"chart width step skipped: {e}")
    # Owner, 18 Dec 2026: every edition uses the scannable layout; draft each theme's summary lines now, so the
    # owner edits them in the editor (a failure leaves a theme without them; it then renders as before, and the
    # editor's Redraft button can fill it in).
    draft["layout"] = "scannable"
    # Owner, 19 Dec 2026: ten themes a day; the rest wait under "deleted" in the editor (restorable), and the day's
    # other pieces go to Odds and ends (odds.py).
    cut: list[dict] = []
    try:
        import odds
        cut = odds.cap_themes(draft)
        if cut:
            logger.info(f"kept the top {odds.MAX_THEMES} themes; {len(cut)} moved to deleted")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"theme cap skipped: {e}")
    try:
        import scan
        failed = scan.draft_all(draft)
        if cut:  # summaries for the cut themes too, so one restored in the editor renders in the same layout
            failed += scan.draft_all({"entries": cut})
        if failed:
            logger.warning(f"scan summaries failed for {len(failed)} theme(s): {failed}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"scan summaries skipped: {e}")
    try:
        import odds
        picked = odds.build(draft, rid, cut)
        logger.info(f"odds and ends: {len(picked)} pieces")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"odds and ends skipped: {e}")
    row = drafts.create(date, rid, draft, replace=replace)
    logger.info(f"draft {date} created from briefing #{rid} ({len(draft['entries'])} entries)")
    _relay_rate_warnings(draft, date)
    return row


def _relay_rate_warnings(draft: dict, date: str) -> None:
    """Owner, 26 Oct 2026: stale mortgage-rate / 10-year figures found by the
    v4b post-write check go to Telegram. The v4b run sends it itself only when
    its machine has tgnotify; the GitHub runner does not, so it is sent here."""
    warnings = draft.get("_rate_warnings") or []
    if not warnings or (draft.get("_rate_check") or {}).get("telegram_sent"):
        return
    try:
        from analysis.market_rates import notify_rate_warnings
        ok = notify_rate_warnings(
            warnings, f"Housing at Noon draft {date}: {len(warnings)} rate figure(s) differ "
                      f"from the live numbers. Not auto-fixed; check before sending.")
        logger.info(f"rate warnings ({len(warnings)}) telegram {'sent' if ok else 'NOT sent'}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"rate warnings not relayed: {e}")
