"""Sending: test copies to the owner, and the noon send (shadow or
subscribers). Subscriber mode is a copy of v4b_runner.send_lunch_to_subscribers
so the two stay behaviourally identical."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

import paths
import render
import suppress
from delivery.subscribers import get_subscribers, make_unsubscribe_url

logger = logging.getLogger("noon.sender")
RESEND_BATCH_LIMIT = 100


# 16 Nov 2026: uploads to Resend ran at 40-90 KB/s, so a ~4 MB batch could not finish inside the old 30 s limit and
# the batch was dropped. Batches get a long write/read timeout; single emails keep 30 s.
BATCH_TIMEOUT = httpx.Timeout(180.0, connect=10.0)
BATCH_ATTEMPTS = 2
SEND_BUDGET_SECONDS = 40 * 60          # after this, remaining chunks are recorded as missed instead of retried
RECOVERY_DIR = Path.home() / "work" / "noon" / "recovery"


def _post_resend(api_key: str, url: str, payload, timeout=30, attempts: int = 3, extra_headers: dict | None = None) -> bool:
    last_error = None
    for attempt in range(attempts):
        try:
            resp = httpx.post(
                url,
                headers={"Authorization": f"Bearer {api_key}",
                         "Content-Type": "application/json", **(extra_headers or {})},
                json=payload, timeout=timeout,
            )
            if resp.status_code in (200, 201):
                return True
            logger.warning(f"Resend {resp.status_code} on attempt {attempt + 1}/{attempts}: {resp.text[:300]}")
            last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
            if resp.status_code in (401, 403):
                break
        except Exception as e:  # noqa: BLE001
            last_error = f"{type(e).__name__}: {e}"
            logger.warning(f"Resend request failed on attempt {attempt + 1}/{attempts}: {last_error}")
        if attempt < attempts - 1:
            time.sleep(5 * (attempt + 1))
    logger.error(f"Resend failed after retries: {last_error}")
    return False


def _api_key() -> str:
    key = os.environ.get("RESEND_API_KEY", "")
    if not key:
        raise RuntimeError("RESEND_API_KEY not set")
    return key


# Replies go to the owner. The From stays 'Housing at Noon <pulse@home-economics.us>',
# which is not a mailbox (probe 2026-09-08: mail to it never arrived), so without
# this a reader who hits Reply gets a bounce.
REPLY_TO = os.environ.get("NOON_REPLY_TO", paths.OWNER_EMAIL)


def send_test(draft: dict, tier: str, to: str | None = None) -> bool:
    """One copy of the chosen tier to the owner, subject marked as a test."""
    to = to or paths.OWNER_EMAIL
    premium_html, free_html, _ = render.render_variants(dict(draft, _email_share=True))  # no footer yet (preview adds one)
    html = premium_html if tier == "premium" else free_html
    # Same footer as a subscriber copy (unsubscribe link for the recipient when
    # they are a subscriber, plus the postal address), so a test looks like the
    # real email. Owner asked for this 2026-09-08.
    try:
        from delivery.subscribers import get_subscribers, make_unsubscribe_url
        me = next((u for u in get_subscribers() if u.get("email", "").lower() == to.lower()), None)
        unsub = make_unsubscribe_url(me["user_id"]) if me and me.get("user_id") else None
    except Exception as e:  # noqa: BLE001
        logger.warning(f"test send: no unsubscribe link ({e})")
        unsub = None
    html = render.with_trap(render.with_footer(html, unsub))   # scanner trap, as in the real send (21 Dec 2026)
    subject = f"[TEST – {tier.upper()}] {render.subject(draft['date'])}"
    ok = _post_resend(_api_key(), "https://api.resend.com/emails",
                      {"from": render.EMAIL_FROM, "to": [to], "subject": subject, "html": html,
                       "reply_to": REPLY_TO})
    logger.info(f"test send ({tier}) to {to}: {'ok' if ok else 'FAILED'}")
    return ok


def send_final(draft: dict) -> tuple[bool, str]:
    """The noon send. Returns (ok, log line). Mode from NOON_SEND_MODE."""
    if paths.SEND_MODE == "subscribers":
        return _send_subscribers(draft)
    tier = paths.SHADOW_TIER if paths.SHADOW_TIER in ("free", "premium") else "free"
    html = render.preview(draft, tier)
    ok = _post_resend(_api_key(), "https://api.resend.com/emails",
                      {"from": render.EMAIL_FROM, "to": [paths.OWNER_EMAIL],
                       "subject": render.subject(draft["date"]), "html": html})
    line = f"shadow send ({tier}) to {paths.OWNER_EMAIL}: {'ok' if ok else 'FAILED'}"
    logger.info(line)
    return ok, line


def _share_token(sub: dict, html: str) -> str | None:
    """The recipient's share token, only when the email carries share links (NOON_SHARE_LINKS on); never raises."""
    if "__SHARE_TOKEN__" not in html or not sub.get("user_id"):
        return None
    try:
        import web
        return web.share_token_for(sub["user_id"])
    except Exception as e:  # noqa: BLE001
        logger.warning(f"share token unavailable: {e}")
        return None


