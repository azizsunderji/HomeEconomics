"""Timer entry points.

  python cli.py ingest   every 10 min 11:00–15:59 UTC: create today's draft
                         from the synced brief and email the edit link once
  python cli.py send     11:59 ET (lands at noon): send today's draft unless held/sent

Housing at Noon is a Monday-to-Friday product: ingest and send do nothing on a
Saturday or Sunday date unless --force is given. The timers are already
Mon..Fri; this guard covers a Persistent catch-up run after downtime and
manual starts.
  python cli.py render --tier free --out x.html
  python cli.py test --tier premium
  python cli.py pdf [--date]   write the edition PDF (also runs after every send)
"""
from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from pathlib import Path

import paths
import auth
import ingest
import render
import sender
import drafts
import sendflow

paths.LOG_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s",
    handlers=[logging.StreamHandler(sys.stdout),
              logging.FileHandler(paths.LOG_DIR / "cli.log")],
)
logger = logging.getLogger("noon.cli")


def is_weekend(date: str) -> bool:
    """True for a Saturday or Sunday date (YYYY-MM-DD)."""
    return datetime.strptime(date, "%Y-%m-%d").weekday() >= 5


def cmd_ingest(args) -> int:
    date = args.date or drafts.today_et()
    if is_weekend(date) and not args.force:
        logger.info(f"{date} is a weekend: Housing at Noon is Monday to Friday; not ingesting")
        return 0
    row = ingest.ingest(date, replace=args.replace)
    if row is None:
        logger.info(f"{date}: nothing to ingest yet")
        return 0
    if row.get("notified_at") is None and not args.no_notify:
        shown, total = render.free_count(row["json"])
        url = f"{paths.BASE_URL}/magic?d={date}&k={auth.magic_token(date)}"
        if sender.send_notification(date, url, shown, total):
            drafts.mark_notified(date)
    return 0


def cmd_send(args) -> int:
    date = args.date or drafts.today_et()
    if is_weekend(date) and not args.force:
        logger.info(f"{date} is a weekend: Housing at Noon is Monday to Friday; not sending")
        return 0
    # Late runs (12:01-12:10 ET, 16 Nov 2026) only catch an edition released or ingested after the 11:59 run;
    # they stay silent when there is nothing to do and never retry a send that already failed.
    late = (date == drafts.today_et() and sendflow.now_et().time() >= sendflow.time(12, 0)) or args.late
    row = drafts.get(date) or ingest.ingest(date)
    if row is None:
        if late:
            return 0
        logger.error(f"{date}: no draft and no stored brief — nothing sent")
        sender.send_alert(f"Nothing sent for {date}",
                          "No draft existed and no v4b brief for today had synced to the droplet "
                          "by 11:59 ET. Check the pulse-synth workflow and the Dropbox sync.")
        return 1
    if row["status"] == "sent":
        logger.info(f"{date}: already sent at {row['sent_at']}")
        return 0
    if row["status"] == "held" and not args.force:
        logger.info(f"{date}: held by the owner — not sending")
        if not late:
            sendflow.notify_hold_skipped(date)
        return 0
    if late and (row.get("send_log") or "").startswith("send failed"):
        logger.info(f"{date}: the earlier send failed; late runs do not retry it")
        return 0
    if not drafts.claim_send(date, "timer"):     # the owner's Send now may be mid-flight (22 Oct 2026)
        logger.info(f"{date}: already sent or a manual send is in progress — not sending")
        return 0
    try:
        ok, line = sender.send_final(row["json"])
    except Exception as e:  # noqa: BLE001
        drafts.release_send(date, repr(e))
        raise
    if ok:
        drafts.set_status(date, "sent", send_log=f"timer: {line}")
        _pdf_after_send(row["json"])
        return 0
    drafts.release_send(date, line)
    logger.error(f"{date}: send failed — {line}")
    sender.send_alert(f"Send FAILED for {date}", line)
    return 1


def _pdf_after_send(draft: dict) -> None:
    try:
        import pdf
        pdf.publish_pdf(draft)
    except Exception as e:  # noqa: BLE001
        logger.error(f"pdf generation failed: {e}")
        sender.send_alert("PDF generation failed", str(e))


def cmd_resend_missed(args) -> int:
    """Manual only: send the edition to the addresses recorded after a failed batch (failed_<date>.json)."""
    row = drafts.get(args.date)
    if row is None:
        logger.error(f"{args.date}: no draft")
        return 1
    print(sender.resend_missed(args.date, row["json"], dry_run=args.dry_run, skip_delivered=not args.include_delivered))
    return 0


def cmd_pdf(args) -> int:
    import pdf
    date = args.date or drafts.today_et()
    row = drafts.get(date)
    if row is None:
        logger.error(f"{date}: no draft")
        return 1
    out = pdf.publish_pdf(row["json"], args.tier)
    print(out)
    return 0


def cmd_render(args) -> int:
    date = args.date or drafts.today_et()
    row = drafts.get(date)
    if row is None:
        logger.error(f"{date}: no draft")
        return 1
    html = render.preview(row["json"], args.tier)
    Path(args.out).write_text(html)
    print(f"wrote {args.out} ({len(html)} bytes)")
    return 0


def cmd_test(args) -> int:
    date = args.date or drafts.today_et()
    row = drafts.get(date)
    if row is None:
        logger.error(f"{date}: no draft")
        return 1
    return 0 if sender.send_test(row["json"], args.tier, args.to) else 1


def main() -> int:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("ingest"); a.add_argument("--date"); a.add_argument("--replace", action="store_true")
    a.add_argument("--no-notify", action="store_true"); a.add_argument("--force", action="store_true")
    a.set_defaults(fn=cmd_ingest)
    a = sub.add_parser("send"); a.add_argument("--date"); a.add_argument("--force", action="store_true")
    a.add_argument("--late", action="store_true", help="act as a 12:01-12:10 re-check run (silent when idle)")
    a.set_defaults(fn=cmd_send)
    a = sub.add_parser("resend_missed"); a.add_argument("date"); a.add_argument("--dry-run", action="store_true")
    a.add_argument("--include-delivered", action="store_true"); a.set_defaults(fn=cmd_resend_missed)
    a = sub.add_parser("render"); a.add_argument("--date"); a.add_argument("--tier", default="free")
    a.add_argument("--out", default="/tmp/noon_preview.html"); a.set_defaults(fn=cmd_render)
    a = sub.add_parser("pdf"); a.add_argument("--date"); a.add_argument("--tier", default="premium")
    a.set_defaults(fn=cmd_pdf)
    a = sub.add_parser("test"); a.add_argument("--date"); a.add_argument("--tier", default="free")
    a.add_argument("--to"); a.set_defaults(fn=cmd_test)
    args = p.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
