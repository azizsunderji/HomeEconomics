"""Housing at Noon -> LinkedIn newsletter article ("Home Economics", the owner's personal newsletter).

Two parts, kept separate so the first can be tested without a browser:

  build_article(briefing) -> Article        pure function: Noon draft JSON -> title + body HTML (+ images)
  --draft-only                              drives the always-on Chrome (CDP 127.0.0.1:9223, LinkedIn logged
                                            in) to create/update a SAVED, UNPUBLISHED article draft attached
                                            to the newsletter.

Publishing (owner, 30 Nov 2026): `--publish` rebuilds the draft from the Noon edition and publishes it to the
newsletter, which notifies every subscriber and cannot be undone. Guards: only an edition whose email has gone
out (drafts status "sent"; --force overrides) and at most once per date (linkedin_drafts.json "published_at").
noon-linkedin.timer runs it every 3 minutes, 12:00-23:57 ET on weekdays, so the issue follows the email
whenever it is sent. A failure sends an alert email (sender.send_alert).

Content (owner's brief): standfirst + sign-up line; free themes in full (headings, links, charts, context boxes
as block quotes labelled "Context"); premium themes as the same ~32-word teaser the free email shows
(`email_lunch._locked_teaser`) with "Upgrade to read →"; Paper of the Day; closing sign-up line. Excluded:
"Home from Home Economics" (`_own_posts`), front pages, footer, unsubscribe, pills.

Usage:
    set -a; . ~/.noon_env; set +a
    python linkedin_article.py --date 2026-11-30 --print-html          # build only, no browser
    python linkedin_article.py --date 2026-11-30 --draft-only          # save the LinkedIn draft
    python linkedin_article.py --date 2026-11-30 --draft-only --shots out_prefix   # + screenshots
    python linkedin_article.py --publish                                 # today, if sent and not yet published
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import html as _html
import hashlib
import json
import os
import re
import sys
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import paths  # noqa: F401  (puts pulse/scripts on sys.path)
from delivery import email_lunch as el
from delivery.email_lunch import (  # noqa: E402
    FREE_ENTRY_COUNT, UPGRADE_URL, _locked_teaser, _split_blocks, _quote_parts,
)

# Owner, 15 Dec 2026: social reposts should open the latest edition (which has the sign-up box on top) instead of
# the sign-up page. Off until NOON_SOCIAL_LINK_LATEST is set. x_article.py reuses this module's article, so its links
# carry the same address; set NOON_SOCIAL_SRC=x in that process to tag them as coming from X.
SOCIAL_LINK_LATEST = os.environ.get("NOON_SOCIAL_LINK_LATEST", "").strip().lower() in ("1", "true", "on", "yes")
SIGNUP_URL = (f"https://noon.homeeconomics.us/latest?src={os.environ.get('NOON_SOCIAL_SRC', 'linkedin')}" if SOCIAL_LINK_LATEST
              else "https://homeeconomics.us/noon")   # resolves (HTTP 200); the sign-up page in the app
TITLE_PREFIX = "Housing at Noon: "
NEWSLETTER_URL = "https://www.linkedin.com/newsletters/home-economics-7100905873996165121/"
STATE_PATH = Path(os.environ.get("NOON_LOG_DIR", str(Path.home() / "work" / "noon" / "logs"))).parent / "linkedin_drafts.json"
IMG_DIR = Path(os.environ.get("NOON_LOG_DIR", str(Path.home() / "work" / "noon" / "logs"))).parent / "linkedin_images"
LI_TITLE_MAX = 150  # LinkedIn's article title limit

# Owner, 30 Nov 2026: open by saying what this is, short and in italics.
ABOUT_TEXT = ("Housing at Noon is a daily roundup of the housing conversation: the themes running through "
              "social media, Substack, the mainstream press and new data, with Home Economics analysis "
              "and charts. It arrives by email every weekday at noon.")
SUMMARY_HEADING = "Today's summary"
THEMES_HEADING = "Today's themes"
SIGNUP_LINE_MD = f"Get Housing at Noon by email every weekday at noon: [sign up free →]({SIGNUP_URL})"
CLOSING_LINE_MD = f"Housing at Noon arrives by email every weekday at noon. [Sign up free →]({SIGNUP_URL})"


@dataclass
class Article:
    title: str
    html: str                      # body; image spots are `<p>[[IMG:n]]</p>` placeholders
    images: list[dict] = field(default_factory=list)   # [{"n": 1, "url": ..., "caption_text": ...}]
    cover_url: str = ""
    n_free: int = 0
    n_premium: int = 0


# ── markdown -> HTML (the small dialect the editor writes) ──────────────────

_LINK_RE = re.compile(r"""\[([^\]\n]*)\]\(([^)\s]+)(?:\s+(?:"[^"]*"|'[^']*'))?\s*\)""")
_BULLET_RE = re.compile(r"^[-*•]\s+")
_BARE_URL_RE = re.compile(r"(?<![\"'>=])(https?://[^\s<>)\]]+[^\s<>)\].,;:!?])")
_FREE_TITLE_RE = re.compile(r"""\s(["'])free\1\s*\)$""", re.IGNORECASE)

