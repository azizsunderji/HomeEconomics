"""Turn today's stored v4b brief into an editable draft.

Reads the synced production DB read-only, never writes it. Idempotent:
if today's draft exists nothing happens (unless replace=True).
"""
from __future__ import annotations

import json
import logging
import sqlite3
from datetime import datetime, timezone

import paths
import drafts
from delivery.email_lunch import FREE_ENTRY_COUNT, _intro_text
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
    return draft


def ingest(date: str | None = None, replace: bool = False) -> dict | None:
    date = date or drafts.today_et()
    existing = drafts.get(date)
    if existing and not replace:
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