def _build_messages(draft: dict, subscribers: list[dict]) -> tuple[list[dict], int, int]:
    premium_html, free_html, _top = render.render_variants(dict(draft, _email_share=True))  # share links only if NOON_SHARE_LINKS
    subject = render.subject(draft["date"])
    emails: list[dict] = []
    n_premium = n_free = 0
    for sub in subscribers:
        premium = bool(sub.get("premium"))
        unsub_url = make_unsubscribe_url(sub["user_id"]) if sub.get("user_id") else None
        if sub.get("user_id") and not unsub_url:
            logger.warning(f"no unsubscribe URL for user {sub['user_id']} (PULSE_UNSUB_SECRET missing?)")
        msg = {"from": render.EMAIL_FROM, "to": [sub["email"]], "subject": subject, "reply_to": REPLY_TO,
               "html": render.with_trap(render.with_footer(premium_html if premium else free_html, unsub_url,
                                          share_token=_share_token(sub, premium_html if premium else free_html))),
               # tags come back on every Resend webhook event, so clicks.db can group by edition and tier
               "tags": [{"name": "edition", "value": draft["date"]},
                        {"name": "tier", "value": "premium" if premium else "free"}]}
        if unsub_url:
            msg["headers"] = {"List-Unsubscribe": f"<{unsub_url}>",
                              "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}
        if premium:
            n_premium += 1
        else:
            n_free += 1
        emails.append(msg)
    return emails, n_premium, n_free


def _idem_key(date: str, chunk: list[dict]) -> str:
    """Resend de-duplicates a batch posted twice with the same Idempotency-Key, so a retry after a read timeout
    cannot double-deliver that exact batch."""
    h = hashlib.sha1((date + "|" + ",".join(sorted(m["to"][0].lower() for m in chunk))).encode()).hexdigest()
    return f"noon-{date}-{h[:24]}"


def _send_chunk(api_key: str, date: str, chunk: list[dict], deadline: float) -> tuple[list[dict], list[dict]]:
    """Post one batch; if it fails, split it in half and try each half. Returns (sent, failed)."""
    if time.monotonic() < deadline and _post_resend(
            api_key, "https://api.resend.com/emails/batch", chunk, timeout=BATCH_TIMEOUT,
            attempts=BATCH_ATTEMPTS, extra_headers={"Idempotency-Key": _idem_key(date, chunk)}):
        return chunk, []
    if len(chunk) > 1 and time.monotonic() < deadline:
        logger.warning(f"batch of {len(chunk)} failed; splitting in half")
        mid = len(chunk) // 2
        s1, f1 = _send_chunk(api_key, date, chunk[:mid], deadline)
        s2, f2 = _send_chunk(api_key, date, chunk[mid:], deadline)
        return s1 + s2, f1 + f2
    return [], chunk


def _failed_path(date: str) -> Path:
    return RECOVERY_DIR / f"failed_{date}.json"


def _record_failed(date: str, failed: list[dict]) -> Path:
    """Always writes failed_<date>.json (the serverhealth 'noon-partial' check watches for it). If the recovery
    folder cannot be written, falls back to the log folder and finally to the log itself, so the list is never lost."""
    emails = sorted({m["to"][0] for m in failed}, key=str.lower)
    body = json.dumps({"date": date, "recorded_at": datetime.now(timezone.utc).isoformat(),
                       "count": len(emails), "emails": emails}, indent=1)
    path = _failed_path(date)
    for target in (path, Path.home() / "work" / "noon" / "logs" / f"failed_{date}.json"):
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body)
            return target
        except Exception as e:  # noqa: BLE001
            logger.error(f"could not write {target}: {e}")
    logger.error(f"FAILED RECIPIENTS for {date}: {emails}")
    return path