# Owner, 3 Dec 2026: "The links you're putting into the articles on X and on LinkedIn for the Housing at Noon are
# not going to my paywall. They're going to the actual sources, which is wrong." Source links get the same wall as
# the free email (variants.make_free_variant, with render.py's own-link protection: Home Economics, ProMap and the
# owner's own posts stay live, as do links flagged "Keep in free edition"). ?src= tells the two platforms apart.
WALL_BASE = "https://homeeconomics.us/noon/upgrade"


def _wall_links(html: str, briefing: dict, src: str) -> str:
    import render
    from delivery.variants import make_free_variant
    protected, keep = render._protect_own_links(html, render._own_post_urls(briefing))
    out = render._restore_own_links(make_free_variant(protected, wall_url=f"{WALL_BASE}?src={src}"), keep)
    return out.replace(' data-free="1"', "")


def _inline(md: str) -> str:
    """Inline markdown -> HTML: links (title attr dropped), **bold**, *italic*; everything else escaped.
    A link titled "free" (the editor's "Keep in free edition" flag) carries data-free="1" until _wall_links."""
    stash: list[str] = []

    def _keep(m: re.Match) -> str:
        label, url = m.group(1), m.group(2)
        free = ' data-free="1"' if _FREE_TITLE_RE.search(m.group(0)) else ""
        stash.append(f'<a href="{_html.escape(url, quote=True)}"{free}>{_html.escape(label)}</a>')
        return f"\x00{len(stash) - 1}\x00"

    t = _LINK_RE.sub(_keep, str(md))
    t = _html.escape(t, quote=False)
    t = _BARE_URL_RE.sub(lambda m: f'<a href="{m.group(1)}">{m.group(1)}</a>', t)
    t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
    t = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", t)
    return re.sub(r"\x00(\d+)\x00", lambda m: stash[int(m.group(1))], t)


def _paras(md: str, tag: str = "p") -> str:
    """Blank-line separated paragraphs (and "- " bullet runs) -> HTML."""
    out: list[str] = []
    for block in re.split(r"\n\s*\n", str(md).strip()):
        block = block.strip()
        if not block:
            continue
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if all(re.match(r"^[-*•]\s+", ln) for ln in lines):
            items = [_inline(_BULLET_RE.sub("", ln)) for ln in lines]
            out.append("<ul>" + "".join(f"<li>{x}</li>" for x in items) + "</ul>")
        else:
            out.append(f"<{tag}>{_inline(' '.join(lines))}</{tag}>")
    return "".join(out)


class _Ctx:
    """Collects image placeholders while converting."""
    def __init__(self) -> None:
        self.images: list[dict] = []

    def image(self, caption: str, url: str, prev_link: str = "") -> str:
        n = len(self.images) + 1
        bare = re.sub(r"\s+", " ", caption).strip()
        if re.fullmatch(r"(?:https?://)?(?:www\.)?[\w.-]+\.[a-z]{2,}(?:/\S*)?", bare):
            link = bare if bare.startswith("http") else "https://" + bare
        else:
            m = _LINK_RE.search(caption)
            link = m.group(2) if m else (prev_link or SIGNUP_URL)
        # LinkedIn's image block has its own plain-text caption field (250 characters); links in it are lost
        cap = re.sub(r"\s+", " ", _LINK_RE.sub(lambda m: m.group(1), caption)).strip()[:250]
        # Owner, 30 Nov 2026: the caption matches the draft's exactly, including bare ProMap share URLs
        self.images.append({"n": n, "url": url, "caption_text": cap, "link": link})
        return f"<p>[[IMG:{n}]]</p>"


def md_to_html(md: str, ctx: _Ctx) -> str:
    """Entry/standfirst/paper markdown -> HTML. Context boxes become italic block quotes led by "Context:";
    pull quotes become a block quote with the attribution after an em dash; images become placeholders."""
    out: list[str] = []
    last = ""

    def _last_link(text: str) -> str:
        ms = list(_LINK_RE.finditer(text))
        return ms[-1].group(2) if ms else ""

    for seg in _split_blocks(md):
        kind = seg[0]
        if kind == "text":
            out.append(_paras(seg[1]))
            last = _last_link(seg[1]) or last
        elif kind == "image":
            out.append(ctx.image(seg[1], seg[2], last))
        elif kind == "context":
            inner: list[str] = []
            for s in _split_blocks(seg[1]):
                if s[0] == "text":
                    inner.append(_paras(s[1]))
                elif s[0] == "image":
                    inner.append(ctx.image(s[1], s[2], last))
            body = "".join(inner)
            # each paragraph becomes its own block quote (LinkedIn shows these as an italic quote block)
            body = re.sub(r"<p>(.*?)</p>", r"<blockquote><p><em>\1</em></p></blockquote>", body)
            if body.startswith("<blockquote><p><em>"):
                body = "<blockquote><p><em>Context: " + body[len("<blockquote><p><em>"):]
            else:
                body = "<blockquote><p><em>Context</em></p></blockquote>" + body
            out.append(body)
        elif kind == "quote":
            who = f" — {_inline(seg[2])}" if seg[2] else ""
            out.append(f"<blockquote><p>{_inline(seg[1])}{who}</p></blockquote>")
    return "".join(out)


