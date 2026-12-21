"""OLD X ARTICLE EDITOR (Draft.js). X serves this editor on some days and the new Lexical editor on others
(seen 16-21 Dec 2026). x_article.py drives the new one and hands over to this module when the page shows the old
one. This file is the version of x_article.py that worked on the old editor until 15 Dec 2026; do not run it
directly.

Housing at Noon -> X Article (long-form post on the owner's X account, @AzizSunderji).

Mirror of linkedin_article.py: the CONTENT is exactly `linkedin_article.build_article(briefing)` (same title,
opener, summary, themes, premium teasers, context quotes, Paper of the Day, closing line); only the browser step
differs, because X's article editor is a Draft.js editor, not LinkedIn's ProseMirror one.

  --print-html     build the article and print it; no browser
  --draft-only     drive the always-on Chrome (CDP 127.0.0.1:9223, X logged in) to create/update a SAVED,
                   UNPUBLISHED X Article draft. It never clicks Publish/Preview/Post.

  --publish        (owner, 30 Nov 2026: "do the same thing for Twitter", as soon as the email goes out)
                   Only when today's Noon edition has status 'sent' and the date has no "published_at" in the
                   state file: rebuild the draft from the finished edition, refuse if the check finds problems,
                   press Publish (and the confirm button if X asks), then confirm the article shows as published.
                   Run by noon-linkedin.service after the LinkedIn step. @handles in the text are live mentions
                   (owner's choice). Any failure sends an alert email.

What the X editor does (probed 30 Nov 2026):
  * HTML paste keeps links, headings (h2 -> "Subheading"), bold, italic, block quotes, lists.
  * Images: Insert > Media opens a dialog whose file input takes the file; the image becomes an atomic block.
    Each image has a plain-text caption (the draft's alt text, exactly). There is NO hyperlink on an image
    (the only edit is a crop dialog), so link_target from the LinkedIn mirror is not used; see ImageLinks below.
  * The cover slot ("5:2 aspect ratio") takes the edition's first chart; the crop dialog is confirmed with Apply.
  * Pasting after an inserted image lands in the empty block that follows it, so the body is built in
    segments (text, image, text, image ...) with no placeholder paragraphs and therefore no blank gaps.

State: ~/work/noon/x_drafts.json  {date: {"edit_url": ..., "title": ...}}

Usage:
    set -a; . ~/.noon_env; set +a
    /home/aziz/work/pulse-venv/bin/python x_article.py --date 2026-11-30 --print-html
    /home/aziz/work/pulse-venv/bin/python x_article.py --date 2026-11-30 --draft-only [--shots PREFIX] [--new]
    /home/aziz/work/pulse-venv/bin/python x_article.py --date 2026-11-30 --verify-only [--shots PREFIX]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path

import paths  # noqa: F401  (puts pulse/scripts on sys.path)
import linkedin_article as la
from linkedin_article import (  # noqa: E402
    Article, build_article, load_briefing, download_images, PASTE_JS, _mouse_click, _key, _shot,
)

STATE_PATH = Path(os.environ.get("NOON_LOG_DIR", str(Path.home() / "work" / "noon" / "logs"))).parent / "x_drafts.json"
ARTICLES_URL = "https://x.com/compose/articles"
ED = "document.querySelector('[data-testid=composer]')"
PASTE = PASTE_JS.replace(".ProseMirror", "[data-testid=composer]")

# Buttons this tool may press. Anything else is refused; Publish/Preview/Post are never in the list.
_ALLOWED_BUTTONS = {"Add Media", "Save", "Apply"}
_BLOCKED = re.compile(r"\b(publish|post|schedule|share|send|preview)\b", re.I)


def _guard(label: str) -> None:
    if _BLOCKED.search(label or "") or label not in _ALLOWED_BUTTONS:
        raise RuntimeError(f"refusing to click '{label}': this tool only saves drafts")


def segments(art: Article) -> list[str]:
    """The article HTML split at the image placeholders: len(images) + 1 text segments."""
    parts = re.split(r"<p>\[\[IMG:\d+\]\]</p>", art.html)
    if len(parts) != len(art.images) + 1:
        raise RuntimeError(f"{len(parts) - 1} placeholders for {len(art.images)} images")
    return parts


async def _ctrl(t, key: str, code: str, vk: int, command: str) -> None:
    for typ in ("rawKeyDown", "keyUp"):
        await t.send("Input.dispatchKeyEvent", {"type": typ, "key": key, "code": code, "windowsVirtualKeyCode": vk,
                                                "modifiers": 2, "commands": [command]})


async def _point(t, js: str, timeout: float = 15):
    end = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < end:
        pt = await t.eval(js)
        if pt:
            return pt
        await asyncio.sleep(0.7)
    return None


async def _click_button(t, label: str) -> None:
    _guard(label)
    pt = await _point(t, """(()=>{const ds=[...document.querySelectorAll('[role=dialog]')];
        const scope=ds.length?ds[ds.length-1]:document;
        const b=[...scope.querySelectorAll('button')].find(b=>(b.getAttribute('aria-label')||b.innerText.trim())===%s && !b.disabled);
        if(!b) return null; const r=b.getBoundingClientRect(); return [r.x+r.width/2,r.y+r.height/2]})()""" % json.dumps(label))
    if not pt:
        raise RuntimeError(f"button '{label}' not found")
    await _mouse_click(t, pt[0], pt[1])


async def _body_count(t) -> int:
    return int(await t.eval(f"{ED}.querySelectorAll('section').length") or 0)


async def _insert_image(t, path: Path, expect_sections: int) -> None:
    """Caret is at the end of the body. Insert > Media, hand the file to the dialog's input, wait for the block."""
    mi = None
    for _try in range(3):
        await _click_button(t, "Add Media")
        await asyncio.sleep(1.5)
        mi = await _point(t, """(()=>{const m=[...document.querySelectorAll('[role=menuitem]')].find(x=>x.innerText.trim()==='Media');
        if(!m) return null; const r=m.getBoundingClientRect(); return [r.x+r.width/2,r.y+r.height/2]})()""", timeout=4)
        if mi:
            break
    if not mi:
        await _shot(t, "/tmp/x_menufail.png")
        raise RuntimeError("Insert menu has no Media item")
    await _mouse_click(t, mi[0], mi[1])
    await asyncio.sleep(2)
    r = await t.send("Runtime.evaluate", {"expression": "document.querySelector('input[type=file][multiple]')"})
    oid = r.get("result", {}).get("result", {}).get("objectId")
    if not oid:
        raise RuntimeError("media dialog file input not found")
    await t.send("DOM.setFileInputFiles", {"files": [str(path)], "objectId": oid})
    end = asyncio.get_event_loop().time() + 60
    while asyncio.get_event_loop().time() < end:
        if await _body_count(t) >= expect_sections and not await t.eval("!!document.querySelector('[role=dialog]')"):
            await asyncio.sleep(2)
            return
        await asyncio.sleep(1)
    raise RuntimeError("image did not appear in the body")


