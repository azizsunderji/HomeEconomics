"""Bounce suppression (owner request, 6 Dec 2026): an address with 3 or more email.bounced events in 30 days is not
mailed again (mostly full mailboxes). Repeated sends to dead mailboxes lower the sender reputation that every other
reader's delivery depends on.

The decision is stored in clicks.db table `suppressed` so it persists (a rolling window alone would let the address
back in 30 days later and it would bounce three more times). Restore with
    python suppress.py --restore someone@example.com      (it is mailed again; it is suppressed again only after
                                                           3 NEW bounces following the restore)
    python suppress.py --list | --sync | --dry-run
Called from sender._build_messages on every subscriber send; never raises (on error nobody is suppressed)."""
from __future__ import annotations

import logging
import sys
from datetime import datetime, timedelta, timezone

import clicks

logger = logging.getLogger("noon.suppress")
THRESHOLD = 3
WINDOW_DAYS = 30


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sync(dry_run: bool = False) -> list[dict]:
    """Add every address with THRESHOLD+ bounces in the last WINDOW_DAYS (counting only bounces after its last
    restore) to `suppressed`. Returns the newly added rows."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=WINDOW_DAYS)).isoformat(timespec="seconds")
    new: list[dict] = []
    with clicks.connect() as c:
        rows = c.execute(
            "SELECT e.email, COUNT(*) n, MIN(e.created_at) first_at, MAX(e.created_at) last_at FROM events e "
            "LEFT JOIN suppressed s ON s.email = e.email "
            "WHERE e.type='email.bounced' AND e.email IS NOT NULL AND e.created_at >= ? "
            "AND (s.restored_at IS NULL OR e.created_at > s.restored_at) AND (s.email IS NULL OR s.restored_at IS NOT NULL) "
            "GROUP BY e.email HAVING COUNT(*) >= ?", (cutoff, THRESHOLD)).fetchall()
        for r in rows:
            row = {"email": r["email"], "bounces": r["n"], "first_bounce": r["first_at"], "last_bounce": r["last_at"]}
            new.append(row)
            if not dry_run:
                c.execute("INSERT INTO suppressed(email, suppressed_at, bounce_count, first_bounce, last_bounce, reason, restored_at) "
                          "VALUES (?,?,?,?,?,?,NULL) ON CONFLICT(email) DO UPDATE SET suppressed_at=excluded.suppressed_at, "
                          "bounce_count=excluded.bounce_count, first_bounce=excluded.first_bounce, "
                          "last_bounce=excluded.last_bounce, restored_at=NULL",
                          (r["email"], _now(), r["n"], r["first_at"], r["last_at"], f"{THRESHOLD}+ bounces in {WINDOW_DAYS} days"))
    return new


def suppressed_emails() -> set[str]:
    with clicks.connect() as c:
        return {r["email"] for r in c.execute("SELECT email FROM suppressed WHERE restored_at IS NULL")}


def filter_subscribers(subs: list[dict]) -> tuple[list[dict], list[str]]:
    """(subscribers to mail, suppressed addresses dropped). Never raises."""
    try:
        added = sync()
        if added:
            logger.warning(f"suppressing {len(added)} newly repeat-bouncing addresses")
        bad = suppressed_emails()
    except Exception as e:  # noqa: BLE001
        logger.error(f"bounce suppression unavailable, nobody suppressed: {e}")
        return subs, []
    kept = [s for s in subs if (s.get("email") or "").strip().lower() not in bad]
    dropped = sorted({(s.get("email") or "").strip().lower() for s in subs} & bad)
    return kept, dropped


def restore(email: str) -> bool:
    with clicks.connect() as c:
        return c.execute("UPDATE suppressed SET restored_at=? WHERE email=? AND restored_at IS NULL",
                         (_now(), email.strip().lower())).rowcount == 1


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["--restore"] and len(a) > 1:
        print("restored" if restore(a[1]) else "not found or already restored")
    elif a[:1] == ["--list"]:
        with clicks.connect() as c:
            for r in c.execute("SELECT * FROM suppressed ORDER BY suppressed_at"):
                print(dict(r))
    else:
        rows = sync(dry_run="--dry-run" in a)
        print(f"{'would add' if '--dry-run' in a else 'added'} {len(rows)}; active suppressed: {len(suppressed_emails())}")