# ── the article ──────────────────────────────────────────────────────────────

def _sorted_entries(briefing: dict) -> list[dict]:
    entries = [e for e in (briefing.get("entries") or []) if isinstance(e, dict)]
    entries.sort(key=lambda e: (e.get("rank") is None, e.get("rank", 10**6)))
    return entries


def _cap_title(t: str) -> str:
    t = (t or "").strip()
    return t[:1].upper() + t[1:]


def _listen_line(briefing: dict, src: str) -> str:
    """The audio edition, for public readers: the free recording's page. "" when the day has no free recording."""
    try:
        import audio
        date = str(briefing.get("date") or "")[:10]
        url = audio.listen_urls(date).get("free")
        if not url or "?" in url:                # never a link that carries the premium key
            return ""
        mins = (audio.listen_labels(date) or {}).get("free") or ""
        return (f'<p><a href="{_html.escape(url + "?src=" + src, quote=True)}">▶ Listen to this edition</a>'
                + (f" ({_html.escape(mins)})" if mins else "") + "</p>")
    except Exception:  # noqa: BLE001 - audio must never block the article
        return ""


def build_article(briefing: dict, src: str = "linkedin") -> Article:
    """Pure function: the Noon draft JSON -> LinkedIn article (title, body HTML, image list, cover).
    Every external source link (body text and image hyperlinks) points at the upgrade wall, tagged ?src=`src`."""
    ctx = _Ctx()
    entries = _sorted_entries(briefing)
    shown, withheld = el._split_entries(entries, "free")
    locked = {id(e) for e in withheld}

    lead = _cap_title(entries[0].get("title", "")) if entries else ""
    title = (TITLE_PREFIX + lead).strip()
    if len(title) > LI_TITLE_MAX:
        title = title[: LI_TITLE_MAX - 1].rstrip() + "…"

    parts: list[str] = []
    parts.append(f'<p><em>{_html.escape(ABOUT_TEXT)} <a href="{SIGNUP_URL}">Sign up free →</a></em></p>')
    intro, _src = el._intro_text(briefing, entries)
    if intro:
        parts.append(f"<h2>{SUMMARY_HEADING}</h2>")
        parts.append(md_to_html(intro, ctx))
    parts.append(f"<h2>{THEMES_HEADING}</h2>")

    for i, e in enumerate(entries, start=1):
        num = e.get("rank") if isinstance(e.get("rank"), int) else i
        head = f"<h2>{num}. {_html.escape(_cap_title(e.get('title', '')))}</h2>"
        if id(e) in locked:
            teaser = _locked_teaser(e.get("summary") or "", end_after=e.get("teaser_end"))
            # LinkedIn turns "Realtor.com" into a live link on paste; a word joiner after the dot stops that
            teaser = re.sub(r"(?<=[A-Za-z0-9])\.(?=(?:com|org|net|gov|edu|io|us|co)\b)", ".\u2060", teaser)
            parts.append(head + f'<p>{_html.escape(teaser)} <a href="{UPGRADE_URL}">Upgrade to read →</a></p>')
        else:
            parts.append(head + md_to_html((e.get("summary") or "").strip(), ctx))

    paper = briefing.get("paper_of_the_day")
    if isinstance(paper, dict) and paper.get("title"):
        url = paper.get("url") or ""
        t = _html.escape(paper["title"])
        parts.append("<h2>Paper of the Day</h2>")
        linked = f'<a href="{_html.escape(url, quote=True)}">{t}</a>' if url else t
        # title, authors and publication in one paragraph (owner: no gap between title and authors; LinkedIn's
        # editor drops line breaks inside a paragraph, so they run on one line)
        line = f"<strong>{linked}</strong>"
        if paper.get("authors"):
            line += f" by {_html.escape(paper['authors'])}."
        meta = ", ".join(x for x in (paper.get("publication"), paper.get("date")) if x)
        if meta:
            line += f" <em>{_html.escape(meta)}</em>"
        parts.append(f"<p>{line}</p>")
        if (paper.get("key_finding") or "").strip():
            parts.append(f"<p><strong>{_inline(paper['key_finding'].strip())}</strong></p>")
        summ = md_to_html(paper.get("summary") or "", ctx)
        if url:
            link = f'<a href="{_html.escape(url, quote=True)}">Read the paper →</a>'
            if summ.endswith("</p>"):
                summ = summ[:-4] + " " + link + "</p>"
            else:
                summ += f"<p>{link}</p>"
        parts.append(summ)

    parts.append(_paras(CLOSING_LINE_MD))

    # cover: the lead theme's first chart (else the first image anywhere)
    lead_imgs = [m.group(2) for m in el._MD_IMAGE_RE.finditer(entries[0].get("summary") or "")] if entries else []
    cover = lead_imgs[0] if lead_imgs else (ctx.images[0]["url"] if ctx.images else "")
    for im in ctx.images:
        walled = _wall_links(f'<a href="{_html.escape(im["link"], quote=True)}">x</a>', briefing, src)
        im["link"] = _html.unescape(re.search(r'href="([^"]*)"', walled).group(1))
    html = _wall_links("".join(parts), briefing, src)
    listen = _listen_line(briefing, src)
    if listen:                                   # after the about line (the first paragraph); added after the wall pass
        cut = html.find("</p>") + 4
        html = html[:cut] + listen + html[cut:]
    return Article(title=title, html=html, images=ctx.images, cover_url=cover,
                   n_free=len(shown), n_premium=len(withheld))