def _telegram(text: str) -> None:
    """Telegram notice through tgnotify, the same bot the server-health alerts use. Never raises."""
    try:
        import subprocess
        subprocess.run([str(Path.home() / ".local" / "bin" / "tgnotify"), text], capture_output=True, timeout=30)
    except Exception as e:  # noqa: BLE001
        logger.error(f"telegram notice failed: {e}")


def _send_subscribers(draft: dict) -> tuple[bool, str]:
    api_key = _api_key()
    date = draft["date"]
    subs, suppressed = suppress.filter_subscribers(get_subscribers())
    if suppressed:
        logger.warning(f"{len(suppressed)} addresses skipped: 3+ bounces in 30 days (see suppress.py)")
    emails, n_premium, n_free = _build_messages(draft, subs)
    deadline = time.monotonic() + SEND_BUDGET_SECONDS
    chunks = [emails[i:i + RESEND_BATCH_LIMIT] for i in range(0, len(emails), RESEND_BATCH_LIMIT)]
    sent = 0
    failed: list[dict] = []
    for chunk in chunks:
        try:
            ok_part, bad_part = _send_chunk(api_key, date, chunk, deadline)
        except Exception as e:  # noqa: BLE001
            logger.error(f"batch raised {e!r}; counting its {len(chunk)} recipients as not sent")
            ok_part, bad_part = [], chunk
        sent += len(ok_part)
        failed += bad_part
        if bad_part:
            logger.error(f"{len(bad_part)} of a batch of {len(chunk)} not sent in the main pass")
    if failed:        # one more pass over everything that failed, in small batches, with a fresh time budget
        logger.warning(f"final retry pass over {len(failed)} recipients")
        retry_deadline = time.monotonic() + SEND_BUDGET_SECONDS // 2
        again, failed_now = [], []
        for i in range(0, len(failed), 25):
            try:
                ok_part, bad_part = _send_chunk(api_key, date, failed[i:i + 25], retry_deadline)
            except Exception as e:  # noqa: BLE001
                logger.error(f"retry batch raised {e!r}")
                ok_part, bad_part = [], failed[i:i + 25]
            again += ok_part
            failed_now += bad_part
        sent += len(again)
        failed = failed_now
    line = f"subscriber send: {sent}/{len(emails)} ({n_premium} premium, {n_free} free)"
    if suppressed:
        line += f"; {len(suppressed)} suppressed for repeat bounces"
    if failed:
        path = _record_failed(date, failed)
        line += f"; {len(failed)} NOT SENT, addresses in {path} (run: cli.py resend_missed {date})"
        _telegram(f"Housing at Noon: {len(failed)} recipients did NOT receive the {date} edition "
                  f"({sent}/{len(emails)} sent). List: {path}. On the server run cli.py resend_missed {date}.")
        send_alert(f"{len(failed)} recipients missed the {date} edition",
                   f"{line}\nAfter checking nobody in the file received it, run on the server:\n"
                   f"cd /home/aziz/work/HomeEconomics/pulse/editor && /home/aziz/work/pulse-venv/bin/python cli.py resend_missed {date}")
    logger.info(line)
    return sent > 0, line