async def _set_caption(t, idx: int, text: str) -> None:
    """Click the idx-th image's 'Provide a caption' line, type into the Edit Caption dialog, press its Save."""
    js = """(()=>{const s=[...%s.querySelectorAll('section')][%d]; if(!s) return null; s.scrollIntoView({block:'center'});
        const sp=[...s.parentElement.querySelectorAll('span')].filter(x=>x.children.length==0 && /caption/i.test(x.textContent));
        const e=sp[sp.length-1]; if(!e) return null;
        // the caption line itself, not the image, goes to mid-screen: a chart taller than the window (4 Dec 2026, the
        // 1920x2360 transaction-volume chart) left the caption below the fold and the click missed
        e.scrollIntoView({block:'center'}); const r=e.getBoundingClientRect(); return [r.x+24,r.y+r.height/2]})()""" % (ED, idx)
    ok = False
    for attempt in range(3):
        await t.eval(js)
        await asyncio.sleep(1.5)
        pt = await _point(t, js)
        if not pt:
            raise RuntimeError(f"caption line of image {idx + 1} not found")
        await _mouse_click(t, pt[0], pt[1])
        for _ in range(6):
            await asyncio.sleep(0.8)
            ok = await t.eval("""(()=>{const d=document;
                const x=[...d.querySelectorAll('[contenteditable=true]')].find(x=>!x.closest('[data-testid=composer]')); if(!x) return false; x.focus(); return true})()""")
            if ok:
                break
        if ok:
            break
    if not ok:
        await _shot(t, "/tmp/x_capfail.png")
        raise RuntimeError(f"Edit Caption dialog did not open for image {idx + 1}")
    await t.send("Input.insertText", {"text": text})
    await asyncio.sleep(0.8)
    await _click_button(t, "Save")
    await asyncio.sleep(2)