def load_briefing(date: str) -> dict:
    """Read-only: the editor's draft JSON for `date` (never saves)."""
    import drafts
    row = drafts.get(date)
    if not row:
        raise SystemExit(f"no Noon draft for {date}")
    j = row["json"]
    return json.loads(j) if isinstance(j, str) else j


# ── browser step ────────────────────────────────────────────────────────────

_BLOCKED = re.compile(r"\b(publish|next|schedule|post|share|send)\b", re.I)


def _refuse_publish_click(label: str) -> None:
    if _BLOCKED.search(label or ""):
        raise RuntimeError(f"refusing to click '{label}': this tool never publishes")


def download_images(art: Article) -> dict[int, Path]:
    IMG_DIR.mkdir(parents=True, exist_ok=True)
    paths_: dict[int, Path] = {}
    urls = [(0, art.cover_url)] if art.cover_url else []
    urls += [(im["n"], im["url"]) for im in art.images]
    for n, u in urls:
        ext = os.path.splitext(u.split("?")[0])[1] or ".jpg"
        # The cache name includes a hash of the whole URL. Named by basename alone (until 11 Dec 2026), every own
        # chart hosted as .../own/<slug>/1_hd.png shared one cache file, so the Atlanta map of 11 Dec was published
        # on X and LinkedIn as the rent-or-own chart cached on 30 Nov.
        p = IMG_DIR / (hashlib.sha1(u.encode()).hexdigest()[:10] + "_"
                       + re.sub(r"\W+", "_", os.path.splitext(u.split("?")[0].split("/")[-1])[0]) + ext)
        if not p.exists():
            req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
            p.write_bytes(urllib.request.urlopen(req, timeout=60).read())
        paths_[n] = p
    return paths_


PASTE_JS = r"""
(html) => {
  const ed = document.querySelector('.ProseMirror');
  ed.focus();
  const dt = new DataTransfer();
  dt.setData('text/html', html);
  dt.setData('text/plain', html.replace(/<[^>]+>/g, ' '));
  ed.dispatchEvent(new ClipboardEvent('paste', {clipboardData: dt, bubbles: true, cancelable: true}));
  return ed.innerHTML.length;
}
"""

# Dialogs the tool may confirm with their own "Next" (it confirms the image, it does not publish).
_ALLOWED_DIALOGS = ("Add cover image or video", "Add image or video")


async def _mouse_click(t, x: float, y: float) -> None:
    for typ in ("mouseMoved", "mousePressed", "mouseReleased"):
        await t.send("Input.dispatchMouseEvent", {"type": typ, "x": x, "y": y, "button": "left",
                                                  "buttons": 1 if typ != "mouseReleased" else 0, "clickCount": 1})
        await asyncio.sleep(0.15)


async def _key(t, key: str, code: str, vk: int) -> None:
    for typ in ("keyDown", "keyUp"):
        await t.send("Input.dispatchKeyEvent", {"type": typ, "key": key, "code": code, "windowsVirtualKeyCode": vk})