def _delivered_emails(date: str) -> set[str]:
    """Addresses with an email.delivered webhook event for this edition (clicks.db, read-only)."""
    import sqlite3
    db = Path.home() / "work" / "noon" / "clicks.db"
    try:
        c = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        rows = c.execute("SELECT DISTINCT lower(email) FROM events WHERE type='email.delivered' AND edition=?", (date,)).fetchall()
        c.close()
        return {r[0] for r in rows if r[0]}
    except Exception as e:  # noqa: BLE001
        logger.warning(f"could not read delivered events: {e}")
        return set()


def resend_missed(date: str, draft: dict, dry_run: bool = False, skip_delivered: bool = True) -> str:
    """Send the edition only to the addresses recorded in failed_<date>.json. Manual only (never called by a timer).
    The file is renamed to .sending first (atomic), so two runs cannot both send; addresses that still fail are
    written back to failed_<date>.json. Addresses already delivered according to webhook events are skipped."""
    path = _failed_path(date)
    if not path.exists():
        return f"no {path.name}: nothing to resend"
    want = {e.lower() for e in json.loads(path.read_text())["emails"]}
    if skip_delivered:
        done = want & _delivered_emails(date)
        want -= done
    else:
        done = set()
    subs = [s for s in get_subscribers() if s.get("email", "").lower() in want]
    gone = want - {s["email"].lower() for s in subs}
    emails, _, _ = _build_messages(draft, subs)
    summary = f"{len(emails)} to send, {len(done)} skipped (already delivered), {len(gone)} no longer subscribed"
    if dry_run or not emails:
        return f"dry run: {summary}" if dry_run else summary
    claim = path.with_suffix(".sending")
    try:
        os.rename(path, claim)
    except FileNotFoundError:
        return "another resend_missed run has claimed the file; nothing sent"
    api_key = _api_key()
    deadline = time.monotonic() + SEND_BUDGET_SECONDS
    sent_n, failed = 0, []
    for i in range(0, len(emails), 25):
        ok_part, bad_part = _send_chunk(api_key, date, emails[i:i + 25], deadline)
        sent_n += len(ok_part)
        failed += bad_part
    if failed:
        _record_failed(date, failed)
    claim.rename(path.with_name(f"missed_resent_{date}_{int(time.time())}.json"))
    return f"{summary}; resent {sent_n}, still failing {len(failed)}" + (f" (kept in {path.name})" if failed else "")


def send_notification(date: str, magic_url: str, shown: int, total: int) -> bool:
    """'Your draft is ready' email to the owner with the one-tap edit link."""
    label = render.date_label(date)
    html = (
        '<div style="font-family:-apple-system,Helvetica,Arial,sans-serif;font-size:17px;'
        'line-height:1.5;color:#3D3733;max-width:560px;margin:0 auto;padding:24px 16px;">'
        f'<p style="margin:0 0 16px 0;">The Housing at Noon draft for {label} is ready. '
        f'It has {total} themes; free readers currently get {shown}.</p>'
        f'<p style="margin:0 0 24px 0;"><a href="{magic_url}" style="display:inline-block;'
        'background:#0BB4FF;color:#ffffff;text-decoration:none;padding:12px 20px;'
        'font-size:16px;">Edit today&rsquo;s edition</a></p>'
        '<p style="margin:0;font-size:14px;color:#888888;">It is held and will not send until you release it. '
        'Open the editor and press Resume today&rsquo;s send: before 11:59 am ET it goes out at 11:59; '
        'after that it sends at once (until 6 pm ET).</p></div>'
    )
    ok = _post_resend(_api_key(), "https://api.resend.com/emails",
                      {"from": render.EMAIL_FROM, "to": [paths.OWNER_EMAIL],
                       "subject": f"Draft ready: {render.subject(date)}", "html": html})
    logger.info(f"draft-ready notification for {date}: {'ok' if ok else 'FAILED'}")
    return ok


def send_alert(subject: str, text: str) -> bool:
    """Plain-text problem report to the owner (used by the timers)."""
    try:
        return _post_resend(_api_key(), "https://api.resend.com/emails",
                            {"from": render.EMAIL_FROM, "to": [paths.OWNER_EMAIL],
                             "subject": f"[Housing at Noon] {subject}", "text": text})
    except Exception as e:  # noqa: BLE001
        logger.error(f"alert could not be sent: {e}")
        return False