async def _clear_body(t) -> None:
    await t.eval(f"{ED}.focus()")
    await _ctrl(t, "a", "KeyA", 65, "selectAll")
    await _key(t, "Delete", "Delete", 46)
    await asyncio.sleep(1.5)
    if await _body_count(t):
        # atomic blocks can survive one pass
        await _ctrl(t, "a", "KeyA", 65, "selectAll")
        await _key(t, "Backspace", "Backspace", 8)
        await asyncio.sleep(1.5)
    if await _body_count(t):
        raise RuntimeError("could not clear the existing body")


async def _set_cover(t, path: Path) -> str:
    """Single-file input = the cover slot. Replace an existing cover first, then confirm the crop with Apply."""
    if await t.eval("[...document.querySelectorAll('button')].some(b=>b.getAttribute('aria-label')==='Remove photo')"):
        pt = await t.eval("""(()=>{const b=[...document.querySelectorAll('button')].find(b=>b.getAttribute('aria-label')==='Remove photo');
            const r=b.getBoundingClientRect(); return [r.x+r.width/2,r.y+r.height/2]})()""")
        await _mouse_click(t, pt[0], pt[1])   # removes the cover photo only; confirmed by the check below
        await asyncio.sleep(2)
    r = await t.send("Runtime.evaluate", {"expression": "document.querySelector('input[type=file]:not([multiple])')"})
    oid = r.get("result", {}).get("result", {}).get("objectId")
    if not oid:
        raise RuntimeError("cover file input not found")
    await t.send("DOM.setFileInputFiles", {"files": [str(path)], "objectId": oid})
    await asyncio.sleep(4)
    await _click_button(t, "Apply")
    await asyncio.sleep(4)
    return "uploaded"


VERIFY_JS = r"""JSON.stringify((()=>{const ed=%s; const blocks=[...ed.querySelectorAll('[data-block]')];
  const kind=b=>b.tagName==='SECTION'?'img':(b.className.toString().match(/longform-[\w-]+/)||['?'])[0];
  const empty=blocks.filter(b=>b.tagName!=='SECTION' && !b.textContent.trim()).length;
  return {url:location.href,
    title:(document.querySelector('textarea[placeholder="Add a title"]')||{}).value,
    kinds:blocks.reduce((a,b)=>(a[kind(b)]=(a[kind(b)]||0)+1,a),{}),
    empty_blocks:empty,
    links:[...ed.querySelectorAll('a[href]')].length,
    hrefs:[...ed.querySelectorAll('a[href]')].filter(a=>!a.closest('section[data-block]')).map(a=>a.href),
    caption_links:[...ed.querySelectorAll('section[data-block] a[href]')].map(a=>a.href),
    autolinks:[...ed.querySelectorAll('a[href]')].filter(a=>!a.closest('section[data-block]') &&
        a.textContent.trim().toLowerCase().replace(/^https?:\/\//,'').replace(/^www\./,'').replace(/\/$/,'')===a.hostname.replace(/^www\./,'')).map(a=>a.href),
    images:ed.querySelectorAll('section img').length,
    captions:[...ed.querySelectorAll('section')].map(s=>{const sp=[...s.parentElement.querySelectorAll('span')].filter(x=>x.children.length==0);
        return sp.length?sp[sp.length-1].textContent:null}),
    italic:[...ed.querySelectorAll('span[style*=italic]')].length,
    bold:[...ed.querySelectorAll('span[style*=bold]')].length,
    cover:[...document.querySelectorAll('button')].some(b=>b.getAttribute('aria-label')==='Remove photo'),
    leftover_placeholders:(ed.innerText.match(/\[\[IMG:\d+\]\]/g)||[]).length,
    words:(document.body.innerText.match(/([\d,]+) words/)||[])[1]}})())""" % ED


def _expected(art: Article) -> dict:
    h = art.html
    return {"h2": len(re.findall(r"<h2>", h)), "blockquote": len(re.findall(r"<blockquote>", h)),
            "links": len(re.findall(r"<a href=", h)), "images": len(art.images),
            "hrefs": [re.sub(r"&amp;", "&", m) for m in re.findall(r'<a href="([^"]+)"', h)]}


def _norm(u: str) -> str:
    return u.rstrip("/")


async def _shot_checked(t, prefix: str, n: int) -> str:
    p = f"{prefix}_{n}.png"
    if Path(p).exists():
        raise RuntimeError(f"{p} exists; never overwriting a screenshot")
    await _shot(t, p)
    return p