async def _choose_file(t, point_js: str, path: Path, timeout: float = 20) -> None:
    """Real mouse click at the point `point_js` returns ([x, y]); the file chooser it opens is intercepted
    and answered with `path` (a programmatic .click() has no user activation, so Chrome would not open it)."""
    await t.send("Page.setInterceptFileChooserDialog", {"enabled": True})
    # point_js may scroll the control into view; LinkedIn scrolls smoothly, so measure again once it settles
    await t.eval(point_js)
    await asyncio.sleep(1.5)
    pt = await t.eval(point_js)
    if not pt:
        raise RuntimeError("upload control not found")
    for typ in ("mouseMoved", "mousePressed", "mouseReleased"):
        t._n += 1
        await t.ws.send(json.dumps({"id": t._n, "method": "Input.dispatchMouseEvent", "params": {
            "type": typ, "x": pt[0], "y": pt[1], "button": "left", "buttons": 1 if typ != "mouseReleased" else 0,
            "clickCount": 1}}))
        await asyncio.sleep(0.15)
    got = None
    loop = asyncio.get_event_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        m = json.loads(await asyncio.wait_for(t.ws.recv(), timeout=timeout))
        if m.get("method") == "Page.fileChooserOpened":
            got = m["params"]
            break
    if not got:
        await t.send("Page.setInterceptFileChooserDialog", {"enabled": False})
        raise RuntimeError("file chooser did not open")
    await t.send("DOM.setFileInputFiles", {"files": [str(path)], "backendNodeId": got["backendNodeId"]})
    await t.send("Page.setInterceptFileChooserDialog", {"enabled": False})


async def _confirm_dialog(t, expect: str, timeout: float = 90) -> None:
    """Wait for the image dialog named `expect`, then press ITS Next (confirms the image; nothing is published).
    Refuses any dialog not in _ALLOWED_DIALOGS."""
    if expect not in _ALLOWED_DIALOGS:
        raise RuntimeError(f"dialog '{expect}' not allowed")
    js = """(()=>{const d=[...document.querySelectorAll('[role=dialog]')].find(d=>d.innerText.includes(%s));
        if(!d) return null; const b=[...d.querySelectorAll('button')].find(b=>b.innerText.trim()==='Next');
        if(!b || b.disabled) return null; const r=b.getBoundingClientRect(); return [r.x+r.width/2,r.y+r.height/2]})()""" % json.dumps(expect)
    loop = asyncio.get_event_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        pt = await t.eval(js)
        if pt:
            await asyncio.sleep(1.5)
            await _mouse_click(t, pt[0], pt[1])
            await asyncio.sleep(3)
            return
        await asyncio.sleep(1)
    raise RuntimeError(f"dialog '{expect}' never became ready")


async def _set_image_link(t, url: str, timeout: float = 30) -> None:
    """In the 'Add image or video' dialog: Hyperlink -> type the URL -> Add (back to the image view)."""
    dlg = "[...document.querySelectorAll('[role=dialog]')].find(d=>d.innerText.includes('Add image or video'))"
    btn = """(()=>{const d=%s; if(!d) return null; const b=[...d.querySelectorAll('button')].find(b=>b.innerText.trim()===%s);
        if(!b || b.disabled) return null; const r=b.getBoundingClientRect(); return [r.x+r.width/2,r.y+r.height/2]})()"""
    loop = asyncio.get_event_loop()
    end = loop.time() + timeout
    pt = None
    while loop.time() < end and not pt:
        pt = await t.eval(btn % (dlg, json.dumps("Hyperlink")))
        if not pt:
            await asyncio.sleep(1)
    if not pt:
        raise RuntimeError("image dialog has no Hyperlink button")
    await _mouse_click(t, pt[0], pt[1])
    await asyncio.sleep(1.5)
    ok = await t.eval("(()=>{const d=%s; const i=d&&d.querySelector('input[placeholder*=URL]'); if(!i) return false; i.focus(); i.select(); return true})()" % dlg)
    if not ok:
        raise RuntimeError("hyperlink URL field not found")
    await t.send("Input.insertText", {"text": url})
    await asyncio.sleep(1)
    pt = await t.eval(btn % (dlg, json.dumps("Add")))
    if not pt:
        raise RuntimeError("hyperlink Add button not ready")
    await _mouse_click(t, pt[0], pt[1])
    await asyncio.sleep(2)


async def _shot(t, path: str) -> None:
    out = await t.send("Page.captureScreenshot", {"format": "png"})
    Path(path).write_bytes(base64.b64decode(out["result"]["data"]))


