"""Housing at Noon -> one chart post on every AutoPost platform except Reddit per sent edition, for the theme the owner picked in the editor.

Owner, 28 Dec 2026: "I want to be able to select one theme to be posted on X and LinkedIn. Once I select it for that, it
should allow me to edit the text that gets posted. When HousingAtNoon goes out, it should take that and post it using
whatever auto poster logic it needs ... You should automatically insert a link to the HousingAtNoon signup page."

Why a chart post with the link in it: X's published ranking code reads a post's own text and image (links are stripped
from the text before the model sees it), has no penalty for links, and does not show an author's replies to people who
do not follow them. So the finding, the chart and the sign-up link all go in the one post.

The editor stores the choice on the theme itself: entry["social_post"] = {"text": ..., "signup": ...}. At most one theme
carries it. The post is: the owner's text, a blank line, the sign-up line and the sign-up link (tagged per platform so
sign-ups are attributed), with the theme's first chart attached. Posted through the AutoPost engine (X API, LinkedIn
API), category 'marketing' so the engine adds no plug reply.

Guards (--publish): only today's edition, only status 'sent', each platform at most once per date (state file
social_posts.json; a platform that succeeded is never posted again when the other one is retried), at most MAX_ATTEMPTS
tries per platform and one alert email when it gives up. No theme picked: nothing is posted.
Run by noon-linkedin.service as its first step; system python3 (the AutoPost engine's packages live there).

    python3 social_post.py --date 2026-12-23 --print        # what would be posted
    python3 social_post.py --date 2026-12-23 --dry          # run the engine in dry-run mode (nothing is posted)
    python3 social_post.py --publish [--force]              # today's sent edition, once per platform
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import drafts  # noqa: E402
import substack_note as sn  # noqa: E402  (_plain, _local_image, IMG_RE, AUTOPOST)

NOON = Path.home() / "work" / "noon"
STATE = NOON / "social_posts.json"
# Owner, 28 Dec 2026: "this should post to all the platforms that the auto poster posts to, except for Reddit."
# The platforms are read from the AutoPost engine at posting time (every connected one, minus EXCLUDE), so a platform
# switched on or off there is picked up here without a change. SRC = the ?src= tag read by the sign-up page.
EXCLUDE = {"reddit"}
SRC = {"x": "x-chart", "linkedin": "li-chart", "bluesky": "bsky-chart", "substack": "ss-chart", "threads": "th-chart",
       "instagram": "ig-chart", "facebook": "fb-chart"}
EDITOR_PLATFORMS = ["x", "linkedin", "bluesky", "substack"]     # what --print shows when the engine is not loaded
SHORT_LIMIT = 300                                                # Bluesky
SHORT_SIGNUP = "From Housing at Noon, my free weekday housing email:"
SIGNUP_URL = "https://homeeconomics.us/noon"
# Keep in step with DEFAULT_SIGNUP in static/app.js (the editor shows this line and lets the owner change it per post).
DEFAULT_SIGNUP = "This is from today's Housing at Noon, my free weekday email on the housing market. Get it here:"
MAX_ATTEMPTS = 3


def picked(briefing: dict) -> dict | None:
    """The theme chosen for the social post: the first entry with social_post text."""
    for e in briefing.get("entries") or []:
        sp = e.get("social_post") if isinstance(e, dict) else None
        if isinstance(sp, dict) and (sp.get("text") or "").strip():
            return e
    return None


def build(briefing: dict) -> dict:
    """{} when no theme is picked; else the post text per platform, the chart and its alt text."""
    e = picked(briefing)
    if e is None:
        return {}
    sp = e["social_post"]
    body = re.sub(r"\n{3,}", "\n\n", sp["text"].replace("\r", "")).strip()
    line = " ".join((sp.get("signup") or DEFAULT_SIGNUP).split())
    m = sn.IMG_RE.search(e.get("summary") or "")
    return {"title": e.get("title") or "", "image_url": m.group(2) if m else "", "alt": sn._plain(m.group(1))[:900] if m else "",
            "body": body, "signup": line}


def text_for(post: dict, platform: str, limit: int = 10**6) -> str:
    """The post for one platform. Where the full post does not fit (Bluesky, 300 characters) the sign-up line is the
    short one and the owner's text is cut to the whole sentences that fit; '' when not even the first sentence fits."""
    url = f"{SIGNUP_URL}?src={SRC.get(platform, platform + '-chart')}"
    full = f"{post['body']}\n\n{post['signup']} {url}"
    if len(full) <= limit:
        return full
    tail = f"\n\n{SHORT_SIGNUP} {url}"
    if len(post["body"]) + len(tail) <= limit:
        return post["body"] + tail
    parts = re.findall(r"\s*\S.*?(?:[.!?](?=\s|$)|$)", post["body"], flags=re.S)
    kept = ""
    for part in parts:
        if len((kept + part).strip()) + len(tail) > limit:
            break
        kept += part
    return kept.strip() + tail if kept.strip() else ""


