"""Public web pages of Housing at Noon: the archive, one page per sent edition, one page per theme, with a sign-up
box, share controls and link-preview (Open Graph) tags. Owner, 15 Dec 2026: "all of our editions should go online in
an archive that's searchable by robots and Google"; "make this product more shareable"; "I'm not concerned about
stealing. Let's just roll it out very generously."

  /latest                    newest sent edition (same builder as /e/<date>)
  /archive                   every sent edition, newest first, with its theme titles
  /e/<date>                  one edition
  /e/<date>/<n>-<slug>       one theme
  /sharecard/<date>/<n>.png  1200x630 preview image of a theme (n = 0: the edition)
  /sitemap.xml, /robots.txt
  POST /api/signup           {email, website (honeypot), source} -> the site's own subscribe endpoint

Premium on the web is ONE rule, access(): a premium theme is shown in full when the page was opened through a share
link (?s=<token>), with the premium key from a premium email (?k=), or when NOON_ARCHIVE_PREMIUM=full. Otherwise the
reader sees its title and opening words (the same teaser as the free email). No caps, no expiry.

Only editions with status 'sent' are ever shown. Nothing here writes to the drafts database.
"""
from __future__ import annotations

import hashlib
import html as _h
import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

import paths  # noqa: F401  (sys.path setup)
import auth
import drafts
import render
from delivery import email_lunch as el
from delivery.variants import make_free_variant, scrub_archive_links

logger = logging.getLogger("noon.web")

BASE = el.NOON_WEB_BASE
SITE_SIGNUP_API = os.environ.get("NOON_SIGNUP_API", "https://homeeconomics.us/api/pulse/subscribe")
WALL_URL = "https://homeeconomics.us/noon/upgrade?src=web"   # where a source link goes for a reader without access
STATS_DB = Path(os.environ.get("NOON_WEB_STATS_DB", str(Path.home() / "work" / "noon" / "web_stats.db")))
CARDS_DIR = Path(os.environ.get("NOON_SHARECARDS_DIR", str(Path.home() / "work" / "noon" / "sharecards")))
IMAGES_DIR = Path(os.environ.get("NOON_IMAGES_DIR", str(Path.home() / "work" / "noon" / "images")))
FONT_DIR = Path(os.environ.get("NOON_FONT_DIR", str(Path.home() / ".local/share/fonts")))
INK, BLUE, MUTED, LIGHT, FONT = el.INK, el.BLUE, el.MUTED, el.LIGHT, el.FONT
BODY_TEXT = f"font-family:{FONT}; font-size:17px; line-height:1.6; color:{INK};"
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_BOT_RE = re.compile(r"bot|crawl|spider|slurp|preview|whatsapp|facebookexternalhit|embedly|curl|wget|python|httpx|headless|"
                     r"monitor|pingdom|uptime|lighthouse|scrapy|go-http|okhttp|java/|feedfetcher|bingpreview|telegram|"
                     r"discord|skype|vkshare|pinterest|quora|redditbot|applebot|yandex|semrush|ahrefs|mj12|dotbot", re.I)


def premium_mode() -> str:
    """teaser: premium themes show their opening words. full: every theme of every edition is open.
    full_past (owner, 15 Dec 2026): every edition except the newest sent one is open in full."""
    v = os.environ.get("NOON_ARCHIVE_PREMIUM", "teaser").strip().lower()
    return v if v in ("full", "full_past") else "teaser"


def open_to_all(date: str) -> bool:
    """Is this edition's premium content open to every visitor?"""
    m = premium_mode()
    return m == "full" or (m == "full_past" and sent_dates()[:1] != [str(date)[:10]])


# ── counting and share tokens (a small database of its own) ────────────────

def _stats() -> sqlite3.Connection:
    STATS_DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(str(STATS_DB), timeout=5)
    c.execute("CREATE TABLE IF NOT EXISTS views (ts TEXT, kind TEXT, date TEXT, n INTEGER, src TEXT, share TEXT, full INTEGER)")
    c.execute("CREATE TABLE IF NOT EXISTS signups (ts TEXT, source TEXT, share TEXT, ok INTEGER)")
    c.execute("CREATE TABLE IF NOT EXISTS listens (ts TEXT, date TEXT, ver TEXT, sid TEXT, ev TEXT, pos INTEGER, dur INTEGER)")
    c.execute("CREATE TABLE IF NOT EXISTS share_tokens (token TEXT PRIMARY KEY, user_id TEXT, created TEXT)")
    return c


def is_bot(ua: str | None) -> bool:
    return not ua or bool(_BOT_RE.search(ua))


def log_view(kind: str, date: str, n: int | None, src: str | None, share: str | None, full: bool, ua: str | None) -> None:
    if is_bot(ua):
        return
    try:
        with _stats() as c:
            c.execute("INSERT INTO views VALUES (?,?,?,?,?,?,?)", (drafts.now_iso(), kind, date, n, clean_src(src), share, int(full)))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"view not counted: {e}")


def log_listen(date: str, ver: str, sid: str, ev: str, pos: int, dur: int, ua: str | None) -> None:
    """One event from the listening page (audio.listen_page): play, q25, q50, q75, end or leave."""
    if is_bot(ua) or ev not in ("play", "q25", "q50", "q75", "end", "leave") or ver not in ("full", "free"):
        return
    try:
        with _stats() as c:
            c.execute("INSERT INTO listens VALUES (?,?,?,?,?,?,?)", (drafts.now_iso(), date[:10], ver, sid[:40], ev, max(0, min(int(pos), 20000)), max(0, min(int(dur), 20000))))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"listen event not stored: {e}")