async def _verify(t, edit: str, art: Article, shots: str | None, cover: str) -> dict:
    """Reload the saved draft, compare it with the built article, optionally take screenshots."""
    # reload the saved draft (autosave round trip), verify it against the built article, take screenshots
    await asyncio.sleep(5)
    raw = None
    for _load in range(3):      # 21 Dec 2026: one reload came up without the editor although the draft was saved
        await t.goto(edit, settle=10, ready=f"!!{ED}")
        for _ in range(4):
            raw = await t.eval(VERIFY_JS)
            if raw:
                break
            await asyncio.sleep(5)
        if raw:
            break
    if not raw:
        r = await t.send("Runtime.evaluate", {"expression": VERIFY_JS, "returnByValue": True})
        raise RuntimeError(f"verify script failed: {json.dumps(r.get('result', {}))[:600]}")
    check = json.loads(raw)
    exp = _expected(art)
    problems = []
    k = check["kinds"]
    if k.get("longform-header-two", 0) != exp["h2"]:
        problems.append(f"headings {k.get('longform-header-two', 0)} != {exp['h2']}")
    if k.get("longform-blockquote", 0) != exp["blockquote"]:
        problems.append(f"block quotes {k.get('longform-blockquote', 0)} != {exp['blockquote']}")
    if check["images"] != exp["images"]:
        problems.append(f"images {check['images']} != {exp['images']}")
    # X turns a typed "@handle" into a profile link on its own; those extra links are expected
    check["mention_links"] = [h for h in check["hrefs"] if re.fullmatch(r"https://x\.com/@\w+", h)]
    # ... and a bare domain typed in the text ("Realtor.com") becomes a link to that domain (7 Dec 2026)
    auto = {h for h in check.get("autolinks") or [] if _norm(h) not in {_norm(w) for w in exp["hrefs"]}}
    check["hrefs"] = [h for h in check["hrefs"] if h not in check["mention_links"] and h not in auto]
    if [_norm(h) for h in check["hrefs"]] != [_norm(h) for h in exp["hrefs"]]:
        got, want = [_norm(h) for h in check["hrefs"]], [_norm(h) for h in exp["hrefs"]]
        diff = [(i, g, w) for i, (g, w) in enumerate(zip(got, want)) if g != w][:5]
        problems.append(f"link hrefs differ from the built HTML ({len(got)} vs {len(want)}): {diff}")
    if check["empty_blocks"]:
        problems.append(f"{check['empty_blocks']} empty blocks")
    if check["leftover_placeholders"]:
        problems.append("placeholder text left in the body")
    want_caps = [im.get("caption_text") or None for im in art.images]
    if [c if c and "Provide a caption" not in c else None for c in check["captions"]] != want_caps:
        problems.append("captions differ from the Noon draft's")
    check.update({"edit_url": edit, "cover": cover if check["cover"] else "MISSING", "problems": problems})

    check["shots"] = []

    async def snap(n: int, find_js: str, offset: int = -110, top: bool = False) -> None:
        if not shots:
            return
        # instant scroll of the editor's own scroll container (window.scrollBy does nothing here)
        await t.eval("""(()=>{const e=%s; if(!e) return; e.scrollIntoView({block:'start',behavior:'instant'});
            let p=e.parentElement; while(p && !(p.scrollHeight>p.clientHeight+5 && /(auto|scroll)/.test(getComputedStyle(p).overflowY))) p=p.parentElement;
            if(p) { if(%s) p.scrollTop=0; else p.scrollTop+=%d; } })()""" % (find_js, "true" if top else "false", offset))
        await asyncio.sleep(2.5)
        check["shots"].append(await _shot_checked(t, shots, n))

    h2 = lambda rx: "[...%s.querySelectorAll('h2')].find(h=>/%s/.test(h.innerText))" % (ED, rx)
    teaser_js = ("[...%s.querySelectorAll('h2')].find(h=>{const w=h.closest('[data-rfd-draggable-id]');"
                 "const n=w&&w.nextElementSibling; return n&&/Upgrade to read/.test(n.innerText)})" % ED)
    await snap(1, "%s.querySelector('[data-block]')" % ED, top=True)      # cover and title
    await snap(2, "%s.querySelector('[data-block]')" % ED, -330)          # title, opener, summary
    await snap(3, "%s.querySelector('section')" % ED, -150)               # a chart and its caption
    await snap(4, teaser_js, -30)                                          # the first premium teaser
    await snap(5, "%s.querySelector('blockquote')" % ED, -150)            # a context quote
    await snap(6, h2("Paper of the Day"), -30)
    check["status"] = await t.eval(r"(document.body.innerText.match(/Last saved[^\n]*/)||[''])[0]")
    return check


