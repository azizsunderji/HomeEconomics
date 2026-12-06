"""Shared send path for the 11:59 ET timer (cli.py) and the editor's release-after-send-time (app.py).

16 Nov 2026 (owner): an edition held in the editor and released 8 seconds after the 11:59 timer had looked at it
never sent, and the label said "Sends at noon ET". Now:
  - the label states the real cutoff (11:59 am ET);
  - releasing a held edition for today after 11:59 and before 6 pm ET sends it at once, through the same
    drafts.claim_send the timer uses, so it cannot send twice;
  - after 6 pm ET the editor says so and nothing is sent automatically;
  - the timer re-checks every minute from 12:01 to 12:10 ET (cli.py send, "late" runs);
  - when the 11:59 run skips a held edition, the owner gets a Telegram message.
"""
from __future__ import annotations

import logging
import subprocess
from datetime import datetime, time
from pathlib import Path

import drafts
import paths
import sender

logger = logging.getLogger("noon.sendflow")

SEND_TIME = time(11, 59)
SEND_TIME_LABEL = "11:59 am ET"
CUTOFF = time(18, 0)
CUTOFF_LABEL = "6 pm ET"
TGNOTIFY = Path.home() / ".local" / "bin" / "tgnotify"


def now_et() -> datetime:
    return datetime.now(drafts.ET)


def phase(date: str, now: datetime | None = None) -> str:
    """'before' (send time not reached), 'after_send' (passed, same day, before the cutoff), 'after_cutoff'."""
    now = now or now_et()
    today = now.strftime("%Y-%m-%d")
    if date > today:
        return "before"
    if date < today:
        return "after_cutoff"
    t = now.time()
    if t < SEND_TIME:
        return "before"
    return "after_send" if t < CUTOFF else "after_cutoff"


def status_label(row: dict, now: datetime | None = None) -> str:
    st = row["status"]
    if st == "sent":
        return "Sending now" if (row.get("send_log") or "").startswith("sending (") else "Sent"
    if st == "held":
        return "Held — will not send"
    if phase(row["date"], now) == "before":
        return f"Sends at {SEND_TIME_LABEL}"
    return "Send time passed — not sent (use Send now)"


def send_edition(date: str, who: str, row: dict | None = None, claimed: bool = False) -> tuple[str, str]:
    """Claim and send one edition exactly as the timer does. Returns (outcome, text), outcome in
    'sent' | 'skipped' | 'failed'. Send failures alert the owner."""
    row = row or drafts.get(date)
    if row is None:
        return "skipped", "no draft"
    if not claimed and not drafts.claim_send(date, who):
        return "skipped", "already sent or a send is in progress"
    try:
        ok, line = sender.send_final(row["json"])
    except Exception as e:  # noqa: BLE001
        drafts.release_send(date, repr(e))
        sender.send_alert(f"Send FAILED for {date}", f"{who}: {e!r}")
        return "failed", repr(e)
    if not ok:
        drafts.release_send(date, line)
        sender.send_alert(f"Send FAILED for {date}", line)
        return "failed", line
    drafts.set_status(date, "sent", send_log=f"{who}: {line}")
    try:
        import pdf
        pdf.publish_pdf(row["json"])
    except Exception as e:  # noqa: BLE001
        logger.error(f"pdf generation failed: {e}")
        sender.send_alert("PDF generation failed", str(e))
    return "sent", line


def notify_owner(text: str) -> bool:
    """Telegram message via the existing tgnotify (same bot as the server-health alerts)."""
    try:
        r = subprocess.run([str(TGNOTIFY), text], capture_output=True, text=True, timeout=30)
        return r.returncode == 0
    except Exception as e:  # noqa: BLE001
        logger.error(f"telegram notice failed: {e}")
        return False


def notify_hold_skipped(date: str) -> None:
    marker = paths.LOG_DIR / f"hold_notice_{date}"
    if marker.exists():
        return
    t = now_et().strftime("%-I:%M %p ET")
    ok = notify_owner(
        f"Housing at Noon: the {SEND_TIME_LABEL} send for {date} was skipped at {t} because the edition is held. "
        f"If you release it in the editor (Resume) before {CUTOFF_LABEL} today, it now sends immediately.")
    if ok:
        marker.write_text(t)