def log_signup(source: str, share: str | None, ok: bool) -> None:
    try:
        with _stats() as c:
            c.execute("INSERT INTO signups VALUES (?,?,?,?)", (drafts.now_iso(), source, share, int(ok)))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"sign-up not counted: {e}")


def share_token_for(user_id: str) -> str:
    """A subscriber's share token (opaque HMAC of the Clerk user id), remembered so a share can be attributed."""
    tok = auth.share_user(user_id)
    with _stats() as c:
        c.execute("INSERT OR IGNORE INTO share_tokens VALUES (?,?,?)", (tok, user_id, drafts.now_iso()))
    return tok


def share_token_ok(tok: str | None) -> bool:
    if not tok or not re.fullmatch(r"[gu][0-9a-f]{12,15}", tok):
        return False
    if tok == auth.share_generic():
        return True
    try:
        with _stats() as c:
            return c.execute("SELECT 1 FROM share_tokens WHERE token = ?", (tok,)).fetchone() is not None
    except Exception:  # noqa: BLE001
        return False


def clean_src(src: str | None) -> str | None:
    return src if src and re.fullmatch(r"[A-Za-z0-9._-]{1,24}", src) else None


# ── editions and themes ─────────────────────────────────────────────────

def sent_dates() -> list[str]:
    with drafts.connect() as conn:
        return [r[0] for r in conn.execute("SELECT date FROM drafts WHERE status = 'sent' ORDER BY date DESC")]


def sent_row(date: str) -> dict | None:
    if not _DATE_RE.match(date or ""):
        return None
    row = drafts.get(date)
    return row if row and row.get("status") == "sent" else None


def themes(draft: dict) -> list[dict]:
    """The edition's themes in order: n (the number printed in the email), title, slug, premium, entry."""
    entries = [e for e in (draft.get("entries") or []) if isinstance(e, dict)]
    entries.sort(key=lambda e: (e.get("rank") is None, e.get("rank", 10**6)))
    premium_ids = {id(w) for w in el._split_entries(entries, "free")[1]}
    out = []
    for i, e in enumerate(entries, start=1):
        n = e.get("rank") if isinstance(e.get("rank"), int) else i
        title = el._cap_title(e.get("title") or "")
        out.append({"n": n, "title": title, "slug": el.theme_slug(title), "premium": id(e) in premium_ids, "entry": e,
                    "path": f"/e/{str(draft.get('date'))[:10]}/{n}-{el.theme_slug(title)}"})
    return out


def access(theme: dict, share_ok: bool, key_ok: bool) -> tuple[bool, bool]:
    """THE premium rule. Returns (full_text, live_links) for one theme and one visitor."""
    opened = share_ok or key_ok or open_to_all(theme["path"].split("/")[2])
    # source links are a premium feature: they work only with the premium key, never through a share link or in the
    # open archive (owner, 15 Dec 2026)
    return (opened or not theme["premium"]), key_ok


def _plain(md: str) -> str:
    t = el._strip_context(el._strip_images(el._QUOTE_RE.sub("", str(md or ""))))
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    return " ".join(re.sub(r"[*_`]+", "", t).split())


_ABBR = {"jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec", "mr", "mrs", "ms", "dr", "st", "vs",
         "no", "inc", "co", "corp", "ltd", "jr", "sr", "gov", "sen", "rep", "u.s", "u.k", "a.m", "p.m", "e.g", "i.e", "approx", "est"}


def first_sentence(md: str, limit: int = 200) -> str:
    """The first real sentence of a theme as plain text (not cut at 'Dec.' or 'U.S.'), at most `limit` characters."""
    t = _plain(md)
    s = t
    for m in re.finditer(r"[.!?][\"\u201d')]?(?=\s+[A-Z\"\u201c(@]|$)", t):
        before = t[:m.start()].rsplit(" ", 1)[-1].lower().lstrip("(\"\u201c")
        if m.end() < 60 or before in _ABBR or len(before) == 1:
            continue
        s = t[:m.end()]
        break
    return s if len(s) <= limit else s[: limit - 1].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"


def first_image(md: str) -> str | None:
    m = re.search(r"!\[[^\]]*\]\((https?://[^)\s]+)", md or "")
    return m.group(1) if m else None


def _free_links(fragment: str, draft: dict) -> str:
    protected, keep = render._protect_own_links(fragment, render._own_post_urls(draft))
    return render._restore_own_links(make_free_variant(protected, wall_url=WALL_URL), keep)


# ── preview images (1200x630) ─────────────────────────────────────────────

def _font(weight: str, size: int):
    from PIL import ImageFont
    return ImageFont.truetype(str(FONT_DIR / f"ABCOracle-{weight}.otf"), size)


def _wrap(draw, text: str, font, width: int) -> list[str]:
    lines, cur = [], ""
    for w in text.split():
        t = (cur + " " + w).strip()
        if draw.textlength(t, font=font) <= width or not cur:
            cur = t
        else:
            lines.append(cur); cur = w
    return lines + ([cur] if cur else [])