def platforms(E) -> list[str]:
    out = []
    for pid, a in E.ADAPTERS.items():
        if pid in EXCLUDE:
            continue
        try:
            if a.status().get("connected"):
                out.append(pid)
        except Exception:  # noqa: BLE001
            pass
    return out


def _load(date: str) -> tuple[dict, dict]:
    row = drafts.get(date)
    if not row:
        return {}, {}
    j = row["json"]
    return row, (json.loads(j) if isinstance(j, str) else j)


def _engine():
    sys.path.insert(0, str(sn.AUTOPOST))
    import autopost_engine as E
    return E


def publish(date: str, force: bool = False, dry: bool = False) -> int:
    row, briefing = _load(date)
    if not row:
        print(f"{date}: no Noon draft; nothing to post")
        return 0
    if row["status"] != "sent" and not (force or dry):
        print(f"{date}: Noon edition status is {row['status']!r}, not sent; not posting")
        return 0
    post = build(briefing)
    if not post:
        print(f"{date}: no theme picked for X and LinkedIn; nothing to post")
        return 0
    if not post["image_url"]:
        print(f"{date}: the picked theme ({post['title']!r}) has no chart; nothing posted")
        return 0
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    day = state.setdefault(date, {})
    image = sn._local_image(post["image_url"], f"{date}_social")
    E = _engine()
    rc = 0
    for p in platforms(E):
        st = day.setdefault(p, {})
        text = text_for(post, p, E.ADAPTERS[p].limit)
        if not text:
            print(f"{date}: {p} skipped: the first sentence does not fit in {E.ADAPTERS[p].limit} characters")
            continue
        if st.get("posted_at") and not dry:
            print(f"{date}: {p} already posted at {st['posted_at']}")
            continue
        tries = int(st.get("attempts", 0))
        if tries >= MAX_ATTEMPTS and not (force or dry):
            print(f"{date}: {p} failed {tries} times today; not retrying without --force")
            continue
        try:
            r = E.post_all(image, text, "marketing", [p], alt=post["alt"], dry_run=dry)[p]
        except Exception as ex:  # noqa: BLE001
            r = {"ok": False, "error": f"{type(ex).__name__}: {ex}"}
        if dry:
            print(f"{date}: {p} dry run: {json.dumps(r)[:400]}")
            continue
        if r.get("ok"):
            day[p] = {"posted_at": datetime.now(timezone.utc).isoformat(), "url": r.get("url"), "text": text}
            print(f"{date}: {p} posted {r.get('url')}")
        else:
            tries += 1
            rc = 1
            day[p] = {"attempts": tries, "failed_at": datetime.now(timezone.utc).isoformat(), "error": str(r.get("error"))[:300]}
            print(f"{date}: {p} failed (attempt {tries} of {MAX_ATTEMPTS}): {r}")
            if tries >= MAX_ATTEMPTS:
                try:
                    import sender
                    sender.send_alert(f"Chart post not published on {p} for {date}",
                                      f"The chart post for the theme {post['title']!r} failed {tries} times on {p} and has "
                                      f"stopped trying for today. Last error: {str(r.get('error'))[:900]}\n"
                                      f"Log: ~/work/noon/logs/social_post.log")
                except Exception:  # noqa: BLE001
                    pass
        STATE.write_text(json.dumps(state, indent=1))
    return rc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date")
    ap.add_argument("--print", action="store_true")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--publish", action="store_true")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    date = a.date or drafts.today_et()
    if a.publish or a.dry:
        if a.publish and a.date and a.date != drafts.today_et() and not a.force:
            print(f"{a.date}: not today's edition; use --force to post an older one")
            return 0
        return publish(date, a.force, a.dry)
    _, b = _load(date)
    post = build(b)
    if post:
        post["texts"] = {p: text_for(post, p, SHORT_LIMIT if p == "bluesky" else 10**6) for p in EDITOR_PLATFORMS}
    print(json.dumps(post, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
