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


MAX_ATTEMPTS = 3
CDP = "http://127.0.0.1:9223"


def _close_hung_automation_tabs() -> list[str]:
    """Playwright (the AutoPost engine) attaches to every tab of the server Chrome and waits for each one, so a single
    tab with a hung renderer makes the connect time out (21 Dec 2026: a LinkedIn page left by a research script).
    Close the tabs that do not answer AND were opened by automation (their history starts at about:blank). A tab the
    owner opened by hand is never closed."""
    import websocket
    closed = []

    def call(ws, i, method, params=None):
        ws.send(json.dumps({"id": i, "method": method, "params": params or {}}))
        while True:
            m = json.loads(ws.recv())
            if m.get("id") == i:
                return m

    for t in json.loads(urllib.request.urlopen(f"{CDP}/json", timeout=10).read()):
        if t.get("type") != "page" or not t.get("webSocketDebuggerUrl"):
            continue
        ws = None
        try:
            ws = websocket.create_connection(t["webSocketDebuggerUrl"], timeout=8, suppress_origin=True)
            try:
                call(ws, 1, "Runtime.evaluate", {"expression": "1", "returnByValue": True})
                continue                                        # the tab answers
            except Exception:  # noqa: BLE001
                pass
            hist = call(ws, 2, "Page.getNavigationHistory").get("result", {}).get("entries") or []
            if hist and hist[0].get("url") == "about:blank":
                urllib.request.urlopen(f"{CDP}/json/close/{t['id']}", timeout=10).read()
                closed.append(t.get("url", "")[:120])
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                ws and ws.close()
            except Exception:  # noqa: BLE001
                pass
    return closed


def publish(date: str, force: bool = False) -> int:
    row, briefing = _load(date)
    if not row:
        print(f"{date}: no Noon draft; nothing to post")
        return 0
    if row["status"] != "sent" and not force:
        print(f"{date}: Noon edition status is {row['status']!r}, not sent; not posting a Substack Note")
        return 0
    import social_post
    if social_post.picked(briefing) is not None and not force:
        print(f"{date}: a theme is picked for the chart post, which also goes to Substack Notes; no separate note")
        return 0
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    if state.get(date, {}).get("posted_at"):
        print(f"{date}: Substack Note already posted at {state[date]['posted_at']}")
        return 0
    # at most MAX_ATTEMPTS a day and one alert email, sent only when the step gives up (21 Dec 2026: a failure used to
    # repeat every 3 minutes all afternoon, each with an email)
    tries = int(state.get(date, {}).get("attempts", 0))
    if tries >= MAX_ATTEMPTS and not force:
        print(f"{date}: Substack Note failed {tries} times today; not retrying without --force")
        return 0
    note = build(briefing)
    try:
        closed = _close_hung_automation_tabs()
        if closed:
            print(f"{date}: closed hung automation tabs before posting: {closed}")
    except Exception as e:  # noqa: BLE001
        print(f"{date}: tab check skipped: {e}")
    sys.path.insert(0, str(AUTOPOST))
    import autopost_engine as E
    try:
        r = E.post_all(_local_image(note["image_url"], date), note["text"], "marketing", ["substack"], alt=note["alt"])["substack"]
    except Exception as e:  # noqa: BLE001
        r = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    if not r.get("ok"):
        tries += 1
        state[date] = {"attempts": tries, "failed_at": datetime.now(timezone.utc).isoformat(), "error": str(r.get("error"))[:300]}
        STATE.write_text(json.dumps(state, indent=1))
        if tries >= MAX_ATTEMPTS:
            try:
                import sender
                sender.send_alert(f"Substack Note not posted for {date}",
                                  f"The Substack Note step failed {tries} times and has stopped trying for today. "
                                  f"Last error: {str(r.get('error'))[:900]}\nLog: ~/work/noon/logs/substack_note.log")
            except Exception:  # noqa: BLE001
                pass
        print(f"{date}: Substack Note failed (attempt {tries} of {MAX_ATTEMPTS}): {r}")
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