def _local_image(url: str) -> Path | None:
    m = re.match(r"https://noon\.homeeconomics\.us/images/(.+?)(?:\?.*)?$", url or "")
    if not m:
        return None
    p = (IMAGES_DIR / m.group(1)).resolve()
    return p if str(p).startswith(str(IMAGES_DIR.resolve())) and p.is_file() else None


def share_card(date: str, title: str, image_url: str | None) -> Path:
    """Preview image for link unfurls: cream background, the title in Oracle, 'Housing at Noon' and the date; when
    the theme has a chart, the chart sits on the right at full height. Cached on disk by content."""
    from PIL import Image, ImageDraw
    CARDS_DIR.mkdir(parents=True, exist_ok=True)
    chart = _local_image(image_url) if image_url else None
    key = hashlib.sha1(f"v4|{date}|{title}|{chart}|{chart.stat().st_mtime if chart else ''}".encode()).hexdigest()[:16]
    out = CARDS_DIR / f"{date}_{key}.png"
    if out.exists():
        return out
    W, H, M = 1200, 630, 64
    img = Image.new("RGB", (W, H), "#F6F7F3"); d = ImageDraw.Draw(img)
    text_w = W - 2 * M
    if chart:
        try:
            ch = Image.open(chart).convert("RGB")
            box_h = H - 2 * 36
            scale = min(box_h / ch.height, 560 / ch.width)
            ch = ch.resize((max(1, int(ch.width * scale)), max(1, int(ch.height * scale))), Image.LANCZOS)
            x = W - 36 - ch.width
            img.paste(ch, (x, (H - ch.height) // 2))
            text_w = x - M - 40
        except Exception as e:  # noqa: BLE001
            logger.warning(f"share card: chart not used ({e})")
    for size in ((52, 46, 42, 38, 34, 30, 27) if text_w < W - 2 * M else (64, 58, 52, 46, 42, 38, 34, 30)):
        f = _font("Bold", size); lines = _wrap(d, title, f, text_w); lh = int(size * 1.14)
        if len(lines) * lh <= H - 2 * M - 110:
            break
    y = M + 70
    small = _font("Medium", 28)
    d.text((M, M), "Housing at Noon", font=small, fill=BLUE)
    for ln in lines:
        d.text((M, y), ln, font=f, fill=INK); y += lh
    d.text((M, H - M - 30), render.date_label(date) + ("" if text_w < W - 2 * M else "  ·  Home Economics"), font=_font("Regular", 24), fill=INK)
    tmp = out.with_suffix(".tmp.png"); img.save(tmp, "PNG", optimize=True); tmp.replace(out)
    return out


def card_for(date: str, n: int) -> Path | None:
    row = sent_row(date)
    if not row and date == drafts.today_et():
        row = drafts.get(date)   # today's edition before the send (share links from test sends)
    if not row:
        return None
    ts = themes(row["json"])
    if n == 0:
        if not ts:
            return None
        first_chart = next((first_image(t["entry"].get("summary")) for t in ts if not t["premium"] and first_image(t["entry"].get("summary"))), None)
        return share_card(date, ts[0]["title"], first_chart)
    t = next((t for t in ts if t["n"] == n), None)
    return share_card(date, t["title"], first_image(t["entry"].get("summary"))) if t else None


# ── page pieces ─────────────────────────────────────────────────────────

CSS = f"""
.nw-wrap {{ max-width:600px; margin:0 auto; padding:0 24px; box-sizing:border-box; font-family:{FONT}; color:{INK}; }}
.nw-box {{ background:{LIGHT}; border-radius:6px; padding:16px 18px; font-size:15px; line-height:1.5; }}
.nw-form {{ display:flex; gap:8px; margin-top:10px; flex-wrap:wrap; }}
.nw-form input[type=email], .nw-form input[type=search] {{ flex:1 1 150px; min-width:0; font:inherit; font-size:16px; padding:10px 12px; border:1px solid {INK};
  border-radius:4px; background:#fff; color:{INK}; }}
.nw-btn {{ font:inherit; font-size:15px; font-weight:600; padding:10px 16px; border:1px solid {INK}; border-radius:4px; background:{INK};
  color:#fff; cursor:pointer; box-shadow:0 2px 0 rgba(0,0,0,.25); transition:transform .05s, background .15s; white-space:nowrap; }}
.nw-btn:hover {{ background:#000; }}
.nw-btn:active {{ transform:translateY(2px); box-shadow:none; }}
.nw-btn.done, .noon-share.done {{ background:{BLUE} !important; border-color:{BLUE} !important; color:#fff !important; }}
.nw-hp {{ position:absolute; left:-9999px; width:1px; height:1px; overflow:hidden; }}
.nw-msg {{ margin-top:8px; font-size:14px; }}
a.noon-share {{ display:inline-block; border:1px solid {INK}; border-radius:4px; padding:4px 12px; color:{INK} !important;
  text-decoration:none !important; font-weight:600 !important; cursor:pointer; box-shadow:0 2px 0 rgba(0,0,0,.18);
  transition:transform .05s, background .15s; background:#fff; }}
a.noon-share:hover {{ background:{LIGHT}; }}
a.noon-share:active {{ transform:translateY(2px); box-shadow:none; }}
.nw-nav {{ font-size:14px; color:{MUTED}; padding:18px 0 6px 0; }}
.nw-nav a, .nw-foot a {{ color:{INK}; }}
.nw-foot {{ font-size:13px; color:{MUTED}; text-align:center; padding:28px 0 40px 0; line-height:1.6; }}
.nw-list a {{ color:{INK}; text-decoration:none; }}
.nw-list a:hover {{ text-decoration:underline; }}
.nw-hit mark {{ background:#FFF1BF; color:inherit; padding:0 1px; border-radius:2px; }}
img {{ max-width:100%; height:auto; }}
"""

JS = """
(function(){
  var TOKEN = %(token)s, SRC = %(source)s, SHARE = %(share)s;
  function shareUrl(href){ var u = href.split('?')[0].split('#')[0]; return TOKEN ? u + '?s=' + TOKEN : u; }
  function flash(el, text){ var old = el.textContent; el.textContent = text; el.classList.add('done');
    setTimeout(function(){ el.textContent = old; el.classList.remove('done'); }, 2200); }
  function copy(text, el){
    function ok(){ flash(el, 'Link copied'); }
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(text).then(ok, fallback); else fallback();
    function fallback(){ var t = document.createElement('textarea'); t.value = text; document.body.appendChild(t); t.select();
      try { document.execCommand('copy'); ok(); } catch (e) { window.prompt('Copy this link', text); } document.body.removeChild(t); }
  }
  function doShare(el){
    var url = shareUrl(el.getAttribute('href')), title = el.getAttribute('data-title') || document.title;
    var phone = /Mobi|Android|iPhone|iPad|iPod/i.test(navigator.userAgent);
    if (navigator.share && phone) navigator.share({title: title, text: title, url: url}).catch(function(){});
    else copy(url, el);
  }
  document.addEventListener('click', function(ev){
    var a = ev.target.closest && ev.target.closest('a.noon-share'); if (!a) return;
    ev.preventDefault(); doShare(a);
  });
  var f = document.getElementById('nw-signup');
  if (f) f.addEventListener('submit', function(ev){
    ev.preventDefault();
    var email = f.querySelector('input[type=email]').value.trim(), btn = f.querySelector('button'), msg = document.getElementById('nw-msg');
    if (!email) return; btn.disabled = true; btn.textContent = 'Signing you up…';
    fetch('/api/signup', {method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({email: email, website: f.querySelector('input[name=website]').value, source: SRC, share: SHARE})})
    .then(function(r){ return r.ok ? r.json() : Promise.reject(r.status); })
    .then(function(){ f.style.display = 'none'; msg.textContent = 'You are on the list. The next edition goes to ' + email + ' at noon Eastern.';
      try { document.cookie = 'noon_sub=1; max-age=31536000; path=/; samesite=lax'; } catch (e) {} })
    .catch(function(){ btn.disabled = false; btn.textContent = 'Sign up free'; msg.textContent = 'That did not work. Please try again in a minute.'; });
  });
})();
"""


def signup_box(lead: str) -> str:
    return (f'<div class="nw-wrap" style="padding-top:20px;"><div class="nw-box">{lead} '
            f'To get Housing at Noon in your inbox every weekday at noon, enter your email.'
            f'<form id="nw-signup" class="nw-form" novalidate>'
            f'<input type="email" name="email" placeholder="your@email.com" aria-label="Email address" autocomplete="email" required>'
            f'<span class="nw-hp" aria-hidden="true"><input type="text" name="website" tabindex="-1" autocomplete="off"></span>'
            f'<button type="submit" class="nw-btn">Sign up free</button></form>'
            f'<div id="nw-msg" class="nw-msg" role="status"></div></div></div>')


def _script(token: str | None, source: str, share: str | None) -> str:
    return "<script>" + JS % {"token": json.dumps(token), "source": json.dumps(source), "share": json.dumps(share)} + "</script>"


def head_tags(title: str, desc: str, canonical: str, image: str, kind: str, noindex: bool, jsonld: dict | None) -> str:
    e = _h.escape
    tags = [f"<title>{e(title)}</title>",
            f'<meta name="description" content="{e(desc, quote=True)}">',
            f'<link rel="canonical" href="{canonical}">',
            f'<meta name="robots" content="{"noindex, follow" if noindex else "index, follow, max-image-preview:large"}">',
            f'<meta property="og:type" content="{kind}">', '<meta property="og:site_name" content="Housing at Noon">',
            f'<meta property="og:title" content="{e(title, quote=True)}">',
            f'<meta property="og:description" content="{e(desc, quote=True)}">',
            f'<meta property="og:url" content="{canonical}">', f'<meta property="og:image" content="{image}">',
            '<meta property="og:image:width" content="1200">', '<meta property="og:image:height" content="630">',
            '<meta name="twitter:card" content="summary_large_image">', '<meta name="twitter:site" content="@AzizSunderji">',
            f'<meta name="twitter:title" content="{e(title, quote=True)}">',
            f'<meta name="twitter:description" content="{e(desc, quote=True)}">', f'<meta name="twitter:image" content="{image}">',
            '<link rel="icon" href="/favicon.ico">', f"<style>{CSS}</style>"]
    if jsonld:
        tags.append('<script type="application/ld+json">' + json.dumps(jsonld, ensure_ascii=False).replace("</", "<\\/") + "</script>")
    return "\n".join(tags)


def _publisher() -> dict:
    return {"@type": "Organization", "name": "Home Economics", "url": "https://homeeconomics.us",
            "logo": {"@type": "ImageObject", "url": "https://noon.homeeconomics.us/images/logo-email-gray.png"}}


def _article_ld(headline: str, desc: str, url: str, image: str, date: str, sent_at: str | None, free: bool) -> dict:
    published = sent_at or f"{date}T12:00:00-05:00"
    return {"@context": "https://schema.org", "@type": "NewsArticle", "headline": headline[:110], "description": desc,
            "url": url, "mainEntityOfPage": url, "image": [image], "datePublished": published, "dateModified": published,
            "author": {"@type": "Person", "name": "Aziz Sunderji", "url": "https://homeeconomics.us"},
            "publisher": _publisher(), "isAccessibleForFree": free, "articleSection": "Housing"}


def _foot(prev_date: str | None = None, next_date: str | None = None) -> str:
    nav = []
    if prev_date:
        nav.append(f'<a href="/e/{prev_date}" target="_self">&larr; {render.date_label(prev_date)}</a>')
    nav.append('<a href="/archive" target="_self">All editions</a>')
    if next_date:
        nav.append(f'<a href="/e/{next_date}" target="_self">{render.date_label(next_date)} &rarr;</a>')
    return (f'<div class="nw-wrap"><div class="nw-foot">{" &nbsp;&middot;&nbsp; ".join(nav)}<br>'
            f'Housing at Noon is a daily brief on the U.S. housing market by Aziz Sunderji, published by '
            f'<a href="https://homeeconomics.us" target="_blank">Home Economics</a>.</div></div>')


def _neighbours(date: str) -> tuple[str | None, str | None]:
    ds = sent_dates()
    if date not in ds:
        return None, None
    i = ds.index(date)
    return (ds[i + 1] if i + 1 < len(ds) else None), (ds[i - 1] if i > 0 else None)


def _lead_for(date: str, latest: bool) -> str:
    if date == drafts.today_et():
        return "Here is today&rsquo;s edition."
    if latest:
        return f"Here is the latest edition, from {render.date_label(date)}."
    return f"This is the edition of {render.date_label(date)}."


# ── pages ───────────────────────────────────────────────────────────────

_cache: dict = {}
_cache_lock = threading.Lock()


def _cached(key, build, ttl: int = 600):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < ttl:
            return hit[1]
    val = build()
    with _cache_lock:
        if len(_cache) > 400:
            _cache.clear()
        _cache[key] = (now, val)
    return val


def edition_page(row: dict, *, latest: bool, key_ok: bool, share_tok: str | None, src: str | None, subscriber: bool) -> str:
    draft, date = row["json"], row["date"]
    is_newest = latest or (sent_dates()[:1] == [date])
    opened = key_ok or open_to_all(date)

    def build() -> str:
        d = dict(render.with_pipeline_links(draft), _web_share=True, _web_no_banner=True)
        if not is_newest:
            d["_web_no_frontpages"] = True
        if opened:
            d["_web_key"] = auth.web_token() if key_ok else None
            page, _t, _n = el.render_lunch_html(d, tier="premium")
            page = scrub_archive_links(page)
            return page if key_ok else _free_links(page, draft)
        raw, _t, _n = el.render_lunch_html(d, tier="social")
        return _free_links(scrub_archive_links(raw), draft)

    page = _cached(("edition", date, row.get("updated_at"), opened, key_ok, is_newest, datetime.utcnow().strftime("%Y%m%d%H")), build)
    ts = themes(draft)
    top = ts[0]["title"] if ts else "Housing at Noon"
    title = f"{top} | Housing at Noon, {render.date_label(date)}"
    intro = _plain(draft.get("intro") if isinstance(draft.get("intro"), str) else "") or "; ".join(t["title"] for t in ts[:4])
    desc = intro if len(intro) <= 300 else intro[:299].rsplit(" ", 1)[0] + "…"
    canonical = f"{BASE}/e/{date}"
    image = f"{BASE}/sharecard/{date}/0.png"
    ld = _article_ld(f"Housing at Noon: {top}", desc, canonical, image, date, row.get("sent_at"), free=True)
    ld["hasPart"] = [{"@type": "NewsArticle", "headline": t["title"][:110], "url": BASE + t["path"],
                      "isAccessibleForFree": not t["premium"]} for t in ts]
    head = head_tags(title, desc, canonical, image, "article", noindex=key_ok, jsonld=ld)
    page = re.sub(r"<title>.*?</title>", lambda m: head, page, count=1, flags=re.S)
    page = page.replace("<head>", '<head>\n<base target="_blank">', 1)
    top_html = "" if (subscriber or key_ok) else signup_box(_lead_for(date, latest))
    top_html += ('<div class="nw-wrap"><div class="nw-nav"><a href="/archive" target="_self">All editions</a></div></div>')
    page = re.sub(r"(<body[^>]*>)", lambda m: m.group(1) + top_html, page, count=1)
    prev_d, next_d = _neighbours(date)
    source = "-".join(x for x in (clean_src(src), "web-latest" if latest else "web-archive") if x)
    tok = share_tok if share_token_ok(share_tok) else auth.share_generic()
    tail = _foot(prev_d, next_d) + _script(tok, source, share_tok if share_token_ok(share_tok) else None)
    i = page.lower().rfind("</body>")
    return page[:i] + tail + page[i:] if i != -1 else page + tail


def theme_page(row: dict, theme: dict, *, share_tok: str | None, key_ok: bool, share_mode: bool, src: str | None,
               subscriber: bool) -> str:
    draft, date, e = row["json"], row["date"], theme["entry"]
    s_ok = share_token_ok(share_tok)
    full, live = access(theme, s_ok, key_ok)
    summary = el._fix_sentence_starts((e.get("summary") or "").strip())
    title, url = theme["title"], BASE + theme["path"]
    desc = first_sentence(summary)
    image = f"{BASE}/sharecard/{date}/{theme['n']}.png"
    page_title = f"{title} | Housing at Noon"
    ld = _article_ld(title, desc, url, image, date, row.get("sent_at"), free=not theme["premium"])
    head = head_tags(page_title, desc, url, image, "article", noindex=bool(share_tok or key_ok or share_mode), jsonld=ld)
    premium_tag = el.PREMIUM_LABEL.format(font=FONT, muted=MUTED) if theme["premium"] else ""
    tok = share_tok if s_ok else (auth.share_generic() if full else None)

    if full:
        with el.rewrites_for(render.with_pipeline_links(draft)):
            body = el._entry_body(summary, BODY_TEXT)
        pills = el._entry_pills(e)
        if pills:
            body += f'<div style="margin:10px 0 0 0; line-height:24px;">{"".join(el._pill(p) for p in pills)}</div>'
        body = scrub_archive_links(body)
        if not live:
            body = _free_links(body, draft)
        body += (f'<div style="margin:18px 0 0 0; font-size:14px;"><a href="{url}" class="noon-share" '
                 f'data-title="{_h.escape(title, quote=True)}" target="_self">Share</a></div>')
    else:
        body = (f'<div style="{BODY_TEXT}">{_h.escape(el._locked_teaser(e.get("summary") or "", end_after=e.get("teaser_end")))}&nbsp; '
                f'<span style="white-space:nowrap;">{el._link("Upgrade to read →", el.UPGRADE_URL, weight="600")}</span></div>'
                f'<div style="{BODY_TEXT} font-size:15px; color:{MUTED}; margin-top:12px;">This theme is in the premium edition. '
                f'The free edition arrives by email every weekday at noon.</div>')

    top = ""
    if share_mode and full:
        shown = url + (f"?s={tok}" if tok else "")
        top += (f'<div class="nw-wrap" style="padding-top:20px;"><div class="nw-box"><b>Share this theme.</b> '
                f'Send this link by text, WhatsApp, Slack or email. It opens the whole theme, with its chart, for anyone.'
                f'<div class="nw-form"><input type="text" readonly value="{_h.escape(shown, quote=True)}" '
                f'onclick="this.select()" style="flex:1 1 220px; min-width:0; font:inherit; font-size:14px; padding:10px 12px; '
                f'border:1px solid {INK}; border-radius:4px; background:#fff; color:{INK};">'
                f'<a href="{url}" class="noon-share nw-btn" data-title="{_h.escape(title, quote=True)}" target="_self" '
                f'style="background:{INK}; color:#fff !important; padding:10px 16px;">Share or copy link</a></div></div></div>')
    elif s_ok:
        top += (f'<div class="nw-wrap" style="padding-top:20px;"><div style="font-size:14px; color:{MUTED};">'
                f'Shared with you by a Housing at Noon reader.</div></div>')
    if not (subscriber or key_ok or share_mode):
        top += signup_box("This is one theme from Housing at Noon, a daily brief on the U.S. housing market.")

    others = "".join(
        f'<div style="{BODY_TEXT} font-size:16px; margin:0 0 8px 0;"><span style="color:{BLUE}; font-weight:700;">{t["n"]}</span>&nbsp;&nbsp;'
        f'<a href="{t["path"]}" target="_self">{_h.escape(t["title"])}</a>'
        f'{el.PREMIUM_LABEL.format(font=FONT, muted=MUTED) if t["premium"] else ""}</div>'
        for t in themes(draft) if t["n"] != theme["n"])
    source = "-".join(x for x in (clean_src(src) or ("share" if s_ok else None), "web-theme") if x)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
{head}
<base target="_blank">
</head>
<body style="margin:0; padding:0; background-color:#FFFFFF;">
{top}
<div class="nw-wrap" style="padding-top:26px; {BODY_TEXT}">
<a href="/e/{date}" target="_self"><img src="{el.LOGO_URL}" alt="Home Economics" width="{el.LOGO_WIDTH}" style="display:block; width:{el.LOGO_WIDTH}px; height:auto; margin:0 0 14px 0;"></a>
<div style="font-size:15px; color:{MUTED}; margin:0 0 22px 0;"><a href="/e/{date}" target="_self" style="color:{INK}; font-weight:700; text-decoration:none;">Housing at Noon</a> &nbsp;&middot;&nbsp; {render.date_label(date)}</div>
<h1 style="font-family:{FONT}; font-size:26px; line-height:1.25; font-weight:700; color:{INK}; margin:0 0 {el.ENTRY_TITLE_GAP + 4}px 0;">{_h.escape(title)}{premium_tag}</h1>
{body}
<div style="height:44px;"></div>
<div style="font-family:{FONT}; font-size:19px; font-weight:700; margin:0 0 14px 0;">Also in this edition</div>
<div class="nw-list">{others}</div>
<div style="margin:18px 0 0 0; font-size:15px;"><a href="/e/{date}" target="_self" style="color:{INK};">Read the whole edition</a></div>
</div>
{_foot()}
{_script(tok, source, share_tok if s_ok else None)}
</body>
</html>"""


# ── archive search (owner, 22 Dec 2026: "I want the archive of Housing at Noon to be searchable") ──────────

SEARCH_MAX_RESULTS = 60


def _search_index() -> list[dict]:
    """One row per theme of every sent edition: what a visitor WITHOUT the premium key may read of it (the full text,
    or only the teaser where access() locks the theme), so a search never shows premium text the pages do not."""
    def build() -> list[dict]:
        rows = []
        for date in sent_dates():
            row = drafts.get(date)
            if not row:
                continue
            for t in themes(row["json"]):
                e = t["entry"]
                full, _ = access(t, False, False)
                text = _plain(e.get("summary")) if full else el._locked_teaser(e.get("summary") or "", end_after=e.get("teaser_end"))
                rows.append({"date": date, "title": t["title"], "path": t["path"], "premium": t["premium"], "locked": not full,
                             "text": text, "low_title": t["title"].lower(), "low_text": text.lower()})
        return rows
    return _cached(("search-index", tuple(sent_dates()[:1]), premium_mode(), datetime.utcnow().strftime("%Y%m%d%H")), build)


def _search_terms(q: str) -> list[str]:
    """Words, and "quoted phrases" kept whole; lower case; at most 8 terms."""
    terms = [a or b for a, b in re.findall(r'"([^"]+)"|(\S+)', (q or "").lower().replace("\u201c", '"').replace("\u201d", '"'))]
    return [t.strip(" ,;:.?!()") for t in terms if len(t.strip(" ,;:.?!()")) >= 2][:8]


def search(q: str) -> tuple[list[dict], int]:
    """Themes that contain every term (in the title or the text). Title matches first, then newest first.
    Returns (the first SEARCH_MAX_RESULTS rows, the total)."""
    terms = _search_terms(q)
    if not terms:
        return [], 0
    hits = []
    for r in _search_index():
        if all(t in r["low_title"] or t in r["low_text"] for t in terms):
            hits.append((0 if all(t in r["low_title"] for t in terms) else 1, r))
    hits.sort(key=lambda h: h[0])                      # stable: the index is already newest first
    return [r for _, r in hits[:SEARCH_MAX_RESULTS]], len(hits)


def _mark(text: str, terms: list[str]) -> str:
    """HTML-escaped text with every search term wrapped in <mark>."""
    if not terms:
        return _h.escape(text)
    pat = re.compile("|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True)), re.I)
    out, last = [], 0
    for m in pat.finditer(text):
        out.append(_h.escape(text[last:m.start()])); out.append(f"<mark>{_h.escape(m.group(0))}</mark>"); last = m.end()
    out.append(_h.escape(text[last:]))
    return "".join(out)


def _snippet(row: dict, terms: list[str], width: int = 210) -> str:
    """About `width` characters of the theme's text around the first term found in it, cut at word ends."""
    text, low = row["text"], row["low_text"]
    pos = min([low.find(t) for t in terms if t in low] or [0])
    start = max(0, pos - width // 3)
    if start:
        start = text.find(" ", start) + 1
    end = min(len(text), start + width)
    if end < len(text):
        end = text.rfind(" ", start, end)
    return ("\u2026 " if start else "") + text[start:end].rstrip(" ,;:") + (" \u2026" if end < len(text) else "")


def _search_form(q: str) -> str:
    return (f'<form class="nw-form" method="get" action="/archive" role="search" style="margin:0 0 30px 0;">'
            f'<input type="search" name="q" value="{_h.escape(q or "", quote=True)}" placeholder="Search every edition" '
            f'aria-label="Search every edition" maxlength="100">'
            f'<button type="submit" class="nw-btn">Search</button></form>')


def _search_results(q: str) -> str:
    terms = _search_terms(q)
    rows, total = search(q)
    shown = _h.escape(q.strip())
    if not terms:
        return f'<div style="font-size:16px; margin:0 0 34px 0;">Type a word of at least two letters to search.</div>'
    if not rows:
        return (f'<div style="font-size:16px; line-height:1.5; margin:0 0 34px 0;">No theme contains \u201c{shown}\u201d. '
                f'<a href="/archive" style="text-decoration:underline;">Show all editions</a></div>')
    count = (f'{total} theme{"s" if total != 1 else ""} contain{"" if total != 1 else "s"} \u201c{shown}\u201d'
             + (f'; the first {len(rows)} are shown' if total > len(rows) else '') + '.')
    out = [f'<div style="font-size:15px; color:{MUTED}; margin:0 0 24px 0;">{count} '
           f'<a href="/archive" style="color:{INK}; text-decoration:underline;">Show all editions</a></div>']
    for r in rows:
        out.append(f'<div class="nw-hit" style="margin:0 0 24px 0;">'
                   f'<div style="font-size:17px; line-height:1.35; font-weight:600;"><a href="{r["path"]}">{_mark(r["title"], terms)}</a>'
                   f'{el.PREMIUM_LABEL.format(font=FONT, muted=MUTED) if r["premium"] else ""}</div>'
                   f'<div style="font-size:13px; color:{MUTED}; margin:2px 0 4px 0;">{render.date_label(r["date"])}</div>'
                   f'<div style="font-size:15px; line-height:1.5;">{_mark(_snippet(r, terms), terms)}</div></div>')
    return "".join(out)


def archive_page(src: str | None, subscriber: bool, q: str | None = None) -> str:
    q = " ".join((q or "").split())[:100]
    def build() -> str:
        blocks = []
        for date in sent_dates():
            row = drafts.get(date)
            if not row:
                continue
            items = "".join(
                f'<div style="font-size:16px; line-height:1.45; margin:0 0 6px 0;"><a href="{t["path"]}">{_h.escape(t["title"])}</a>'
                f'{el.PREMIUM_LABEL.format(font=FONT, muted=MUTED) if t["premium"] else ""}</div>' for t in themes(row["json"]))
            blocks.append(f'<div style="margin:0 0 34px 0;"><h2 style="font-size:19px; line-height:1.3; margin:0 0 10px 0;">'
                          f'<a href="/e/{date}">{render.date_label(date)}</a></h2>{items}</div>')
        return "".join(blocks)

    listing = _search_results(q) if q else _cached(("archive", tuple(sent_dates()[:1]), datetime.utcnow().strftime("%Y%m%d%H")), build)
    desc = "Every edition of Housing at Noon, the daily brief on the U.S. housing market by Aziz Sunderji of Home Economics."
    head = head_tags("Housing at Noon: all editions", desc, f"{BASE}/archive", f"{BASE}/sharecard/{(sent_dates() or ['0'])[0]}/0.png",
                     "website", noindex=bool(q), jsonld={"@context": "https://schema.org", "@type": "CollectionPage",
                                                       "name": "Housing at Noon: all editions", "url": f"{BASE}/archive", "publisher": _publisher()})
    top = "" if subscriber else signup_box("Housing at Noon is a daily brief on the U.S. housing market by Aziz Sunderji.")
    source = "-".join(x for x in (clean_src(src), "web-archive") if x)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
{head}
</head>
<body style="margin:0; padding:0; background-color:#FFFFFF;">
{top}
<div class="nw-wrap nw-list" style="padding-top:26px;">
<img src="{el.LOGO_URL}" alt="Home Economics" width="{el.LOGO_WIDTH}" style="display:block; width:{el.LOGO_WIDTH}px; height:auto; margin:0 0 14px 0;">
<h1 style="font-size:32px; line-height:1.1; letter-spacing:-0.5px; margin:0 0 6px 0;">Housing at Noon</h1>
<div style="font-size:15px; color:{MUTED}; margin:0 0 18px 0;">All editions, newest first. <a href="/latest" style="color:{INK}; text-decoration:underline;">Read the latest</a></div>
{_search_form(q)}
{listing}
</div>
{_foot()}
{_script(None, source, None)}
</body>
</html>"""


def sitemap_xml() -> str:
    urls = [(f"{BASE}/archive", (sent_dates() or [""])[0])]
    for date in sent_dates():
        row = drafts.get(date)
        if not row:
            continue
        urls.append((f"{BASE}/e/{date}", date))
        urls += [(BASE + t["path"], date) for t in themes(row["json"])]
    body = "".join(f"<url><loc>{_h.escape(u)}</loc>" + (f"<lastmod>{d}</lastmod>" if d else "") + "</url>\n" for u, d in urls)
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{body}</urlset>\n'


ROBOTS = f"""User-agent: *
Allow: /latest
Allow: /archive
Allow: /e/
Allow: /images/
Allow: /sharecard/
Disallow: /api/
Disallow: /cards
Disallow: /preview/
Disallow: /pdf/
Disallow: /private/
Disallow: /feeds/
Disallow: /login
Disallow: /logout
Disallow: /magic
Disallow: /sources
Disallow: /hooks/
Disallow: /latest-premium.pdf
Disallow: /$

Sitemap: {BASE}/sitemap.xml
"""


# ── sign-up ─────────────────────────────────────────────────────────────

_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")
_hits: dict[str, list[float]] = {}


def signup(email: str, website: str, source: str | None, share: str | None, ip: str) -> tuple[int, dict]:
    """Hand a new address to the site's own subscribe endpoint (find-or-create the Clerk user, mark subscribed,
    send the welcome edition): exactly where a sign-up on homeeconomics.us/noon lands."""
    import httpx
    if website:                                    # honeypot: pretend it worked
        return 200, {"ok": True}
    email = (email or "").strip().lower()
    if not _EMAIL_RE.match(email) or len(email) > 254:
        return 400, {"error": "Invalid email"}
    now = time.time()
    recent = [t for t in _hits.get(ip, []) if now - t < 60] + [now]
    _hits[ip] = recent
    if len(_hits) > 5000:
        _hits.clear()
    if len(recent) > 5:
        return 429, {"error": "Too many requests"}
    source = source if source and re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", source) else "web"
    share = share if share_token_ok(share) else None
    try:
        r = httpx.post(SITE_SIGNUP_API, json={"email": email, "website": "", "source": source}, timeout=25,
                       headers={"User-Agent": "noon-web-signup/1"})
        ok = r.status_code == 200
    except Exception as e:  # noqa: BLE001
        logger.warning(f"sign-up call failed: {e}")
        ok = False
    log_signup(source, share, ok)
    return (200, {"ok": True}) if ok else (502, {"error": "Could not subscribe right now. Please try again."})