async def _draft_only(date: str, art: Article, shots: str | None, reuse: bool = True) -> dict:
    """Create or update the SAVED, UNPUBLISHED LinkedIn draft for `date`. Never clicks Publish/Next/Schedule
    on the editor itself; the only "Next" pressed is inside the cover/image upload dialogs."""
    from cdp_tab import CdpTab
    files = download_images(art)
    state = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
    edit_url = state.get(date, {}).get("edit_url") if reuse else None
    async with CdpTab(max_loads=6) as t:
        await t.send("Page.enable")
        await t.send("DOM.enable")
        if edit_url:
            await t.goto(edit_url, settle=9, ready="!!document.querySelector('.ProseMirror')")
        else:
            await t.goto(NEWSLETTER_URL, settle=8,
                         ready="[...document.querySelectorAll('button')].some(b=>/Create new edition/i.test(b.innerText))")
            # "Create new edition" only opens the editor with the Home Economics newsletter pre-selected
            ok = await t.eval("""(()=>{const b=[...document.querySelectorAll('button')].find(x=>/Create new edition/i.test(x.innerText));
                                     if(!b) return false; b.click(); return true})()""")
            if not ok:
                raise RuntimeError("'Create new edition' button not found")
            for _ in range(30):
                await asyncio.sleep(1)
                if await t.eval("!!document.querySelector('.ProseMirror') && !!document.querySelector('.article-editor-headline__textarea')"):
                    break
        await asyncio.sleep(2)

        # title
        await t.eval("(()=>{const x=document.querySelector('.article-editor-headline__textarea');x.focus();x.select()})()")
        await t.send("Input.insertText", {"text": art.title})
        await asyncio.sleep(1)

        # body: clear, then paste the HTML (links, headings, block quotes survive; image spots are placeholders)
        await t.eval("(()=>{const ed=document.querySelector('.ProseMirror');ed.focus();document.execCommand('selectAll')})()")
        await _key(t, "Delete", "Delete", 46)
        await asyncio.sleep(1)
        await t.eval(f"({PASTE_JS})({json.dumps(art.html)})")
        await asyncio.sleep(4)

        # cover (only when the editor still offers the empty cover slot)
        cover = "none"
        if art.cover_url and await t.eval("[...document.querySelectorAll('button')].some(b=>/Upload from computer/i.test(b.innerText))"):
            await _choose_file(t, """(()=>{const b=[...document.querySelectorAll('button')].find(b=>/Upload from computer/i.test(b.innerText));
                b.scrollIntoView({block:'center'});const r=b.getBoundingClientRect();return [r.x+r.width/2,r.y+r.height/2]})()""", files[0])
            await _confirm_dialog(t, "Add cover image or video")
            cover = "uploaded"
        elif art.cover_url:
            cover = "kept existing"

        # body images: select each placeholder paragraph, delete it, upload through the toolbar image button
        for im in art.images:
            n = im["n"]
            found = await t.eval("""(()=>{const ed=document.querySelector('.ProseMirror');
                const p=[...ed.querySelectorAll('p')].find(p=>p.textContent.trim()==='[[IMG:%d]]'); if(!p) return false;
                ed.focus(); p.scrollIntoView({block:'center'}); const r=document.createRange(); r.selectNodeContents(p);
                const s=getSelection(); s.removeAllRanges(); s.addRange(r); return true})()""" % n)
            if not found:
                raise RuntimeError(f"placeholder {n} missing from the editor")
            await t.eval("document.querySelectorAll('textarea.article-editor-figure-caption').forEach(x=>x.dataset.seen='1')")
            await t.eval("document.execCommand('delete')")
            await asyncio.sleep(1)
            if await t.eval("[...document.querySelectorAll('.ProseMirror p')].some(p=>p.textContent.trim()==='[[IMG:%d]]')" % n):
                raise RuntimeError(f"placeholder {n} could not be cleared")
            await _choose_file(t, """(()=>{const b=[...document.querySelectorAll('.scaffold-formatted-text-editor-icon-button')]
                .find(b=>/image-medium/.test(b.innerHTML)); if(!b) return null; const r=b.getBoundingClientRect();
                return [r.x+r.width/2,r.y+r.height/2]})()""", files[n])
            if im.get("link"):
                await _set_image_link(t, im["link"])
            await _confirm_dialog(t, "Add image or video")
            await asyncio.sleep(3)
            if im.get("caption_text"):
                await t.eval("""(()=>{const x=[...document.querySelectorAll('textarea.article-editor-figure-caption')].find(x=>!x.dataset.seen);
                    if(x){x.scrollIntoView({block:'center'});x.focus();}})()""")
                await t.send("Input.insertText", {"text": im["caption_text"]})
                await asyncio.sleep(1)

        # LinkedIn leaves an empty paragraph under each uploaded image (a big gap): put the caret in it
        # and forward-delete, which removes the empty block and keeps the next one
        for _ in range(3 * len(art.images) + 3):
            pos = await t.eval("""(()=>{const ed=document.querySelector('.ProseMirror');
                const p=[...ed.querySelectorAll(':scope > p')].find(p=>!p.textContent.trim() && !p.querySelector('img')
                    && p.previousElementSibling && /FIGURE|DIV/.test(p.previousElementSibling.tagName)
                    && p.previousElementSibling.querySelector('img') && p.nextElementSibling);
                if(!p) return false; p.scrollIntoView({block:'center'}); ed.focus();
                const r=document.createRange(); r.setStart(p,0); r.collapse(true);
                const s=getSelection(); s.removeAllRanges(); s.addRange(r); return true})()""")
            if not pos:
                break
            await _key(t, "Delete", "Delete", 46)
            await asyncio.sleep(0.6)

        # verify
        await asyncio.sleep(5)
        check = json.loads(await t.eval(r"""JSON.stringify((()=>{const ed=document.querySelector('.ProseMirror');
            return {url:location.href, title:document.querySelector('.article-editor-headline__textarea').value,
              headings:ed.querySelectorAll('h1,h2,h3').length, links:ed.querySelectorAll('a[href]').length,
              imgs:ed.querySelectorAll('img').length, blockquotes:ed.querySelectorAll('blockquote').length,
              leftover_placeholders:(ed.innerText.match(/\[\[IMG:\d+\]\]/g)||[]).length,
              img_prev:(()=>{const i=ed.querySelector('img');const f=i&&(i.closest('figure')||i.parentElement);const pr=f&&f.previousElementSibling;return pr?pr.innerText.slice(-60):null})(),
              img_caption:(()=>{const x=ed.querySelector('textarea.article-editor-figure-caption');return x?x.value:null})(),
              hrefs:[...ed.querySelectorAll('a[href]')].map(a=>a.href),
              newsletter:(document.body.innerText.match(/Home Economics/)||[null])[0]}})())"""))
        m = re.search(r"/article/edit/(\d+)", check["url"])
        if not m:
            raise RuntimeError(f"editor never produced a draft id (url {check['url']})")
        edit = f"https://www.linkedin.com/article/edit/{m.group(1)}/"
        state.setdefault(date, {}).update({"edit_url": edit, "title": art.title})   # keeps the day's attempt count
        STATE_PATH.write_text(json.dumps(state, indent=1))
        check["edit_url"], check["cover"] = edit, cover
        if shots:
            # first shot: the title, the italic "what this is" line and the start of the summary
            await t.eval("(()=>{const x=document.querySelector('.article-editor-headline__textarea');if(x)x.scrollIntoView({block:'start'});window.scrollBy(0,-90)})()")
            await asyncio.sleep(1)
            await _shot(t, f"{shots}_1.png")
            await t.eval("(()=>{const i=document.querySelector('.ProseMirror img');if(i)i.scrollIntoView({block:'center'})})()")
            await asyncio.sleep(1)
            await _shot(t, f"{shots}_2.png")
            await t.eval(r"(()=>{const h=[...document.querySelectorAll('.ProseMirror h3')].find(h=>/^6\./.test(h.innerText));if(h)h.scrollIntoView({block:'start'})})()")
            await asyncio.sleep(1)
            await _shot(t, f"{shots}_3.png")
        await asyncio.sleep(3)
        check["status"] = await t.eval(r"(document.body.innerText.match(/Draft[^\n]*/)||[''])[0]")
        return check


