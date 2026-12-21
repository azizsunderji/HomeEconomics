"""Housing at Noon -> X Article (long-form post on the owner's X account, @AzizSunderji).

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
# New editor (16 Dec 2026): a Lexical editor. Parts carry data-article-part = cover | title | body.
ED = "document.querySelector('[data-article-part=body]')"
TITLE = "document.querySelector('textarea[data-article-part=title]')"
PASTE = """(html) => {
  const ed = %s;
  ed.focus();
  const dt = new DataTransfer();
  dt.setData('text/html', html);
  dt.setData('text/plain', html.replace(/<[^>]+>/g, ' '));
  ed.dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true}));
  return ed.innerHTML.length;
}""" % ED

# X serves the old Draft.js editor on some days and this one on others (18 and 21 Dec 2026 were the old one).
_LEGACY_JS = "!!document.querySelector('[data-testid=composer]') && !document.querySelector('[data-article-part=body]')"


class LegacyEditor(RuntimeError):
    """The page shows the old editor: x_article_legacy.py drives that one."""


# Buttons this tool may press. Anything else is refused; Publish/Preview/Post are never in the list.
_ALLOWED_BUTTONS = {"Insert", "Add a cover", "Save", "Apply"}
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
    """Blocks in the body that are not empty paragraphs (text blocks with text, plus image figures)."""
    return int(await t.eval(f"[...{ED}.children].filter(c=>c.querySelector('figure')||c.textContent.trim()).length") or 0)


async def _figures(t) -> int:
    return int(await t.eval(f"{ED}.querySelectorAll('figure').length") or 0)


async def _caret_in_empty_line(t) -> None:
    """Move the caret to the end of the body and make sure it sits in an empty paragraph (the Insert button
    only appears there): press Enter if the last block has content."""
    await t.eval(f"{ED}.focus()")
    await _ctrl(t, "End", "End", 35, "moveToEndOfDocument")
    await asyncio.sleep(0.6)
    last_empty = await t.eval(f"(()=>{{const l={ED}.lastElementChild; return !!l && l.tagName==='P' && !l.textContent.trim()}})()")
    if not last_empty:
        await _key(t, "Enter", "Enter", 13)
        await asyncio.sleep(0.8)
        await _ctrl(t, "End", "End", 35, "moveToEndOfDocument")
    await asyncio.sleep(0.8)


async def _insert_image(t, path: Path, expect_figures: int) -> None:
    """Caret goes to an empty last line. Insert > Media, hand the file to the multi-file input, wait until the
    figure exists and its picture has been uploaded (the src changes from blob: to the pbs.twimg.com URL)."""
    mi = None
    for _try in range(3):
        await _caret_in_empty_line(t)
        await _click_button(t, "Insert")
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
        raise RuntimeError("media file input not found")
    await t.send("DOM.setFileInputFiles", {"files": [str(path)], "objectId": oid})
    end = asyncio.get_event_loop().time() + 90
    while asyncio.get_event_loop().time() < end:
        if await _figures(t) >= expect_figures and not await t.eval(f"!!{ED}.querySelector('figure img[data-loading]')"):
            await _wait_saved(t)
            return
        await asyncio.sleep(1)
    raise RuntimeError("image did not appear in the body")


async def _wait_saved(t, timeout: float = 40) -> None:
    """The header reads 'Draft · N words · Saved' once autosave has caught up (the live figure keeps a blob: src
    until the draft is reloaded, so the upload itself is checked after the reload, in _verify)."""
    await asyncio.sleep(3)
    end = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < end:
        if await t.eval(r"/\bDraft\b[\s\S]{0,40}Saved/.test(document.body.innerText)"):
            return
        await asyncio.sleep(1)
    hdr = await t.eval(r"(document.body.innerText.match(/\bDraft\b[\s\S]{0,40}/)||[''])[0].replace(/\s+/g,' ')")
    await _shot(t, f"/tmp/x_savedfail_{int(asyncio.get_event_loop().time())}.png")
    raise RuntimeError(f"draft did not show 'Saved' (header: {hdr!r})")


async def _set_caption(t, idx: int, text: str) -> None:
    """Each figure has a 'Provide a caption (optional)' textarea: focus it and type the caption."""
    js = f"""(()=>{{const f=[...{ED}.querySelectorAll('figure')][{idx}]; if(!f) return false;
        f.scrollIntoView({{block:'center'}}); const x=f.querySelector('textarea'); if(!x) return false; x.focus(); return document.activeElement===x}})()"""
    ok = False
    for _ in range(4):
        ok = await t.eval(js)
        if ok:
            break
        await asyncio.sleep(1)
    if not ok:
        await _shot(t, "/tmp/x_capfail.png")
        raise RuntimeError(f"caption box of image {idx + 1} not found")
    await t.send("Input.insertText", {"text": text})
    await _wait_saved(t)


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
    """The cover slot is the single-file input (no crop dialog any more: X crops to 5:2 itself). With a cover
    already present the same input replaces it, so nothing is removed."""
    r = await t.send("Runtime.evaluate", {"expression": "document.querySelector('input[type=file]:not([multiple])')"})
    oid = r.get("result", {}).get("result", {}).get("objectId")
    if not oid:
        raise RuntimeError("cover file input not found")
    old = await t.eval("(document.querySelector('[data-article-part=cover] img')||{}).src||''")
    await t.send("DOM.setFileInputFiles", {"files": [str(path)], "objectId": oid})
    end = asyncio.get_event_loop().time() + 60
    while asyncio.get_event_loop().time() < end:
        src = await t.eval("(document.querySelector('[data-article-part=cover] img')||{}).src||''")
        if src and src != old:     # a blob: URL until the draft is reloaded; the upload is checked in _verify
            await _wait_saved(t)
            return "uploaded"
        await asyncio.sleep(1)
    raise RuntimeError("cover did not appear after upload")


VERIFY_JS = r"""JSON.stringify((()=>{const ed=%s; const blocks=[...ed.children];
  const tags=blocks.reduce((a,b)=>{const k=b.querySelector('figure')?'FIGURE':b.tagName; a[k]=(a[k]||0)+1; return a},{});
  const empty=blocks.filter(b=>!b.querySelector('figure') && !b.textContent.trim()).length;
  const links=[...ed.querySelectorAll('a[href]')];
  const cov=document.querySelector('[data-article-part=cover] img');
  return {url:location.href,
    title:(document.querySelector('textarea[data-article-part=title]')||{}).value,
    kinds:tags,
    empty_blocks:empty,
    links:links.length,
    hrefs:links.map(a=>a.href),
    caption_links:[],
    autolinks:links.filter(a=>a.textContent.trim().toLowerCase().replace(/^https?:\/\//,'').replace(/^www\./,'').replace(/\/$/,'')===a.hostname.replace(/^www\./,'')).map(a=>a.href),
    images:ed.querySelectorAll('figure img').length,
    unuploaded_images:[...ed.querySelectorAll('figure img')].filter(i=>!/^https:\/\/pbs\.twimg\.com\//.test(i.src)).length,
    captions:[...ed.querySelectorAll('figure')].map(f=>{const x=f.querySelector('textarea'); return x?x.value:null}),
    italic:ed.querySelectorAll('em').length,
    bold:ed.querySelectorAll('strong').length,
    cover:!!cov && /^https:\/\/pbs\.twimg\.com\//.test(cov.src),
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
    # the Lexical body fills a moment after the editor mounts: wait for its text (and the uploaded pictures), not just the element
    await t.goto(edit, settle=10, ready=f"!!{ED} && {ED}.textContent.length > 200", timeout=40)
    await asyncio.sleep(4)
    raw = None
    for _ in range(6):
        raw = await t.eval(VERIFY_JS)
        if raw:
            break
        await asyncio.sleep(5)
    if not raw:
        r = await t.send("Runtime.evaluate", {"expression": VERIFY_JS, "returnByValue": True})
        raise RuntimeError(f"verify script failed: {json.dumps(r.get('result', {}))[:600]}")
    check = json.loads(raw)
    exp = _expected(art)
    problems = []
    k = check["kinds"]
    # the pasted <h2> becomes X's "Subheading" (an h3 in the new editor)
    heads = k.get("H3", 0) + k.get("H2", 0)
    if heads != exp["h2"]:
        problems.append(f"headings {heads} != {exp['h2']}")
    if k.get("BLOCKQUOTE", 0) != exp["blockquote"]:
        problems.append(f"block quotes {k.get('BLOCKQUOTE', 0)} != {exp['blockquote']}")
    if check.get("title") != art.title:
        problems.append(f"title {check.get('title')!r} != {art.title!r}")
    if check.get("unuploaded_images"):
        problems.append(f"{check['unuploaded_images']} images not uploaded")
    if check["images"] != exp["images"]:
        problems.append(f"images {check['images']} != {exp['images']}")
    # X turns a typed "@handle" into a profile link on its own; those extra links are expected
    check["mention_links"] = [h for h in check["hrefs"] if re.fullmatch(r"https://x\.com/@?\w+", h)   # new editor links "@handle" to x.com/handle (16 Dec 2026)
                              # ... and typed "$5-per-package" / "#tag" become cashtag/hashtag search links (10 Dec 2026)
                              or re.fullmatch(r"https://x\.com/search\?q=%2[34][^&]*&src=(cashtag|hashtag)_click", h)]
    # ... and a bare domain typed in the text ("Realtor.com") becomes a link to that domain (7 Dec 2026)
    auto = {h for h in check.get("autolinks") or [] if _norm(h) not in {_norm(w) for w in exp["hrefs"]}}
    check["hrefs"] = [h for h in check["hrefs"] if h not in check["mention_links"] and h not in auto]
    if [_norm(h) for h in check["hrefs"]] != [_norm(h) for h in exp["hrefs"]]:
        got, want = [_norm(h) for h in check["hrefs"]], [_norm(h) for h in exp["hrefs"]]
        diff = [(i, g, w) for i, (g, w) in enumerate(zip(got, want)) if g != w][:5]
        problems.append(f"link hrefs differ from the built HTML ({len(got)} vs {len(want)}): {diff}")
    if check["empty_blocks"]:
        problems.append(f"{check['empty_blocks']} empty blocks")
    if not check["cover"] and art.cover_url:
        problems.append("cover missing")
    if check["leftover_placeholders"]:
        problems.append("placeholder text left in the body")
    want_caps = [im.get("caption_text") or None for im in art.images]
    if [c or None for c in check["captions"]] != want_caps:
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

    h2 = lambda rx: "[...%s.querySelectorAll('h3,h2')].find(h=>/%s/.test(h.innerText))" % (ED, rx)
    teaser_js = ("[...%s.querySelectorAll('h3,h2')].find(h=>{const n=h.nextElementSibling; return n&&/Upgrade to read/.test(n.innerText)})" % ED)
    await snap(1, "%s.firstElementChild" % ED, top=True)                  # cover and title
    await snap(2, "%s.firstElementChild" % ED, -330)                      # title, opener, summary
    await snap(3, "%s.querySelector('figure')" % ED, 330)                 # a chart and its caption
    await snap(4, teaser_js, -30)                                          # the first premium teaser
    await snap(5, "%s.querySelector('blockquote')" % ED, -150)            # a context quote
    await snap(6, h2("Paper of the Day"), -30)
    check["status"] = await t.eval(r"(document.body.innerText.match(/\bDraft\b[\s\S]{0,40}/)||[''])[0].replace(/\s+/g,' ')")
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
            await t.goto(ARTICLES_URL, settle=8, ready="[...document.querySelectorAll('button')].some(b=>(/^(create|write)$/i.test((b.getAttribute('aria-label')||b.innerText||'').trim())&&b.getBoundingClientRect().width>0))")
            pt = await t.eval("""(()=>{const b=[...document.querySelectorAll('button')].find(b=>(/^(create|write)$/i.test((b.getAttribute('aria-label')||b.innerText||'').trim())&&b.getBoundingClientRect().width>0));
                if(!b) return null; const r=b.getBoundingClientRect(); return [r.x+r.width/2,r.y+r.height/2]})()""")
            if not pt:
                raise RuntimeError("new-article button not found")
            await _mouse_click(t, pt[0], pt[1])    # 'create' ('Write' since 16 Dec 2026) makes a new empty draft; it publishes nothing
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
        if not await t.eval(f"!!{ED}") and await t.eval(_LEGACY_JS):
            raise LegacyEditor("X is serving the old article editor")

        # title
        await t.eval(f"(()=>{{const x={TITLE};x.focus();x.select()}})()")
        await t.send("Input.insertText", {"text": art.title})
        await asyncio.sleep(1)

        # body: clear, then text / image / text / image ... (caret always at the end of the body)
        await _clear_body(t)
        for i, seg in enumerate(segs):
            if seg.strip():
                await t.eval(f"{ED}.focus()")
                await _ctrl(t, "End", "End", 35, "moveToEndOfDocument")
                await asyncio.sleep(0.6)
                await t.eval(f"({PASTE})({json.dumps(seg)})")
                await asyncio.sleep(3)
            if i < len(art.images):
                await t.eval(f"{ED}.focus()")
                await _ctrl(t, "End", "End", 35, "moveToEndOfDocument")
                await asyncio.sleep(0.6)
                await _insert_image(t, files[art.images[i]["n"]], expect_figures=i + 1)
                if art.images[i].get("caption_text"):
                    await _set_caption(t, i, art.images[i]["caption_text"])
                await asyncio.sleep(1)

        cover = "none"
        if art.cover_url:
            cover = await _set_cover(t, files[0])

        return await _verify(t, edit, art, shots, cover)


def _build_draft(date: str, art: Article, shots: str | None, reuse: bool = True):
    """Build the saved draft in whichever editor X serves. Returns (check result, the module whose _publish fits)."""
    try:
        return asyncio.run(_draft_only(date, art, shots, reuse=reuse)), sys.modules[__name__]
    except LegacyEditor:
        import x_article_legacy as legacy
        print(f"{date}: X is serving the old article editor; using x_article_legacy")
        return asyncio.run(legacy._draft_only(date, art, shots, reuse=True)), legacy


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
        res, _ = _build_draft(date, art, a.shots, reuse=not a.new)
    print(json.dumps(res, indent=1))
    return 1 if res.get("problems") else 0


# New editor (16 Dec 2026): a published article's top bar reads "Published · Saved" with a View button, and has no
# Publish/Preview buttons; a draft's reads "Draft · N words · Saved". (UNVERIFIED: the Publish confirm dialog.)
_PUBLISHED_JS = ("(()=>{const e=document.elementFromPoint(640,27); return !!e && /^Published\\b/.test((e.textContent||'').trim())"
                 " && ![...document.querySelectorAll('button')].some(b=>(b.innerText||'').trim()==='Publish')})()")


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
    if state.get(date, {}).get("failed_at") and not force:
        # one attempt and one alert email per day (16 Dec 2026: a failure used to repeat every 3 minutes, each with an email)
        print(f"{date}: X article step already failed at {state[date]['failed_at']}; not retrying without --force")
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
        res, mod = _build_draft(date, art, None)
        if res.get("problems"):
            raise RuntimeError("draft check failed, not publishing: " + "; ".join(res["problems"]))
        state = json.loads(STATE_PATH.read_text())
        pub = asyncio.run(mod._publish(state[date]["edit_url"]))
        state[date].pop("failed_at", None); state[date].pop("error", None)
        state[date].update({"published_at": datetime.now(timezone.utc).isoformat(), **pub})
        STATE_PATH.write_text(json.dumps(state, indent=1))
        print(json.dumps(state[date], indent=1))
        return 0
    except Exception as e:  # noqa: BLE001
        try:
            st = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
            st.setdefault(date, {}).update({"failed_at": datetime.now(timezone.utc).isoformat(), "error": str(e)[:300]})
            STATE_PATH.write_text(json.dumps(st, indent=1))
        except Exception:  # noqa: BLE001
            pass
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