async def _draft_only(date: str, art: Article, shots: str | None, reuse: bool = True) -> dict:
    """Create or update the SAVED, UNPUBLISHED X Article draft for `date`."""
    from cdp_tab import CdpTab
    files = download_images(art)
    state = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
    edit_url = state.get(date, {}).get("edit_url") if reuse else None
    segs = segments(art)
    async with CdpTab(max_loads=6) as t:
        await t.send("Page.enable")
        await t.send("DOM.enable")
        if edit_url:
            await t.goto(edit_url, settle=9, ready=f"!!{ED}")
        else:
            await t.goto(ARTICLES_URL, settle=8, ready="[...document.querySelectorAll('button')].some(b=>b.getAttribute('aria-label')==='create')")
            pt = await t.eval("""(()=>{const b=[...document.querySelectorAll('button')].find(b=>b.getAttribute('aria-label')==='create');
                if(!b) return null; const r=b.getBoundingClientRect(); return [r.x+r.width/2,r.y+r.height/2]})()""")
            if not pt:
                raise RuntimeError("new-article button not found")
            await _mouse_click(t, pt[0], pt[1])    # 'create' makes a new empty draft; it publishes nothing
            for _ in range(30):
                await asyncio.sleep(1)
                if "/compose/articles/edit/" in (await t.eval("location.href") or "") and await t.eval(f"!!{ED}"):
                    break
        await asyncio.sleep(2)
        m = re.search(r"/compose/articles/edit/(\d+)", await t.eval("location.href") or "")
        if not m:
            raise RuntimeError("editor never produced a draft id")
        edit = f"https://x.com/compose/articles/edit/{m.group(1)}"
        state.setdefault(date, {}).update({"edit_url": edit, "title": art.title})   # keeps failed_at / published_at
        STATE_PATH.write_text(json.dumps(state, indent=1))

        # title
        await t.eval("(()=>{const x=document.querySelector('textarea[placeholder=\"Add a title\"]');x.focus();x.select()})()")
        await t.send("Input.insertText", {"text": art.title})
        await asyncio.sleep(1)

        # body: clear, then text / image / text / image ... (caret always at the end of the body)
        await _clear_body(t)
        for i, seg in enumerate(segs):
            if seg.strip():
                await t.eval(f"{ED}.focus()")
                await t.eval(f"({PASTE})({json.dumps(seg)})")
                await asyncio.sleep(3)
            if i < len(art.images):
                await t.eval(f"{ED}.focus()")
                await _ctrl(t, "End", "End", 35, "moveToEndOfDocument")
                await asyncio.sleep(0.6)
                await _insert_image(t, files[art.images[i]["n"]], expect_sections=i + 1)
                if art.images[i].get("caption_text"):
                    await _set_caption(t, i, art.images[i]["caption_text"])
                await asyncio.sleep(1)

        cover = "none"
        if art.cover_url:
            cover = await _set_cover(t, files[0])

        return await _verify(t, edit, art, shots, cover)


async def _verify_only(date: str, art: Article, shots: str | None) -> dict:
    from cdp_tab import CdpTab
    state = json.loads(STATE_PATH.read_text())
    edit = state[date]["edit_url"]
    async with CdpTab(max_loads=3) as t:
        await t.send("Page.enable")
        return await _verify(t, edit, art, shots, "uploaded")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", default=None, help="edition date YYYY-MM-DD (default: today, US Eastern)")
    ap.add_argument("--print-html", action="store_true", help="build the article and print it; no browser")
    ap.add_argument("--draft-only", action="store_true", help="create/update the saved, unpublished X Article draft")
    ap.add_argument("--shots", default=None, help="screenshot path prefix for --draft-only (never overwrites)")
    ap.add_argument("--verify-only", action="store_true", help="reload the stored draft, verify it, take --shots; no rebuild")
    ap.add_argument("--new", action="store_true", help="ignore a stored draft URL and create a fresh draft")
    ap.add_argument("--publish", action="store_true", help="publish the SENT edition as an X Article, once per date")
    ap.add_argument("--force", action="store_true", help="with --publish: publish even if the edition is not 'sent'")
    a = ap.parse_args(argv)
    import drafts
    date = a.date or drafts.today_et()
    if a.publish:
        return _publish_cli(date, a.force)
    art = build_article(load_briefing(date), src="x")
    if a.print_html or not (a.draft_only or a.verify_only):
        print(art.title, f"\n[{art.n_free} free, {art.n_premium} premium, {len(art.images)} images, cover={art.cover_url}]\n")
        print(art.html)
        return 0
    if a.verify_only:
        res = asyncio.run(_verify_only(date, art, a.shots))
    else:
        res = asyncio.run(_draft_only(date, art, a.shots, reuse=not a.new))
    print(json.dumps(res, indent=1))
    return 1 if res.get("problems") else 0