def commentary(art: "Article", briefing: dict) -> str:
    """The feed post that carries the article (LinkedIn's 'Tell your network...' box)."""
    entries = _sorted_entries(briefing)
    lead = _cap_title(entries[0].get("title", "")) if entries else ""
    more = len(entries) - 1
    tail = f", plus {more} more themes" if more > 0 else ""
    return (f"Today's Housing at Noon, my daily roundup of the housing conversation: {lead}{tail}. "
            f"The daily email arrives at noon; sign up free at {SIGNUP_URL}")


async def _publish(date: str, edit_url: str, text: str) -> dict:
    """Open the saved draft, press the editor's Next, write the feed post, press Publish. Returns the result."""
    from cdp_tab import CdpTab
    async with CdpTab(max_loads=4) as t:
        await t.send("Page.enable")
        await t.goto(edit_url, settle=9, ready="!!document.querySelector('.ProseMirror')")
        await asyncio.sleep(3)
        pt = await t.eval("""(()=>{const b=[...document.querySelectorAll('button')].find(b=>b.innerText.trim()==='Next' && !b.closest('[role=dialog]'));
            if(!b) return null; const r=b.getBoundingClientRect(); return [r.x+r.width/2,r.y+r.height/2]})()""")
        if not pt:
            raise RuntimeError("editor Next button not found")
        await _mouse_click(t, pt[0], pt[1])
        dlg = "[...document.querySelectorAll('[role=dialog]')].find(d=>/Tell your network|Post to Anyone/.test(d.innerText))"
        for _ in range(20):
            await asyncio.sleep(1)
            if await t.eval(f"!!({dlg})"):
                break
        else:
            raise RuntimeError("publish panel did not open")
        ok = await t.eval("(()=>{const d=%s; const e=d.querySelector('.ql-editor'); if(!e) return false; e.focus(); return true})()" % dlg)
        if not ok:
            raise RuntimeError("feed-post text box not found")
        await t.send("Input.insertText", {"text": text})
        await asyncio.sleep(2)
        pt = await t.eval("""(()=>{const d=%s; const b=[...d.querySelectorAll('button')].find(b=>b.innerText.trim()==='Publish');
            if(!b || b.disabled) return null; const r=b.getBoundingClientRect(); return [r.x+r.width/2,r.y+r.height/2]})()""" % dlg)
        if not pt:
            raise RuntimeError("Publish button not ready")
        await _mouse_click(t, pt[0], pt[1])
        url = ""
        for _ in range(40):
            await asyncio.sleep(1.5)
            href = await t.eval("location.href")
            if "/article/edit/" not in href:
                url = href
                break
            if not await t.eval(f"!!({dlg})") and await t.eval("/published|Your newsletter|View/.test(document.body.innerText)"):
                url = href
                break
        return {"published": True, "landing_url": url}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--date", default=None, help="edition date YYYY-MM-DD (default: today, US Eastern)")
    ap.add_argument("--print-html", action="store_true", help="build the article and print it; no browser")
    ap.add_argument("--draft-only", action="store_true", help="create/update the saved, unpublished LinkedIn draft")
    ap.add_argument("--publish", action="store_true",
                    help="rebuild the draft from the SENT edition and publish it to the Home Economics newsletter "
                         "(notifies every subscriber; once per date)")
    ap.add_argument("--force", action="store_true", help="with --publish: allow an edition whose email was not sent")
    ap.add_argument("--shots", default=None, help="screenshot path prefix for --draft-only")
    ap.add_argument("--new", action="store_true", help="ignore a stored draft URL and create a fresh draft")
    a = ap.parse_args(argv)
    import drafts
    date = a.date or drafts.today_et()
    if a.publish:
        return _publish_cli(date, a.force)
    art = build_article(load_briefing(date))
    if a.print_html or not a.draft_only:
        print(art.title, f"\n[{art.n_free} free, {art.n_premium} premium, {len(art.images)} images, cover={art.cover_url}]\n")
        print(art.html)
        return 0
    res = asyncio.run(_draft_only(date, art, a.shots, reuse=not a.new))
    print(json.dumps(res, indent=1))
    return 0


