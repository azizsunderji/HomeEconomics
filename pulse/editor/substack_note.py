"""Housing at Noon -> one Substack Note per sent edition (owner, 4 Dec 2026: Notes added to the daily automation after
LinkedIn and X; "You need to use the latest draft we published").

The note: "Today's Housing at Noon: <lead theme title>. <opening of the lead theme>" + the sign-up line, with the
edition's first chart attached. For a premium lead theme the opening ends where the free edition's teaser ends
(the entry's "teaser_end" when it is found, else the first sentence); for a free lead, its first sentence.
Posted through the AutoPost engine (logged-in server Chrome, CDP 9223), category 'marketing' so no plug reply is added.

Guards (--publish): only today's edition, only status 'sent', at most once per date (state file substack_notes.json).
Run by noon-linkedin.service between the LinkedIn and X steps; runs under the system python3 (the AutoPost engine's
dependencies are installed there, not in pulse-venv).

    python3 substack_note.py --date 2026-12-04 --print      # build only
    python3 substack_note.py --publish [--force]            # today's sent edition, once
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import drafts  # noqa: E402

AUTOPOST = Path("/home/aziz/OVH/2026_10_23_AutoPost/scripts")
NOON = Path.home() / "work" / "noon"
STATE = NOON / "substack_notes.json"
IMG_DIR = NOON / "substack_note_images"
SIGNUP = "Get the free weekday housing-news email: https://homeeconomics.us/noon"
IMG_RE = re.compile(r"!\[([^\]]*)\]\((https?://[^\s)]+)\)")
LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def _plain(md: str) -> str:
    t = IMG_RE.sub("", md)
    t = re.sub(r"^:::.*$", "", t, flags=re.M)
    t = LINK_RE.sub(r"\1", t)
    t = re.sub(r"[*_`]+", "", t)
    return " ".join(t.split())


def _opening(entry: dict) -> str:
    first = _plain((entry.get("summary") or "").split("\n\n")[0])
    end = " ".join(str(entry.get("teaser_end") or "").split())
    if entry.get("tier") == "premium" and end and end in first:
        return first[: first.index(end) + len(end)]
    m = re.match(r"(.+?[.!?])(\s|$)", first)
    return m.group(1) if m else first


def build(briefing: dict) -> dict:
    entries = sorted([e for e in briefing.get("entries") or [] if isinstance(e, dict)],
                     key=lambda e: (e.get("rank") is None, e.get("rank", 10**6)))
    lead = entries[0]
    title = (lead.get("title") or "").strip().rstrip(".")
    text = f"Today's Housing at Noon: {title}. {_opening(lead)}\n\n{SIGNUP}"
    img = alt = ""
    for e in entries:
        m = IMG_RE.search(e.get("summary") or "")
        if m:
            alt, img = _plain(m.group(1))[:900], m.group(2)
            break
    return {"text": text, "image_url": img, "alt": alt}


def _local_image(url: str, date: str) -> str:
    if not url:
        return ""
    m = re.match(r"https://noon\.homeeconomics\.us/(images/.+)$", url)
    if m and (NOON / m.group(1)).exists():
        return str(NOON / m.group(1))
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    p = IMG_DIR / f"{date}{Path(url).suffix or '.png'}"
    p.write_bytes(urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=60).read())
    return str(p)


def _load(date: str) -> tuple[dict, dict]:
    row = drafts.get(date)
    if not row:
        return {}, {}
    j = row["json"]
    return row, (json.loads(j) if isinstance(j, str) else j)


def publish(date: str, force: bool = False) -> int:
    row, briefing = _load(date)
    if not row:
        print(f"{date}: no Noon draft; nothing to post")
        return 0
    if row["status"] != "sent" and not force:
        print(f"{date}: Noon edition status is {row['status']!r}, not sent; not posting a Substack Note")
        return 0
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    if state.get(date, {}).get("posted_at"):
        print(f"{date}: Substack Note already posted at {state[date]['posted_at']}")
        return 0
    note = build(briefing)
    sys.path.insert(0, str(AUTOPOST))
    import autopost_engine as E
    r = E.post_all(_local_image(note["image_url"], date), note["text"], "marketing", ["substack"], alt=note["alt"])["substack"]
    if not r.get("ok"):
        try:
            import sender
            sender.send_alert(f"Substack Note FAILED for {date}", json.dumps(r)[:1500])
        except Exception:  # noqa: BLE001
            pass
        print(f"{date}: Substack Note failed: {r}")
        return 1
    state[date] = {"posted_at": datetime.now(timezone.utc).isoformat(), "url": r.get("url"), "text": note["text"]}
    STATE.write_text(json.dumps(state, indent=1))
    print(json.dumps(state[date], indent=1))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--print", action="store_true")
    ap.add_argument("--publish", action="store_true")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    date = a.date or drafts.today_et()
    if a.publish:
        return publish(date, a.force)
    _, b = _load(date)
    print(json.dumps(build(b), indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