_PUBLISHED_JS = "[...document.querySelectorAll('button')].some(b=>/^Unpublish/.test(b.getAttribute('aria-label')||b.innerText||''))"


async def _publish(edit_url: str) -> dict:
    """Open the saved draft, press Publish (plus X's confirm button if one appears), then reload and confirm."""
    from cdp_tab import CdpTab
    async with CdpTab(max_loads=4) as t:
        await t.send("Page.enable")
        await t.goto(edit_url, settle=9, ready=f"!!{ED}")
        await asyncio.sleep(3)
        if await t.eval(_PUBLISHED_JS):
            return {"published": True, "note": "already published"}
        top = """(()=>{const b=[...document.querySelectorAll('button')].find(b=>(b.getAttribute('aria-label')||b.innerText.trim())==='Publish'
            && !b.closest('[role=dialog]') && !b.disabled && b.getAttribute('aria-disabled')!=='true');
            if(!b) return null; const r=b.getBoundingClientRect(); return [r.x+r.width/2,r.y+r.height/2]})()"""
        pt = await _point(t, top, timeout=20)
        if not pt:
            raise RuntimeError("Publish button not found or disabled")
        await _mouse_click(t, pt[0], pt[1])
        confirm = """(()=>{const d=[...document.querySelectorAll('[role=dialog]')].pop(); if(!d) return null;
            const b=[...d.querySelectorAll('button')].find(b=>/^(Publish|Post)$/.test((b.innerText||'').trim()) && !b.disabled);
            if(!b) return null; const r=b.getBoundingClientRect(); return [r.x+r.width/2,r.y+r.height/2]})()"""
        confirmed = False
        for _ in range(20):
            await asyncio.sleep(1.5)
            if await t.eval(_PUBLISHED_JS) or "/compose/articles/edit/" not in (await t.eval("location.href") or ""):
                break
            if not confirmed:
                cp = await t.eval(confirm)
                if cp:
                    await _mouse_click(t, cp[0], cp[1])
                    confirmed = True
        await asyncio.sleep(3)
        landing = await t.eval("location.href")
        await t.goto(edit_url, settle=9)
        await asyncio.sleep(3)
        if not await t.eval(_PUBLISHED_JS):
            raise RuntimeError(f"after pressing Publish the draft does not show as published (landed on {landing})")
        link = await t.eval("""(()=>{const a=[...document.querySelectorAll('a[href*="/status/"],a[href*="/article/"]')]
            .map(a=>a.href).find(h=>!/compose/.test(h)); return a||''})()""")
        return {"published": True, "confirm_dialog": confirmed, "landing_url": landing, "post_url": link}


def _publish_cli(date: str, force: bool) -> int:
    import drafts
    from datetime import datetime, timezone
    state = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
    if state.get(date, {}).get("published_at"):
        print(f"{date}: X article already published at {state[date]['published_at']}")
        return 0
    row = drafts.get(date)
    if row is None:
        print(f"{date}: no Noon draft; nothing to publish")
        return 0
    if row["status"] != "sent" and not force:
        print(f"{date}: Noon edition status is {row['status']!r}, not sent; not publishing to X")
        return 0
    try:
        art = build_article(load_briefing(date), src="x")
        res = asyncio.run(_draft_only(date, art, None, reuse=True))
        if res.get("problems"):
            raise RuntimeError("draft check failed, not publishing: " + "; ".join(res["problems"]))
        state = json.loads(STATE_PATH.read_text())
        pub = asyncio.run(_publish(state[date]["edit_url"]))
        state[date].update({"published_at": datetime.now(timezone.utc).isoformat(), **pub})
        STATE_PATH.write_text(json.dumps(state, indent=1))
        print(json.dumps(state[date], indent=1))
        return 0
    except Exception as e:  # noqa: BLE001
        try:
            import sender
            sender.send_alert(f"X article not published for {date}",
                              f"The X Article step failed: {e}. The draft may be half-built; nothing was published "
                              f"unless X shows the article. Log: ~/work/noon/logs/x.log")
        except Exception:  # noqa: BLE001
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