MAX_ATTEMPTS = 3


def _publish_cli(date: str, force: bool) -> int:
    import drafts
    state = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
    if state.get(date, {}).get("published_at"):
        print(f"{date}: already published at {state[date]['published_at']}")
        return 0
    row = drafts.get(date)
    if row is None:
        print(f"{date}: no Noon draft; nothing to publish")
        return 0
    if row["status"] != "sent" and not force:
        print(f"{date}: Noon edition status is {row['status']!r}, not sent; not publishing to LinkedIn")
        return 0
    # at most MAX_ATTEMPTS a day and one alert email, sent only when the step gives up (21 Dec 2026: the first attempt
    # timed out on a file upload and emailed; the retry three minutes later published)
    tries = int(state.get(date, {}).get("attempts", 0))
    if tries >= MAX_ATTEMPTS and not force:
        print(f"{date}: LinkedIn step failed {tries} times today; not retrying without --force")
        return 0
    try:
        briefing = load_briefing(date)
        art = build_article(briefing)
        res = asyncio.run(_draft_only(date, art, None, reuse=True))
        state = json.loads(STATE_PATH.read_text())
        pub = asyncio.run(_publish(date, state[date]["edit_url"], commentary(art, briefing)))
        from datetime import datetime, timezone
        state[date].update({"published_at": datetime.now(timezone.utc).isoformat(), **pub})
        STATE_PATH.write_text(json.dumps(state, indent=1))
        print(json.dumps({"draft": {k: res[k] for k in ("imgs", "links", "status") if k in res}, **state[date]}, indent=1))
        return 0
    except Exception as e:  # noqa: BLE001
        tries += 1
        try:
            from datetime import datetime, timezone
            st = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
            st.setdefault(date, {}).update({"attempts": tries, "failed_at": datetime.now(timezone.utc).isoformat(),
                                            "error": f"{type(e).__name__}: {e}"[:300]})
            STATE_PATH.write_text(json.dumps(st, indent=1))
        except Exception:  # noqa: BLE001
            pass
        print(f"{date}: LinkedIn step failed (attempt {tries} of {MAX_ATTEMPTS}): {type(e).__name__}: {e}")
        if tries >= MAX_ATTEMPTS:
            try:
                import sender
                sender.send_alert(f"LinkedIn issue not published for {date}",
                                  f"The LinkedIn newsletter step failed {tries} times and has stopped trying for today. "
                                  f"Last error: {type(e).__name__}: {e}. The draft may be half-built; nothing was "
                                  f"published unless LinkedIn shows the issue. Log: ~/work/noon/logs/linkedin.log")
            except Exception:  # noqa: BLE001
                pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())
