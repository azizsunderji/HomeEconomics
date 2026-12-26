"""Housing at Noon — email renderer (v4b briefing dict -> HTML).

Replaces the "Pulse"-era template in delivery/email_briefing.py for the
daily brief now called "Housing at Noon". Renders
from `briefing["entries"]` (the canonical ranked list produced by
v4b_runner) rather than the `conversation_themes` back-mapping.

Design rules (owner's brief, 2026-09):
  * White background everywhere. Body text #3D3733, links #0BB4FF.
  * No dark horizontal rules, no bordered boxes. Sections separate by
    whitespace. The only permitted separator colour is #F6F7F3 at 1px.
  * Masthead: Home Economics logo (LOGO_URL, ~140px, left-aligned) above
    the "Housing at Noon" text title, then the date. A wordmark image can
    replace the text title later via WORDMARK_URL. No small-caps kicker.
  * "Today's Themes": one synthesis paragraph at the top (never bullets),
    under its own section heading.
  * Numbered entries: title, summary with markdown links, one line of
    light source pills. No heat badges, no "Triggered by", no topic tags.
  * Compact four-up front-pages row with one sentence-cased headline each.
  * Free / premium tiering (see FREE_ENTRY_COUNT, UPGRADE_URL). In the
    free edition the gap between the withheld block and "On the Front
    Pages" is twice the standard section gap (WALL_GAP).
  * Every top-level section is separated by SECTION_GAP pixels.
  * Paper of the Day; then "From Home Economics" as a top-level heading
    with three subsections: Recent Publications (Substack feed), Tools
    (Pro Map, list-shaped so more can be added), and Home Economics in
    the News (press mentions; omitted entirely when there are none).
  * Footer is one light line. No cost line, no URL-audit strip, no logs link.
  * Unsubscribe block is appended by v4b_runner._lunch_footer at send
    time — not here.

Typography: the brand's Oracle typeface cannot be embedded in email (no
reliable @font-face support in Gmail / Outlook), so the template uses the
system font stack. Inline styles throughout; a single <style> block carries
only the mobile media query.

Public entry point:
    render_lunch_html(briefing, tier="premium") -> (html, top_entry_title, entry_count)
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import re
from urllib.parse import urlsplit
import subprocess
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

# Reuse the pieces of the old template that work: markdown-link rendering,
# HTML escaping, and the front-pages sidecar loader (same URLs / paths).
from delivery.email_briefing import _esc, _md_links, _load_front_pages_json

logger = logging.getLogger(__name__)

# ── Constants ───────────────────────────────────────────────────────────

TITLE = "Housing at Noon"
PUBLISHER = "Home Economics"

# Masthead logo: black PNG on transparent, ~14 KB, deployed 2026-09-02
# (HEAD -> 200, image/png, 14,596 bytes). Rendered ~140px wide, top-left.
LOGO_URL = "https://noon.homeeconomics.us/images/logo-email-gray.png"  # #8A8580 gray version of homeeconomics.us/logo-email.png (owner, 21 Oct 2026: match the date line)
LOGO_WIDTH = 100
# "Read on the web" (masthead, top right). Always the latest edition; the
# premium email appends ?k=<key> (briefing["_web_key"], set by the editor)
# so the page shows the premium edition. Own domain, so the free variant's
# link wall leaves it alone.
WEB_URL = "https://noon.homeeconomics.us/latest"

# Wordmark slot. When a "Housing at Noon" wordmark graphic exists, set this to
# its URL and the masthead renders it as an <img> (WORDMARK_WIDTH px wide,
# alt=TITLE) in place of the <h1> text title. Leave empty for the text title.
WORDMARK_URL = ""
WORDMARK_WIDTH = 320

# Vertical rhythm. SECTION_GAP separates every top-level section (was a
# mix of 26/34/36px; raised ~50% and made uniform). WALL_GAP is the larger
# gap between the free edition's "N more in the premium edition" block and
# "On the Front Pages".
SECTION_GAP = 54
# Standfirst (summary paragraph) type. Same family as the body by default;
# set STANDFIRST_FONT to 'Georgia, "Times New Roman", serif' for the
# magazine-style serif deck.
STANDFIRST_SIZE = 20
STANDFIRST_FONT = "Georgia, 'Times New Roman', Times, serif"  # single quotes: it sits inside a double-quoted style attribute
WALL_GAP = 72  # gap between the free-tier withheld box and On the Front Pages
# Gap between a subsection heading block and the next subsection inside
# "From Home Economics".
SUBSECTION_GAP = 28

# Free tier: when no entry carries a `tier` key, the top FREE_ENTRY_COUNT
# entries by rank are shown in the free edition and the rest are listed
# by title only under "N more in the premium edition".
FREE_ENTRY_COUNT = 5

# Upgrade page. The path still says /pulse/ and will be renamed later;
# keep every reference to it going through this constant.
MANAGE_URL = "https://homeeconomics.us/noon"  # "Manage your subscription" button (Stripe customer portal) lives on the sign-up page
UPGRADE_URL = "https://homeeconomics.us/noon/premium"  # the deliberate upgrade page; walled links go to /noon/upgrade (variants.py)

# Sign-up page, used by the "social" tier (the public PDF posted on social
# media). That edition addresses someone who has never subscribed: same
# entries and withheld list as the free tier, but the two boxes ask the
# reader to sign up for the free email rather than to upgrade.
SIGNUP_URL = "https://homeeconomics.us/noon?src=pdf"
# Header link beside "Read on the web" in every edition, for readers who were forwarded the
# email (owner, 21 Oct 2026). src=forward separates these sign-ups in the portal's source field.
FORWARD_SIGNUP_URL = "https://homeeconomics.us/noon?src=forward"

# Pro Map page. HEAD-checked 2026-09-02: /promap -> 200; /pro-map, /tools,
# /pro, /map -> 404 on homeeconomics.us.
PRO_MAP_URL = "https://homeeconomics.us/promap"

# Home Economics publications feed. Resolved 2026-09-02:
#   https://home-economics.substack.com/feed  302-> https://homeeconomics.substack.com/feed
#   https://www.home-economics.us/feed        301-> https://home-economics.us/feed/ (WordPress; stale, last post Dec 2025)
# The Substack feed is the one that lists current posts.
HE_FEED_URL = "https://homeeconomics.substack.com/feed"
HE_FEED_TIMEOUT = 10
HE_FEED_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 NewsAtNoon/1.0")
HE_PUBLICATIONS_COUNT = 5
# pulse/scripts/delivery/he_publications.json (tracked, so GitHub Actions has it when Substack blocks the fetch)
# Live cache: written on every successful fetch; gitignored (pulse/data/).
HE_PUBLICATIONS_LIVE_CACHE = (
    Path(__file__).resolve().parent.parent.parent / "data" / "he_publications.json"
)
# Tracked snapshot: read-only fallback shipped in the repo (refresh with
# scripts/refresh_he_publications.py); never written at render time.
HE_PUBLICATIONS_CACHE = (
    Path(__file__).resolve().parent / "he_publications.json"
)

# Palette (only these background colours may appear in the rendered HTML).
WHITE = "#FFFFFF"
LIGHT = "#F6F7F3"
INK = "#3D3733"
BLUE = "#0BB4FF"
MUTED = "#888888"

FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"

# ── Source pill canonical casing ────────────────────────────────────────
# Keyed by lowercase name. Feed names in the pipeline arrive in many
# casings and with section suffixes ("WSJ Tech", "FT Front Page",
# "Fortune | FORTUNE", "Calculatedrisk", "slowboring.com"); this map plus
# _canonical_source() collapses them to one display name each.
SOURCE_CANON = {
    "ft": "FT",
    "financial times": "FT",
    "wsj": "WSJ",
    "wall street journal": "WSJ",
    "the wall street journal": "WSJ",
    "nyt": "NYT",
    "new york times": "NYT",
    "the new york times": "NYT",
    "cnbc": "CNBC",
    "costar": "CoStar",
    "housingwire": "HousingWire",
    "housing wire": "HousingWire",
    "la times": "LA Times",
    "los angeles times": "LA Times",
    "latimes": "LA Times",
    "bloomberg": "Bloomberg",
    "calculated risk": "Calculated Risk",
    "calculatedrisk": "Calculated Risk",
    "slow boring": "Slow Boring",
    "slowboring": "Slow Boring",
    "fortune": "Fortune",
    "reuters": "Reuters",
    "axios": "Axios",
    "politico": "Politico",
    "the atlantic": "The Atlantic",
    "atlantic": "The Atlantic",
    "substack": "Substack",
    "twitter": "X",
    "x": "X",
    "twitter/x": "X",
    "bluesky": "Bluesky",
    "linkedin": "LinkedIn",
    "hacker news": "Hacker News",
    "hackernews": "Hacker News",
    "hn": "Hacker News",
    "reddit": "Reddit",
    "resiclub": "ResiClub",
    "the overshoot": "The Overshoot",
    "theovershoot": "The Overshoot",
    "u.s. census bureau": "Census Bureau",
    "census bureau": "Census Bureau",
    "city journal": "City Journal",
    "washington post": "Washington Post",
    "the washington post": "Washington Post",
}

# Platform keys from entry["sources"] (collector type -> pill label).
# "rss" is omitted: the named outlets in news_outlets already cover it.
PLATFORM_PILL = {
    "twitter": "X",
    "bluesky": "Bluesky",
    "linkedin": "LinkedIn",
    "substack": "Substack",
    "hackernews": "Hacker News",
    "reddit": "Reddit",
    "gmail": "Newsletter",
}


def _canonical_source(name: str) -> str:
    """Map a raw feed/outlet name to its canonical display casing.

    Order of attempts: exact lowercase match; strip an "Alert: " prefix;
    take the outlet half of "Author - Outlet" / "Outlet | OUTLET"; drop a
    bare domain suffix; then a leading-token match ("WSJ Tech" -> WSJ).
    Default preserves the given casing (never .title()).
    """
    raw = (name or "").strip()
    if not raw:
        return ""
    low = raw.lower()
    if low in SOURCE_CANON:
        return SOURCE_CANON[low]
    if low.startswith("alert:"):
        low = low[len("alert:"):].strip()
        raw = raw[len("alert:"):].strip()
    if " - " in low:                      # "Matthew Yglesias - Slow Boring"
        low = low.rsplit(" - ", 1)[1].strip()
        raw = raw.rsplit(" - ", 1)[1].strip()
    if " | " in low:                      # "Fortune | FORTUNE"
        low = low.split(" | ", 1)[0].strip()
        raw = raw.split(" | ", 1)[0].strip()
    low_nodomain = re.sub(r"\.(com|co|org|net|us|io)$", "", low)
    if low_nodomain in SOURCE_CANON:
        return SOURCE_CANON[low_nodomain]
    # "Alert: Rebecca Picciotto Wsj" -> last token; "WSJ Tech" -> first token
    tokens = low_nodomain.split()
    if tokens:
        if tokens[0] in SOURCE_CANON and tokens[0] not in ("the", "x"):
            return SOURCE_CANON[tokens[0]]
        if tokens[-1] in SOURCE_CANON and tokens[-1] not in ("the", "x"):
            return SOURCE_CANON[tokens[-1]]
    return raw


_SOURCE_NAMES_PATH = Path(__file__).resolve().parent / "source_names.json"


def _load_source_names() -> dict:
    try:
        return json.loads(_SOURCE_NAMES_PATH.read_text())
    except Exception:
        return {}


_SOURCE_NAMES = _load_source_names()


def _host_of(url: str) -> str:
    try:
        host = urlsplit(url).hostname or ""
    except Exception:
        return ""
    return host.lower().removeprefix("www.").removeprefix("amp.")


def _source_name_for_host(host: str) -> str:
    """Display name for a cited host: exact host map -> parent-domain map
    -> special families (senate.gov / house.gov / substack.com / archive.ph
    is skipped) -> title-cased second-level domain as a last resort."""
    if not host:
        return ""
    names = _SOURCE_NAMES
    if host in names:
        return names[host]
    parts = host.split(".")
    for i in range(1, len(parts) - 1):
        parent = ".".join(parts[i:])
        if parent in names:
            return names[parent]
    if host.endswith(".senate.gov"):
        return names.get(host, "U.S. Senate")
    if host.endswith(".house.gov"):
        return names.get(host, "U.S. House")
    if host.endswith(".substack.com"):
        return names.get(host, parts[0].replace("-", " ").title())
    if host in ("archive.ph", "archive.org", "web.archive.org", "t.co"):
        return ""
    label = parts[-2] if len(parts) >= 2 else parts[0]
    return _canonical_source(label.replace("-", " ").title())


# Markdown link URL, tolerating an optional title: [text](url) or
# [text](url "free"). The title "free" flags a link that stays live in the
# free edition (see email_briefing._md_links / variants.make_free_variant);
# it must ride along with the URL through every markdown-level pass here.
_MD_TITLE = r"""(?:\s+(?:"[^"]*"|'[^']*'))?\s*"""
_MD_URL_RE = re.compile(rf"\]\((https?://[^)\s]+){_MD_TITLE}\)")
_DATA_FREE_RE = re.compile(r"""\bdata-free\s*=\s*["']1["']""", re.IGNORECASE)


_OWN_PILL_HOSTS = {"homeeconomics.substack.com", "home-economics.us", "homeeconomics.us", "noon.homeeconomics.us", "thepromap.com"}

# ── Inline images ──────────────────────────────────────────────────────
# The editor drops a chart into a summary, the standfirst or the paper summary as
# a markdown image on a line of its own: ![caption](https://noon.homeeconomics.us/images/…).
# Image lines are split out BEFORE any link processing (anchor narrowing, platform
# naming, the free-tier wall, source pills) and rendered as a block: the image at
# the column width, the caption beneath in 13px ink at 70%. No rules, no borders.
# Anywhere in the text, not only on a line of its own: the editor can leave an image
# glued to the sentence before it, and a link pass must never see it (2026-09-08).
# Caption links (owner, 4 Nov 2026): the caption may hold markdown links, one level
# deep: ![Rents, from [Apartment List](https://…) data](https://…/x.png). A lone "["
# is still allowed so captions that matched before still match.
_CAP_ALT = r"(?:[^\[\]\n]|\[[^\]\n]*\]\([^)\n]*\)|\[)*"
_MD_IMAGE_RE = re.compile(rf"[ \t]*!\[({_CAP_ALT})\]\((https?://[^\s)]+)\)[ \t]*")
_CAP_LINK_RE = re.compile(r"""\[([^\]\n]*)\]\(([^)\s]+)(?:\s+(?:"([^"]*)"|'([^']*)'))?\s*\)""")
IMAGE_GAP = 16  # px between an image block and the text around it (standfirst, paper)


def _strip_images(text: str) -> str:
    """The text without its image lines (for pills, counts, anything link-related)."""
    return _MD_IMAGE_RE.sub("", str(text or ""))


def _split_images(text: str) -> list[tuple]:
    """[("text", markdown) | ("image", caption, url)] in document order; text
    segments are stripped, empty ones dropped."""
    text = str(text or "")
    out: list[tuple] = []
    pos = 0
    for m in _MD_IMAGE_RE.finditer(text):
        before = text[pos:m.start()].strip()
        if before:
            out.append(("text", before))
        out.append(("image", m.group(1).strip(), m.group(2)))
        pos = m.end()
    rest = text[pos:].strip()
    if rest:
        out.append(("text", rest))
    return out


def _has_images(text: str) -> bool:
    return _MD_IMAGE_RE.search(str(text or "")) is not None


# ── Context boxes (owner, 14 Oct 2026) ─────────────────────────────────
# Background for readers, not commentary on the news. In the markdown of an
# entry (or the paper) summary it is a paragraph group fenced by lines of their
# own:
#     ::: context
#     First paragraph, with [links](https://…) as anywhere else.
#
#     Second paragraph.
#     :::
# Rendered as a shaded box: LIGHT background, 4px radius, no border, a small
# CONTEXT label above body text in the entry's own font and size. The inside is
# split out BEFORE any link pass and then goes through the same passes as the
# rest of the summary (sentence starts, anchor narrowing, platform naming,
# _body_links), so the free-tier wall and the pills treat its links the same.
_CONTEXT_RE = re.compile(r"^[ \t]*:::[ \t]*context[ \t]*$(.*?)^[ \t]*:::[ \t]*$", re.M | re.S | re.I)
CONTEXT_LABEL_COLOR = "#7F7570"


def _strip_context(text: str) -> str:
    """The text without its context boxes (cards: background is not the theme)."""
    return re.sub(r"\n{3,}", "\n\n", _CONTEXT_RE.sub("", str(text or ""))).strip()


# ── Pull quotes (owner, 20 Oct 2026; style B of 434_pullquote_mockups.py) ──
# A named person's verbatim words, set apart. Fenced like a context box:
#     ::: quote
#     The verbatim quote text, no surrounding quotation marks.
#     -- Alexander Hermann, Harvard Joint Center for Housing Studies
#     :::
# The last line beginning with "-- " (or an em dash) is the attribution and
# is optional. Rendered as a two-cell table: a large blue opening quotation
# mark (Georgia 64px) in a 40px left cell, the quote in upright Georgia 21px
# in the right cell, the attribution under it in the sans FONT, 13px, MUTED,
# after an em dash. No closing mark. The attribution carries one markdown
# link, on the speaker's name, to the source the quote was taken from (owner,
# 20 Oct 2026); it is not narrowed to a verb but otherwise styled and walled
# like any body link. Both tiers render it identically; any
# link inside goes through _body_links, so the free-tier wall treats it the
# same as a link in a context box.
_QUOTE_RE = re.compile(r"^[ \t]*:::[ \t]*quote[ \t]*$(.*?)^[ \t]*:::[ \t]*$", re.M | re.S | re.I)
_BLOCK_RE = re.compile(r"^[ \t]*:::[ \t]*(context|quote)[ \t]*$(.*?)^[ \t]*:::[ \t]*$", re.M | re.S | re.I)
_QUOTE_WHO_RE = re.compile(r"^\s*(?:--|—|&mdash;)\s*(.+?)\s*$")
QUOTE_SERIF = "Georgia, 'Times New Roman', Times, serif"


def _quote_parts(inner: str) -> tuple[str, str]:
    """(quote text, attribution) from the inside of a quote fence. The text's
    lines are joined with spaces; a pair of quotation marks wrapped around
    the whole text is dropped (the big mark does that job)."""
    lines = [ln.strip() for ln in str(inner or "").strip().splitlines() if ln.strip()]
    who = ""
    if lines:
        m = _QUOTE_WHO_RE.match(lines[-1])
        if m:
            who = m.group(1).strip()
            lines = lines[:-1]
    text = " ".join(lines).strip()
    if len(text) > 1 and text[0] in "\"“" and text[-1] in "\"”":
        text = text[1:-1].strip()
    return text, who


def _quote_text(text: str, who: str) -> str:
    """The plain-text form of a quote for cards: the text in curly quotes,
    then an em dash and the attribution."""
    return f"“{text}” — {who}" if who else f"“{text}”"


def _quotes_as_text(text: str) -> str:
    """Each quote fence replaced by its plain-text form as a paragraph of its
    own (cards keep a quote: it is part of the theme, not background)."""
    def _one(m: re.Match) -> str:
        q, who = _quote_parts(m.group(1))
        who = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", who)   # the attribution link is plain text on a card
        return f"\n\n{_quote_text(q, who)}\n\n" if q else "\n\n"
    return re.sub(r"\n{3,}", "\n\n", _QUOTE_RE.sub(_one, str(text or ""))).strip()


def _split_blocks(text: str) -> list[tuple]:
    """_split_images, plus ("context", markdown) for each context box and
    ("quote", text, attribution) for each pull quote, in document order. An
    empty box or quote is dropped."""
    text = str(text or "")
    out: list[tuple] = []
    pos = 0
    for m in _BLOCK_RE.finditer(text):
        out += _split_images(text[pos:m.start()])
        inner = m.group(2).strip()
        if m.group(1).lower() == "quote":
            q, who = _quote_parts(inner)
            if q:
                out.append(("quote", q, who))
        elif _strip_images(inner).strip() or _has_images(inner):
            out.append(("context", inner))
        pos = m.end()
    out += _split_images(text[pos:])
    return out


def _quote_block(text: str, who: str, margin: str) -> str:
    """One pull quote, style B (owner, 20 Oct 2026). Table-based so Gmail,
    Apple Mail and Outlook keep the mark in its own column."""
    who_html = (f'<div style="font-family:{FONT}; font-size:13px; line-height:1.4; color:{MUTED}; '
                f'margin-top:8px;">&mdash; {_body_links(who, narrow=False)}</div>') if who else ""
    return (f'<div style="margin:{margin};">'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
            f'<td width="40" valign="top" style="width:40px; font-family:{QUOTE_SERIF}; font-size:64px; '
            f'line-height:0.8; color:{BLUE}; padding-top:6px; vertical-align:top;">&ldquo;</td>'
            f'<td valign="top" style="padding-left:6px; vertical-align:top;">'
            f'<div style="font-family:{QUOTE_SERIF}; font-size:21px; line-height:1.45; color:{INK};">'
            f'{_body_links(text)}</div>'
            f'{who_html}'
            f'</td></tr></table></div>')


def _context_block(md: str, body_text: str, margin: str) -> str:
    """One shaded context box. A table cell carries the background so Gmail,
    Apple Mail and Outlook all paint it; the label is typed in capitals rather
    than relying on text-transform."""
    blocks: list[tuple] = []
    for s in _split_images(_fix_sentence_starts(md)):
        if s[0] == "text":
            html = _body_links(s[1])
            blocks += [("p", p.strip()) for p in re.split(r"(?:<br\s*/?>\s*){2,}", html) if p.strip()]
        else:
            blocks.append(s)
    inner = []
    for i, b in enumerate(blocks):
        gap = ENTRY_PARA_GAP if i < len(blocks) - 1 else 0
        if b[0] == "p":
            inner.append(f'<div style="{body_text} margin:0 0 {gap}px 0;">{b[1]}</div>')
        else:
            inner.append(_image_block(b[1], b[2], f"0 0 {gap}px 0"))
    return (f'<div style="margin:{margin};">'
            f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            f'style="border-collapse:separate;"><tr>'
            f'<td bgcolor="{LIGHT}" style="background-color:{LIGHT}; border-radius:4px; padding:14px 18px;">'
            f'<div style="font-family:{FONT}; font-size:12px; line-height:1.4; letter-spacing:0.08em; '
            f'font-weight:bold; color:{CONTEXT_LABEL_COLOR}; margin:0 0 6px 0;">CONTEXT</div>'
            f'{"".join(inner)}'
            f'</td></tr></table></div>')


def _tint(color: str, alpha: float) -> str:
    """`color` at `alpha` over the white page, as a flat hex (some mail clients
    ignore rgba). Derived from the existing constants; no new colour."""
    rgb = [int(color[i:i + 2], 16) for i in (1, 3, 5)]
    bg = [int(WHITE[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02X%02X%02X" % tuple(round(c * alpha + b * (1 - alpha)) for c, b in zip(rgb, bg))


# srcdirect1 (12 Nov 2026): a bare "thepromap.com" (or thepromap.com/<path>) is linked too, so it gets the Noon tags below.
_CAPTION_URL_RE = re.compile(r"(https?://[^\s<>–—‘’“”]+|www\.[^\s<>–—‘’“”]+|(?<![\w./@-])thepromap\.com(?:/[^\s<>–—‘’“”]*)?)")

# srcdirect1 (owner, 12 Nov 2026: "Can we get a better handle on what that direct category is?"): every ProMap link in the
# premium and free emails carries these tags. Mail apps send no referrer, so without them a click from Noon counted as
# "Direct" in ProMap's sign-up sources and in Plausible. A link that already has utm_source keeps its own tags.
NOON_PROMAP_UTM = "utm_source=noon&amp;utm_medium=email&amp;utm_campaign=housing_at_noon"
_PROMAP_HREF_RE = re.compile(r'href="(https?://(?:www\.)?(?:thepromap\.com|homeeconomics\.us/promap)(?:[/?#][^"]*)?)"')


def _tag_promap_links(html: str) -> str:
    """Add NOON_PROMAP_UTM to every href that points at ProMap (thepromap.com or homeeconomics.us/promap)."""
    def add(m):
        url = m.group(1)
        if "utm_source=" in url:
            return m.group(0)
        base, _, frag = url.partition("#")
        sep = "&amp;" if "?" in base else "?"
        return 'href="' + base + sep + NOON_PROMAP_UTM + ("#" + frag if frag else "") + '"'
    return _PROMAP_HREF_RE.sub(add, html)


def _caption_plain(caption: str) -> str:
    """The caption as plain text: each markdown link replaced by its text (alt text)."""
    return _CAP_LINK_RE.sub(lambda m: m.group(1), caption)


def _caption_html(caption: str) -> str:
    """A caption with markdown links ([text](url), optional "free" title) rendered as
    body-style anchors; the text between links goes through _caption_text_html."""
    if not _CAP_LINK_RE.search(caption):
        return _caption_text_html(caption)
    out, pos = [], 0
    for m in _CAP_LINK_RE.finditer(caption):
        out.append(_caption_text_html(caption[pos:m.start()]))
        title = (m.group(3) if m.group(3) is not None else m.group(4) or "").strip().lower()
        free = ' data-free="1"' if title == "free" else ""
        out.append(f'<a href="{_esc(m.group(2))}"{free} target="_blank" style="{BODY_LINK_STYLE}">{_esc(m.group(1))}</a>')
        pos = m.end()
    out.append(_caption_text_html(caption[pos:]))
    return "".join(out)


def _caption_text_html(caption: str) -> str:
    """Escaped caption with bare URLs linked in the house style. Mail apps
    otherwise auto-link them and iOS Mail swallowed the space before the
    address ('Map fromwww.thepromap.com', 2026-09-08). Trailing punctuation
    stays outside the link."""
    out = []
    for i, piece in enumerate(_CAPTION_URL_RE.split(caption)):
        if i % 2 == 0:
            out.append(_esc(piece))
            continue
        tail = ""
        while piece and piece[-1] in ").,;:!?":
            tail = piece[-1] + tail
            piece = piece[:-1]
        href = piece if piece.startswith("http") else "https://" + piece
        out.append(f'<a href="{_esc(href)}" style="{BODY_LINK_STYLE}">{_esc(piece)}</a>{_esc(tail)}')
    return "".join(out)


_ALT_URL_ONLY_RE = re.compile(r"^(?:https?://|www\.|[\w-]+\.[a-z]{2,}/)\S*$", re.I)


def _image_alt(caption: str) -> str:
    """Alt text: the caption as plain text. A caption that is only a link (the ProMap map cards carry
    'thepromap.com/word-word' as their caption) is not a description, so it gets a real one."""
    plain = _caption_plain(caption).strip()
    if not plain or all(_ALT_URL_ONLY_RE.match(t) for t in plain.split()):
        return "Map from the ProMap showing local housing data for this story" if plain else "Chart"
    return plain


def _image_block(caption: str, url: str, margin: str) -> str:
    """One image block: the picture at the column width and, when the caption
    is not empty, the caption beneath it. `margin` is the CSS margin shorthand."""
    cap_html = ""
    if caption:
        cap_html = (f'<div style="font-family:{FONT}; font-size:13px; line-height:1.5; '
                    f'color:{_tint(INK, 0.7)}; margin:6px 0 0 0;">{_caption_html(caption)}</div>')
    return (f'<div style="margin:{margin};">'
            f'<img src="{_esc(url)}" alt="{_esc(_image_alt(caption))}" width="600" '
            f'style="display:block;width:100%;max-width:600px;height:auto;border:0;">'
            f'{cap_html}</div>')


LEAD_PHOTO_TOP = 28   # px between the date line and the lead photo
LEAD_PHOTO_GAP = 30   # px between the lead photo's caption and the intro text


def _square_image_url(url: str) -> str:
    """The URL of a square centre-cropped copy of an image uploaded through the editor (made once, stored beside the
    original as <name>_sq.jpg). Any other image, or any failure, returns the URL unchanged."""
    try:
        import os as _os
        from pathlib import Path as _P
        base = _os.environ.get("NOON_BASE_URL", "").rstrip("/")
        if not base or not str(url).startswith(base + "/images/"):
            return url
        root = _P(_os.environ.get("NOON_IMAGES_DIR", str(_P.home() / "work" / "noon" / "images"))).resolve()
        src = (root / str(url)[len(base + "/images/"):].split("?")[0]).resolve()
        if root not in src.parents or not src.is_file() or src.stem.endswith("_sq"):
            return url
        dst = src.with_name(src.stem + "_sq.jpg")
        if not dst.exists():
            from PIL import Image, ImageOps
            with Image.open(src) as im:
                im = ImageOps.exif_transpose(im).convert("RGB")
                side = min(im.size)
                left, top = (im.width - side) // 2, (im.height - side) // 2
                im = im.crop((left, top, left + side, top + side))
                if side > 1200:
                    im = im.resize((1200, 1200), Image.LANCZOS)
                tmp = dst.with_name(dst.name + ".tmp")
                im.save(tmp, "JPEG", quality=88)
                _os.replace(tmp, dst)
        return base + "/images/" + str(dst.relative_to(root))
    except Exception as e:  # never let a photo break the edition
        logger.info(f"lead photo: square copy failed, using the original: {e}")
        return url


def _lead_photo_block(caption: str, url: str) -> str:
    """The photo at the top of the edition, under the date and above the intro (owner, 26 Dec 2026): square, 3 px
    corners, caption and credit in small grey capitals."""
    cap_html = ""
    if caption:
        cap_html = (f'<div style="font-family:{FONT}; font-size:11.5px; letter-spacing:0.08em; text-transform:uppercase; '
                    f'line-height:1.4; color:{MUTED}; margin:8px 0 0 0;">{_caption_html(caption)}</div>')
    return (f'<div style="margin:0;">'
            f'<img src="{_esc(_square_image_url(url))}" alt="{_esc(_image_alt(caption))}" width="600" '
            f'style="display:block;width:100%;max-width:600px;height:auto;border:0;border-radius:3px;">'
            f'{cap_html}</div>')


def _entry_pills(entry: dict) -> list[str]:
    """Pill labels for one entry: exactly the sources the summary cites,
    in order of first citation — so the pills always match the links."""
    # A cleaned draft (editor links.py) carries the final pill list, computed
    # from the resolved URLs with the same rules plus newsletter naming.
    pre = entry.get("_pills")
    if isinstance(pre, list) and pre:
        return [str(x) for x in pre if str(x).strip()]
    labels: list[str] = []
    seen: set[str] = set()
    summary = _strip_images(entry.get("summary") or "")  # an image host is never a source
    for url in _MD_URL_RE.findall(summary):
        host = _host_of(url)
        if host in _OWN_PILL_HOSTS:
            continue  # the publisher is not a source
        label = (_source_name_for_host(host) or "").strip()
        if not label or label.lower() in ("gmail", "newsletter"):
            continue  # a collection channel is not a source
        key = re.sub(r"[^a-z0-9]", "", label.lower())
        if key and key not in seen:
            seen.add(key)
            labels.append(label)
    return labels


# ── Headline sentence-casing ───────────────────────────────────────────
# Words to keep capitalised when converting an ALL-CAPS print headline to
# sentence case. Deliberately short; supplemented at render time by every
# capitalised word found in the mixed-case headlines of the same day.
_PROPER = {
    "u.s.", "u.k.", "u.n.", "e.u.", "d.c.", "n.y.", "l.a.",
    "us", "uk", "eu", "un", "nyc", "gop", "fed", "fbi", "cia", "epa",
    "fema", "nasa", "irs", "sec", "doj", "ai", "gdp", "ceo", "covid",
    "trump", "biden", "harris", "vance", "newsom", "adams", "congress",
    "senate", "house", "america", "american", "americans", "washington",
    "new", "york", "california", "texas", "florida", "los", "angeles",
    "houston", "chicago", "china", "chinese", "russia", "russian", "iran",
    "iranian", "israel", "israeli", "gaza", "ukraine", "ukrainian",
    "europe", "european", "mexico", "canada", "japan", "japanese",
    "india", "taiwan", "korea", "supreme", "court", "white", "pentagon",
    "democrats", "democrat", "republicans", "republican", "wall", "street",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday",
    "sunday", "january", "february", "march", "april", "june", "july",
    "august", "september", "october", "november", "december",
    "labor", "day", "christmas", "thanksgiving",
}


def _sentence_case_headline(text: str, proper: set[str] | None = None) -> str:
    """Convert an ALL-CAPS print headline to sentence case.

    Fixes the old _normalize_headline_caps, which .title()-cased every
    word ("A Bond Sell-Off Jolts Borrowers Across The Globe"). Here only
    the first letter, dotted acronyms (U.S.), and known proper nouns keep
    their capital. Mixed-case headlines are returned untouched.
    """
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return text
    if sum(1 for c in letters if c.isupper()) / len(letters) < 0.95:
        return text[:1].upper() + text[1:]
    known = set(_PROPER)
    if proper:
        known |= {p.lower() for p in proper}
    out_words = []
    for i, word in enumerate(text.split(" ")):
        core = word.lower()
        bare = re.sub(r"^[^a-z0-9.]+|[^a-z0-9.]+$", "", core)
        if re.fullmatch(r"(?:[a-z]\.){2,}", bare):          # u.s. -> U.S.
            fixed = core.upper()
        elif bare in known:
            # Capitalise each hyphenated part: "sell-off" stays lower,
            # "al-qaeda" (if known) -> "Al-Qaeda".
            fixed = "-".join(p[:1].upper() + p[1:] for p in core.split("-"))
        elif bare == "i":
            fixed = "I"
        else:
            fixed = core
        if i == 0:
            fixed = fixed[:1].upper() + fixed[1:]
        out_words.append(fixed)
    return " ".join(out_words)


def _collect_proper_nouns(front_pages: dict) -> set[str]:
    """Capitalised words from the day's mixed-case headlines (excluding the
    first word of each), used as extra proper-noun hints."""
    found: set[str] = set()
    for paper in (front_pages or {}).values():
        for h in (paper or {}).get("headlines") or []:
            t = (h.get("text") or "").strip()
            letters = [c for c in t if c.isalpha()]
            if not letters or sum(c.isupper() for c in letters) / len(letters) > 0.7:
                continue                      # ALL CAPS: nothing to learn
            words = [w for w in t.split(" ")[1:] if re.search(r"[A-Za-z]", w)]
            if not words:
                continue
            cap_share = sum(1 for w in words if re.sub(r"^[^A-Za-z]+", "", w)[:1].isupper()) / len(words)
            if cap_share > 0.5:
                continue                      # Title Case (WSJ style): every word is capitalised, no signal
            for w in words:
                bare = re.sub(r"^[^A-Za-z0-9.]+|[^A-Za-z0-9.]+$", "", w)
                if bare[:1].isupper() and len(bare) > 1:
                    found.add(bare.lower())
    return found


# ── Home Economics publications ────────────────────────────────────────

def _parse_feed(xml_text: str) -> list[dict]:
    """Parse RSS 2.0 or Atom into [{title, url, date}] (date = 'Sep 1, 2026')."""
    root = ET.fromstring(xml_text)
    items: list[dict] = []
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    rss_items = list(root.iter("item"))
    if rss_items:
        for it in rss_items:
            title = (it.findtext("title") or "").strip()
            link = (it.findtext("link") or "").strip()
            pub = (it.findtext("pubDate") or "").strip()
            date_str = ""
            if pub:
                try:
                    date_str = parsedate_to_datetime(pub).strftime("%b %-d, %Y")
                except Exception:
                    date_str = pub[:16]
            if title and link:
                items.append({"title": title, "url": link, "date": date_str})
    else:
        for it in root.findall("atom:entry", ns):
            title = (it.findtext("atom:title", default="", namespaces=ns) or "").strip()
            link_el = it.find("atom:link", ns)
            link = (link_el.get("href") if link_el is not None else "") or ""
            pub = (it.findtext("atom:published", default="", namespaces=ns)
                   or it.findtext("atom:updated", default="", namespaces=ns) or "")
            date_str = ""
            if pub:
                try:
                    date_str = datetime.fromisoformat(pub.replace("Z", "+00:00")).strftime("%b %-d, %Y")
                except Exception:
                    date_str = pub[:10]
            if title and link:
                items.append({"title": title, "url": link, "date": date_str})
    return items


def _fetch_feed_text() -> str:
    """GET HE_FEED_URL and return the body. Substack answers httpx (any
    User-Agent) with 403 but serves curl normally — a TLS/HTTP-fingerprint
    check on their side — so curl is tried first and httpx is the fallback."""
    try:
        r = subprocess.run(
            ["curl", "-sSL", "--max-time", str(HE_FEED_TIMEOUT), "-A", HE_FEED_UA,
             "-H", "Accept: application/rss+xml, application/xml, text/xml, */*", HE_FEED_URL],
            capture_output=True, text=True, timeout=HE_FEED_TIMEOUT + 2,
        )
        if r.returncode == 0 and r.stdout.lstrip().startswith("<"):
            return r.stdout
        logger.warning(f"curl feed fetch failed rc={r.returncode}: {r.stderr[:200]}")
    except Exception as e:
        logger.warning(f"curl feed fetch failed: {e}")
    resp = httpx.get(HE_FEED_URL, timeout=HE_FEED_TIMEOUT, follow_redirects=True,
                     headers={"User-Agent": HE_FEED_UA,
                              "Accept": "application/rss+xml, application/xml, text/xml, */*"})
    resp.raise_for_status()
    return resp.text


def load_he_publications(limit: int = HE_PUBLICATIONS_COUNT) -> list[dict]:
    """Latest Home Economics posts. Fetches HE_FEED_URL (10s timeout),
    caches the parsed list to HE_PUBLICATIONS_CACHE, and falls back to the
    cache on any failure. Returns [] when neither is available."""
    try:
        items = _parse_feed(_fetch_feed_text())
        if items:
            try:
                HE_PUBLICATIONS_LIVE_CACHE.parent.mkdir(parents=True, exist_ok=True)
                HE_PUBLICATIONS_LIVE_CACHE.write_text(json.dumps(
                    {"fetched_at": datetime.now(timezone.utc).isoformat(),
                     "feed": HE_FEED_URL, "items": items[:20]},
                    indent=2, ensure_ascii=False))
            except Exception as e:
                logger.warning(f"could not write publications cache: {e}")
            return items[:limit]
    except Exception as e:
        logger.warning(f"HE feed fetch failed ({HE_FEED_URL}): {e}")
    for cache in (HE_PUBLICATIONS_LIVE_CACHE, HE_PUBLICATIONS_CACHE):
        try:
            if cache.exists():
                cached = json.loads(cache.read_text())
                items = (cached.get("items") or [])[:limit]
                if items:
                    return items
        except Exception as e:
            logger.warning(f"could not read publications cache {cache}: {e}")
    return []


# ── Small building blocks ───────────────────────────────────────────────

def _spacer(height: int = 24) -> str:
    return (f'<table width="100%" cellpadding="0" cellspacing="0"><tr>'
            f'<td height="{height}" style="height:{height}px; line-height:{height}px; '
            f'font-size:1px;">&nbsp;</td></tr></table>\n')


HEAD_FONT = "Georgia, 'Times New Roman', Times, serif"  # section heads share the standfirst serif


def _kicker(text: str, size: int = 24) -> str:
    """Section heading ("On the Front Pages", "Paper of the Day"): serif,
    ink, normal weight, larger than body — editorial hierarchy through
    typeface and size, not bold or colour. No rule above it."""
    return (f'<div style="font-family:{HEAD_FONT}; font-size:{size}px; line-height:1.25; '
            f'color:{INK}; margin:0 0 16px 0;">'
            f'{_esc(text)}</div>\n')


def _heading(text: str) -> str:
    """Top-level heading (e.g. "From Home Economics"): larger than the
    section kickers and the entry titles, ink-coloured, bold."""
    # Same style as every other section head: one top-level level only.
    return _kicker(text)


def _subkicker(text: str) -> str:
    """Subsection heading under a _heading: same style as _kicker but a
    touch smaller, so the hierarchy reads heading > subsection > body."""
    # Subordinate by voice, not size: small letter-spaced sans caps in ink,
    # under a serif section head.
    return (f'<div style="font-family:{FONT}; font-size:12px; letter-spacing:2px; '
            f'text-transform:uppercase; color:{INK}; margin:0 0 10px 0;">'
            f'{_esc(text)}</div>\n')


def _pill(label: str) -> str:
    return (f'<span style="display:inline-block; background-color:{LIGHT}; '
            f'color:{INK}; font-size:12px; line-height:18px; padding:2px 9px; '
            f'border-radius:11px; margin:0 6px 6px 0; white-space:nowrap;">'
            f'{_esc(label)}</span>')


def _button(text: str, url: str) -> str:
    return (f'<a href="{url}" target="_blank" style="display:inline-block; '
            f'background-color:{BLUE}; color:{WHITE}; padding:9px 16px; '
            f'border-radius:4px; font-size:14px; font-weight:600; '
            f'text-decoration:none;">{_esc(text)}</a>')


BODY_LINK_STYLE = (
    f"color:{INK}; font-weight:700; text-decoration:none; border-bottom:2px solid {BLUE}; padding-bottom:1px;"   # bold: owner, 26 Dec 2026
)


# Reporting verbs. When a markdown link's anchor text contains one of these,
# only the verb stays linked ("Ned Resnikoff [argued](url)", "Alex Stapp
# [made](url) a parallel point") — the owner's house style.
_LINK_VERBS = {
    "argued", "argues", "reported", "reports", "noted", "notes", "wrote", "writes", "said",
    "says", "made", "makes", "found", "finds", "warned", "warns", "showed", "shows", "pointed",
    "points", "called", "calls", "added", "adds", "estimated", "estimates", "projected",
    "projects", "told", "posted", "posts", "tweeted", "explained", "explains", "published",
    "publishes", "released", "releases", "announced", "announces", "flagged", "flags",
    "highlighted", "highlights", "observed", "observes", "predicted", "predicts", "suggested",
    "suggests", "cited", "cites", "described", "describes", "framed", "frames", "put", "puts",
    "responded", "responds", "replied", "replies", "countered", "counters", "pushed",
    "pushes", "asked", "asks", "questioned", "questions", "documented", "documents",
    "tracked", "tracks", "confirmed", "confirms", "claimed",
    "claims", "declared", "declares", "concluded", "concludes", "surveyed", "measured",
    "detailed", "details", "outlined", "outlines", "shared", "shares", "laid", "lays",
    "quoted", "quotes", "signed", "signs", "vetoed", "vetoes", "filed", "files", "sued",
    "sues", "settled", "settles", "ruled", "rules", "blocked", "blocks", "approved",
    "approves", "passed", "passes", "introduced", "introduces", "unveiled", "unveils",
}


_PARTICIPLES = {
    "citing", "noting", "arguing", "adding", "warning", "reporting", "flagging", "highlighting",
    "calling", "writing", "saying", "quoting", "showing", "finding", "suggesting", "estimating",
    "projecting", "describing", "documenting", "pointing", "observing", "predicting", "explaining",
    "framing", "countering", "responding", "replying", "questioning", "confirming", "claiming",
    "concluding", "detailing", "outlining", "sharing", "tracking", "spotlighting", "linking",
    "referencing", "underscoring", "stressing", "emphasizing", "cautioning", "conceding",
    "acknowledging", "announcing", "releasing", "publishing", "posting", "tweeting", "telling",
}
_PRESENT_VERBS = {
    "awaits", "remains", "faces", "aims", "seeks", "requires", "allows", "includes", "proposes",
    "directs", "authorizes", "creates", "makes", "gives", "adds", "raises", "lowers", "expands",
    "extends", "restricts", "bars", "blocks", "passes", "stalls", "advances", "goes", "comes",
    "takes", "puts", "provides", "offers", "lets", "shows", "suggests", "signals", "leaves",
    "keeps", "holds", "stands", "trails", "lags", "rises", "falls", "drops", "climbs", "jumps",
    "slips", "surges", "tumbles", "slides", "edges", "ticks", "sinks", "soars", "eases",
    "narrows", "widens", "grows", "shrinks", "doubles", "halves", "tops", "exceeds", "trails",
    "outpaces", "matches", "beats", "misses", "hovers", "sits", "stays", "returns", "reverses",
    "reaches", "hits", "nears", "approaches", "touches", "crosses", "breaks", "sets",
}
_IRREGULAR_PAST = {
    "said", "made", "found", "told", "put", "wrote", "showed", "sold", "rose", "fell", "led",
    "held", "met", "saw", "won", "lost", "ran", "grew", "began", "broke", "brought", "bought",
    "built", "came", "cut", "drew", "drove", "gave", "got", "kept", "knew", "left", "paid",
    "read", "sent", "set", "spent", "stood", "took", "thought", "threw", "went", "hit", "cost",
    "laid", "meant", "sought", "struck", "spoke", "chose", "flagged", "shut", "let", "hung",
    "sat", "sang", "swung", "bent", "dealt", "fed", "fled", "forecast", "hid", "lent", "shot",
    "slid", "split", "spread", "sprang", "stuck", "swept", "taught", "tore", "understood",
    "withdrew", "wove",
}
# -ed words that are not sentence verbs in practice (adjectives / nouns)
_NOT_VERBS = {"need", "indeed", "speed", "feed", "seed", "bred", "unprecedented", "expected",
              "unexpected", "related", "unrelated", "detailed", "limited", "unlimited", "fixed",
              "mixed", "aged", "based", "so-called", "interested", "concerned", "supposed",
              "united", "sophisticated", "dedicated", "married", "tired", "scared", "worried",
              "excited", "surprised", "distressed", "used", "hundred", "thousand", "unchanged"}
_PARTICLES = {"back", "out", "up", "down", "on", "off", "in", "over", "away", "forward", "ahead",
              "through", "along", "aside"}
_CITE_NOUNS = {"paper", "report", "post", "thread", "piece", "article", "study", "analysis",
               "newsletter", "essay", "column", "note", "chart", "memo", "letter", "brief",
               "survey", "tracker", "dashboard", "map", "video", "podcast", "interview", "speech",
               "testimony", "statement", "filing", "ruling", "order", "data", "release", "index",
               "presentation", "deck", "op-ed", "editorial", "review", "bulletin", "notice"}


def _bare(word: str) -> str:
    return re.sub(r"^[^A-Za-z]+|[^A-Za-z-]+$", "", word)


def _is_reporting_verb(word: str, allow_capital: bool = False) -> bool:
    """An attribution verb from the reporting list ('argued', 'reported',
    'flagged', 'pushed back'). Lowercase only — a capitalised mid-sentence
    word is a name ('Calculated Risk') — unless allow_capital (sentence-
    initial)."""
    b = _bare(word)
    if not b or (b[0].isupper() and not allow_capital):
        return False
    return b.lower() in _LINK_VERBS or b.lower() in _PARTICIPLES


def _is_verb(word: str, allow_capital: bool = False) -> bool:
    """Any sentence verb we could hang a link on: reporting verbs plus
    regular past tense (-ed) and common irregular pasts. Same casing rule."""
    b = _bare(word)
    if not b or (b[0].isupper() and not allow_capital):
        return False
    w = b.lower()
    if w in _NOT_VERBS:
        return False
    if w in _LINK_VERBS or w in _IRREGULAR_PAST or w in _PRESENT_VERBS:
        return True
    return len(w) > 4 and w.endswith("ed") and not w.endswith("eed")


_RELATIVES = {"who", "which", "that", "whose", "whom", "where"}
_BE = {"is", "are", "was", "were", "be", "been", "being", "'s", "'re", "keeps", "keep", "kept"}


def _is_progressive(words: list, i: int) -> bool:
    """words[i] is an -ing main verb right after a be-verb ('are rattling')."""
    w = _bare(words[i]).lower()
    if len(w) < 6 or not w.endswith("ing") or i == 0:
        return False
    return _bare(words[i - 1]).lower() in _BE


def _is_cite_noun(word: str) -> bool:
    return _bare(word).lower() in _CITE_NOUNS


def _with_particle(words: list, i: int) -> int:
    """Index one past the verb at i, extended over a trailing particle
    ('pushed back', 'laid out')."""
    j = i + 1
    if j < len(words) and _bare(words[j]).lower() in _PARTICLES:
        j += 1
    return j


_POINTER_ANCHORS = {"here", "this", "link", "post", "chart", "analysis", "piece", "thread", "map", "table", "note"}
_FIRST_PERSON_LEADS = {"my", "our"}


def _narrow_link_anchors(text: str) -> str:
    """House style: the link sits on the verb of the clause the source
    supports (or on the citable noun after a quoted title), never on a
    name or a phrase. Markdown in, markdown out.

    Order of preference for an anchor that is not already a bare verb:
      1. a verb inside the anchor          '[Ned Resnikoff argued]' -> 'Ned Resnikoff [argued]'
      2. a citable noun right after it     '["New Exclusionary Zoning"] paper' -> '… ["…"] paper' -> '"…" [paper]'
      3. a verb within the next 3 words    '[Calculated] Risk noted' -> 'Calculated Risk [noted]'
      4. the nearest verb earlier in the
         same clause/sentence              'The MBA reported … [applications up]' -> 'The MBA [reported] …'
    A citable noun inside the anchor with no verb narrows to the noun
    ('in [a thread]' -> 'in a [thread]'). Otherwise the link is left alone."""
    anchor = r'(?:[^\[\]]|\[[^\]]*\])+'
    link_re = re.compile(rf'\[({anchor})\]\(([^)]+)\)')
    text = str(text)
    # House style: the account is never the link. A handle link that is
    # immediately followed by another link ("[@h](profile) [flagged](tweet)")
    # simply loses its link; a lone handle link hands its URL to the verb
    # after it via the forward rule below.
    text = re.sub(r"\[(@[A-Za-z0-9_]+)\]\([^)]+\)(?=\s*\[)", r"\1", text)
    out, pos = [], 0
    for m in link_re.finditer(text):
        if m.start() < pos:            # already consumed by a backward move
            continue
        inner, url = m.group(1), m.group(2)
        words = inner.split(" ")
        head = text[pos:m.start()]
        at_sentence_start = not head.strip() or re.search(r"[.!?]\s*$", head) is not None
        # bare verb (with optional particle) -> already right
        if len(words) == 1 and _is_verb(words[0], allow_capital=at_sentence_start):
            continue
        # a deliberate pointer anchor, usually the owner's own wording ("my original
        # analysis is [here]"): leave it (owner, 14 Oct 2026)
        if len(words) == 1 and _bare(words[0]).lower() in _POINTER_ANCHORS:
            continue
        # a first-person anchor pointing at the owner's own work ("[my work has found]",
        # "[my original analysis]"): his wording, kept whole (owner, 14 Oct 2026: callbacks)
        if len(words) <= 6 and _bare(words[0]).lower() in _FIRST_PERSON_LEADS:
            continue
        if len(words) == 2 and _is_verb(words[0], allow_capital=at_sentence_start) \
                and _bare(words[1]).lower() in _PARTICLES:
            continue
        # 1. reporting verb inside the anchor ("[Ned Resnikoff argued]")
        idx = next((i for i, w in enumerate(words)
                    if _is_reporting_verb(w, allow_capital=(i == 0 and at_sentence_start))), None)
        # 1b. no reporting verb: the main verb of a clause-length anchor —
        #     a progressive after a be-verb ("are [rattling]") or a past-tense
        #     verb — unless the anchor is a relative clause ("who helped
        #     draft…"), which is content and defers to the verb before it.
        # 1c. short attribution anchor ("[@bobbyfijan spotlighted]",
        #     "[Lambert argued]"): any verb inside is the link
        if idx is None and 2 <= len(words) <= 3:
            idx = next((i for i, w in enumerate(words) if i > 0 and _is_verb(w)), None)
        if idx is None and len(words) >= 4:
            lead_word = _bare(words[0]).lower()
            prev_word = _bare(head.split()[-1]).lower() if head.split() else ""
            relative = lead_word in _RELATIVES or prev_word in _RELATIVES
            if not relative:
                idx = next((i for i in range(1, len(words)) if _is_progressive(words, i)), None)
                if idx is None:
                    idx = next((i for i, w in enumerate(words) if _is_verb(w)), None)
        if idx is not None:
            j = _with_particle(words, idx)
            before, verb, after = " ".join(words[:idx]), " ".join(words[idx:j]), " ".join(words[j:])
            rep = f"[{verb}]({url})"
            rep = (before + " " + rep) if before else rep
            rep = (rep + " " + after) if after else rep
            out.append(head + rep); pos = m.end()
            continue
        tail = text[m.end():]
        # 2. citable noun immediately after ('… "Title" paper')
        mn = re.match(r"(\s+)([A-Za-z-]+)", tail)
        if mn and _is_cite_noun(mn.group(2)):
            out.append(head + inner + mn.group(1) + f"[{mn.group(2)}]({url})")
            pos = m.end() + mn.end()
            continue
        # 3. verb within the next three words (stop at clause punctuation)
        mt = re.match(r"(\s+)((?:[^\s\[\]().;:,—]+\s+){0,2})([A-Za-z-]+)", tail)
        if mt:
            following = (mt.group(2) + mt.group(3)).split()
            vi = next((i for i, w in enumerate(following) if _is_reporting_verb(w)), None)
            if vi is not None:
                j = _with_particle(following, vi)
                lead = " ".join(following[:vi]); verb = " ".join(following[vi:j])
                consumed = len(mt.group(1)) + len(" ".join(following[:j]))
                rep = inner + mt.group(1) + (lead + " " if lead else "") + f"[{verb}]({url})"
                out.append(head + rep); pos = m.end() + consumed
                continue
        # 3b. a proper-noun title ("[Truckee Meadows Public Lands Management
        #     Act]") with no verb near it: link the first verb later in the
        #     same sentence, if any
        cap_words = [w for w in words if _bare(w)[:1].isupper()]
        if len(words) >= 3 and len(cap_words) >= 0.6 * len(words):
            # the sentence may end in a closing quote ("sell for less.\"") or a
            # paragraph break, and the search never enters a later link: missing
            # both nested one link inside the next (27 Oct 2026)
            rest = re.split(r"[.!?][\"'\u2019\u201d)\]]*(?:\s|$)|\n", tail, maxsplit=1)[0]
            rest = rest.split("[", 1)[0]
            fv = next((mm for mm in re.finditer(r"[A-Za-z-]+", rest)
                       if _is_verb(mm.group(0)) and "[" not in rest[max(0, mm.start() - 1):mm.start()]), None)
            if fv:
                rep = inner + rest[:fv.start()] + f"[{fv.group(0)}]({url})" + rest[fv.end():]
                out.append(head + rep); pos = m.end() + len(rest)
                continue
        # citable noun inside the anchor (no verb anywhere near)
        ni = next((i for i, w in enumerate(words) if _is_cite_noun(w)), None)
        if ni is not None and len(words) >= 2:
            before, after = " ".join(words[:ni]), " ".join(words[ni + 1:])
            rep = f"[{words[ni]}]({url})"
            rep = (before + " " + rep) if before else rep
            rep = (rep + " " + after) if after else rep
            out.append(head + rep); pos = m.end()
            continue
        # 4. nearest verb earlier in the same clause/sentence, not inside another link
        # A sentence may end with a closing quote or bracket after the stop
        # ("backdrop.' There was"): without allowing for that, the window ran
        # back into the previous sentence and linked a word there (2026-09-08).
        ends = [mm.end() for mm in re.finditer(r"[.!?;][\"'\u2019\u201d)\]]*\s|\n", head)]
        window = head[ends[-1]:] if ends else head
        # prefer the nearest REPORTING verb ('reported', not 'rose'); only if
        # the clause has none, take the nearest generic past-tense verb
        # ('intersected')
        words_in = [mm for mm in re.finditer(r"[A-Za-z-]+", window)
                    if "[" not in window[max(0, mm.start() - 1):mm.start()]]
        cands = [mm for mm in words_in
                 if _is_reporting_verb(mm.group(0), allow_capital=(mm.start() == 0 and at_sentence_start))]
        if not cands:
            cands = [mm for mm in words_in
                     if _is_verb(mm.group(0), allow_capital=(mm.start() == 0 and at_sentence_start))]
        if cands:
            v = cands[-1]
            base = len(head) - len(window)
            vs, ve = base + v.start(), base + v.end()
            new_head = head[:vs] + f"[{head[vs:ve]}]({url})" + head[ve:]
            out.append(new_head + inner); pos = m.end()
            continue
        # nothing reachable: leave the link as written
    out.append(text[pos:])
    return "".join(out)


_SOCIAL_HOSTS = (("x.com", "X"), ("twitter.com", "X"), ("bsky.app", "Bluesky"), ("linkedin.com", "LinkedIn"))
_PLATFORM_WORDS = re.compile(r"\b(on x\b|x,|bluesky|linkedin|tweet|tweeted|posted on|thread on)", re.I)


def _name_platforms(text: str) -> str:
    """House style: a social attribution names the platform. For each
    '@handle' that begins a sentence or clause and is followed within the
    sentence by a link to X/Twitter or Bluesky, prepend 'On X, ' /
    'On Bluesky, ' unless the sentence already names the platform.
    Runs AFTER _narrow_link_anchors, so '[@handle pushed back](url)' has
    already become '@handle [pushed back](url)'."""
    text = str(text)
    out, pos = [], 0
    for m in re.finditer(r"(^|(?<=[.!?;]\s)|(?<=—\s)|(?<=\n))(@[A-Za-z0-9_]+)", text):
        rest = text[m.end():]
        sent_end = re.search(r"[.!?](\s|$)", rest)
        sentence = text[m.start(): m.end() + (sent_end.end() if sent_end else len(rest))]
        platform = next((name for host, name in _SOCIAL_HOSTS if host in sentence), None)
        if not platform:
            continue
        before = text[max(0, m.start() - 60):m.start()]
        if _PLATFORM_WORDS.search(before + " " + sentence):
            continue
        out.append(text[pos:m.start()] + f"On {platform}, ")
        pos = m.start()
    out.append(text[pos:])
    return "".join(out)


ENTRY_TITLE_GAP = 14   # px between an entry's number+title row and its first paragraph
LOCKED_INLINE = True   # free/social: premium themes listed in place with "Upgrade to read" (owner, 25 Nov 2026)
LOCKED_GAP = 6         # px between a locked theme's title and its "Upgrade to read" line
LOCKED_TEASER_WORDS = 32   # owner, 25 Nov 2026: about three lines of the theme, cut mid-sentence


def _locked_teaser(summary: str, n_words: int = LOCKED_TEASER_WORDS, end_after: str | None = None) -> str:
    """The opening words of a premium theme as plain text (no images, context boxes, quotes or link targets),
    cut mid-sentence and ended with an ellipsis (owner, 25 Nov 2026: premium themes were easy to skip over).
    `end_after` (the entry's "teaser_end"): cut right after the first occurrence of that text instead, with no
    ellipsis (owner, 4 Dec 2026: "Set the cutoff after he's mostly wrong")."""
    t = _strip_context(_strip_images(_QUOTE_RE.sub("", str(summary or ""))))
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)         # markdown links -> their text
    t = re.sub(r"[*_`]+", "", t)
    t = " ".join(t.split())
    if end_after:
        i = t.find(" ".join(str(end_after).split()))
        if i >= 0:
            return t[: i + len(" ".join(str(end_after).split()))]
    words = t.split(" ")
    if len(words) <= n_words:
        return " ".join(words).rstrip(" .,;:") + "…"
    cut = words[:n_words]
    return " ".join(cut).rstrip(" .,;:—–-") + "…"
ENTRY_PARA_GAP = 12    # px between paragraphs inside an entry (was a <br><br>, ~27px)
CONTEXT_GAP = 16       # px above and below a context box inside an entry
# Pull quote spacing (owner, 21 Dec 2026: "a bit more margin above and below quotes", and below measured "from the
# bottom of the hyperlink underlining the quoted person's name"). QUOTE_GAP is the visible gap on both sides: above,
# from the baseline of the paragraph before to the top of the quote's capitals; below, from the bottom of the blue
# underline under the name to the top of the next paragraph's capitals. The margins that produce it were measured in
# WebKit with San Francisco and Georgia (OVH/2026_12_21_NoonEditorOutline/scripts/35_measure_quote_gaps.py); before
# this the gaps were 32.3 px above and 22.7 px below.
QUOTE_GAP = 40
QUOTE_MARGIN_TOP = 24.74           # with the 12 px paragraph gap before it
QUOTE_MARGIN_BOTTOM = 34.29        # the name is a link (2 px underline, 6 px below the baseline)
QUOTE_MARGIN_BOTTOM_PLAIN = 31.29  # the name is not a link: 40 px from the descenders (baseline + 3 px)


_BULLET_LINE_RE = re.compile(r"^(?:-|•|&bull;|&#8226;)(?:\s|&nbsp;)+")
BULLET_ITEM_GAP = 6    # px between the items of one list


def _para_div(p: str, body_text: str, gap: int) -> str:
    """One paragraph of an entry. Bullets (owner, 22 Dec 2026): a paragraph whose every line starts with "- " or
    "• " is a list; each item is its own block with the bullet hanging in the margin, so wrapped lines align with the
    text and not under the bullet. Padding and a negative text-indent work in every mail client; <ul> margins do not.
    Owner, 25 Dec 2026: "For bullets let's use long dashes instead": each item opens with an em dash, not a dot."""
    lines = [l.strip() for l in re.split(r"<br\s*/?>|\n", p) if l.strip()]
    if not lines or not all(_BULLET_LINE_RE.match(l) for l in lines):
        return f'<div style="{body_text} margin:0 0 {gap}px 0;">{p}</div>'
    return "".join(
        f'<div style="{body_text} margin:0 0 {BULLET_ITEM_GAP if k < len(lines) - 1 else gap}px 0; '
        f'padding-left:1.55em; text-indent:-1.55em;">&mdash;&nbsp;&nbsp;{_BULLET_LINE_RE.sub("", l)}</div>'
        for k, l in enumerate(lines))


def _entry_paragraphs(html: str, body_text: str) -> str:
    """Split body HTML on blank-line breaks (<br><br> from the markdown
    converter) and render each paragraph as a block with a fixed gap, so the
    break inside an entry is visibly smaller than the gap under its title."""
    paras = [p.strip() for p in re.split(r"(?:<br\s*/?>\s*){2,}", html) if p.strip()]
    return "".join(_para_div(p, body_text, ENTRY_PARA_GAP if i < len(paras) - 1 else 0) for i, p in enumerate(paras))


def _entry_body(summary: str, body_text: str) -> str:
    """An entry's paragraphs, with any image line rendered as a block between
    them at the paragraph gap, and any context box likewise (a shaded block,
    see _context_block). Without images or boxes this is exactly the old path."""
    segs = _split_blocks(summary)
    if not any(s[0] in ("image", "context", "quote") for s in segs):
        return _entry_paragraphs(_body_links(summary), body_text)
    blocks: list[tuple] = []
    for s in segs:
        if s[0] == "text":
            html = _body_links(s[1])
            blocks += [("p", p.strip()) for p in re.split(r"(?:<br\s*/?>\s*){2,}", html) if p.strip()]
        else:
            blocks.append(s)
    out = []
    for i, b in enumerate(blocks):
        gap = ENTRY_PARA_GAP if i < len(blocks) - 1 else 0
        if b[0] == "p":
            out.append(_para_div(b[1], body_text, gap))
        elif b[0] == "context":
            # a little more air around the box than between paragraphs
            top = CONTEXT_GAP - ENTRY_PARA_GAP if i else 0
            out.append(_context_block(b[1], body_text, f"{top}px 0 {CONTEXT_GAP if gap else 0}px 0"))
        elif b[0] == "quote":
            # a little more air around a pull quote than around a context box (owner, 20 Oct 2026)
            # measured glyph-to-glyph (21 Oct 2026): the serif line box and the 13px attribution line make the
            # rendered gap 19px above and 31px below with equal margins, so the margins are offset to even them out
            top = QUOTE_MARGIN_TOP if i else 0
            bottom = (QUOTE_MARGIN_BOTTOM if "](" in (b[2] or "") else QUOTE_MARGIN_BOTTOM_PLAIN) if gap else 0
            out.append(_quote_block(b[1], b[2], f"{top}px 0 {bottom}px 0"))
        else:
            out.append(_image_block(b[1], b[2], f"0 0 {gap}px 0"))
    return "".join(out)


def _standfirst_html(intro: str, body_text: str) -> str:
    """The standfirst paragraph(s); an image line becomes a block between them. The standfirst is the owner's
    own text, so its links stay where he put them: no verb-anchor narrowing (owner, 9 Dec 2026: the link on
    a book title had moved onto "read")."""
    style = (f'{body_text} font-family:{STANDFIRST_FONT or FONT}; font-size:{STANDFIRST_SIZE}px; '
             f'line-height:1.6;')
    segs = _split_images(intro)
    if not any(s[0] == "image" for s in segs):
        return f'<p style="{style} margin:0;">{_body_links(_fix_sentence_starts(intro), narrow=False)}</p>\n'
    out = []
    lead = segs[0][0] == "image"                    # an image placed first is the lead photo (owner, 26 Dec 2026)
    for i, s in enumerate(segs):
        margin = f"{IMAGE_GAP}px 0 0 0" if i else "0"
        if lead and i == 1:
            margin = f"{LEAD_PHOTO_GAP}px 0 0 0"
        if s[0] == "text":
            out.append(f'<p style="{style} margin:{margin};">{_body_links(_fix_sentence_starts(s[1]), narrow=False)}</p>')
        elif lead and i == 0:
            out.append(_lead_photo_block(s[1], s[2]))
        else:
            out.append(_image_block(s[1], s[2], margin))
    return "".join(out) + "\n"


def _paper_body(summary: str, body_text: str) -> str:
    """The paper summary block; an image line or a context box becomes a block inside it."""
    segs = _split_blocks(summary)
    if not any(s[0] in ("image", "context", "quote") for s in segs):
        return f'<div style="{body_text} margin:0 0 16px 0;">{_body_links(summary)}</div>'
    inner = []
    for i, s in enumerate(segs):
        margin = f"{IMAGE_GAP}px 0 0 0" if i else "0"
        if s[0] == "text":
            inner.append(f'<div style="margin:{margin};">{_body_links(s[1])}</div>')
        elif s[0] == "context":
            inner.append(_context_block(s[1], body_text, margin))
        elif s[0] == "quote":
            inner.append(_quote_block(s[1], s[2], margin))
        else:
            inner.append(_image_block(s[1], s[2], margin))
    return f'<div style="{body_text} margin:0 0 16px 0;">{"".join(inner)}</div>'


_BARE_URL_RE = re.compile(r"(?<![\"'=/@.\w])(https?://[^\s<>\"'–—‘’“”]+|www\.[^\s<>\"'–—‘’“”]+)")


def _autolink_bare_urls(html: str) -> str:
    """Wrap bare URLs sitting in body text in our own anchor, in the house style.
    Walks the HTML tag by tag so nothing inside a tag's attributes or inside an
    existing <a>...</a> is touched. Trailing punctuation stays outside the link."""
    out, pos, depth = [], 0, 0
    for m in re.finditer(r"<[^>]+>", html):
        chunk = html[pos:m.start()]
        out.append(chunk if depth else _BARE_URL_RE.sub(_bare_url_anchor, chunk))
        tag = m.group(0)
        low = tag.lower()
        if low.startswith("<a"):
            depth += 1
        elif low.startswith("</a") and depth:
            depth -= 1
        out.append(tag)
        pos = m.end()
    rest = html[pos:]
    out.append(rest if depth else _BARE_URL_RE.sub(_bare_url_anchor, rest))
    return "".join(out)


def _bare_url_anchor(m: re.Match) -> str:
    raw = m.group(0)
    tail = ""
    while raw and raw[-1] in ").,;:!?":
        tail = raw[-1] + tail
        raw = raw[:-1]
    if not raw:
        return m.group(0)
    href = raw if raw.startswith("http") else "https://" + raw
    return f'<a href="{href}" target="_blank" style="{BODY_LINK_STYLE}">{raw}</a>{tail}'


# Bold and italic (owner, 8 Dec 2026): markdown **bold** and *italic* from the editor's B / I buttons. Same rule
# as the editor (app.js BOLD_RE / ITAL_RE): a marker must hug its text, never crosses a paragraph, and a lone *
# (a footnote mark) is left alone. Applied to the finished HTML; '*' never appears inside our tags.
_BOLD_RE = re.compile(r"(?<![\w*])\*\*(?=\S)((?:(?!<br><br>)[^\n])+?)(?<=\S)\*\*(?![\w*])")
_ITAL_RE = re.compile(r"(?<![\w*])\*(?=[^\s*])((?:(?!<br><br>)[^\n*])+?)(?<=[^\s*])\*(?![\w*])")


def _emphasis(html: str) -> str:
    return _ITAL_RE.sub(r"<em>\1</em>", _BOLD_RE.sub(r"<strong>\1</strong>", html))


def _body_links(text: str, narrow: bool = True) -> str:
    """_md_links() with every anchor restyled for body copy: ink-coloured,
    underlined with a 2px rule, never blue and never visited-purple. Keeps
    href/target, drops the incoming style. Anchors are first narrowed to
    the reporting verb (see _narrow_link_anchors), unless narrow=False (a pull
    quote's attribution: the link sits on the speaker's name; owner, 20 Oct 2026)."""
    text = str(text)
    mode = _REWRITES.get()
    if not narrow or mode == "none":
        narrowed = text                       # the draft as written (owner, 9 Dec 2026)
    elif mode == "all":
        narrowed = _style_links_md(text)
    else:
        narrowed = _narrow_only(text, mode)   # older draft: pipeline links only
    html = _md_links(narrowed)
    # Restyle every anchor; keep the data-free="1" flag (a link the owner
    # wants live in the free edition) so variants.make_free_variant can see it.
    def _restyle(m: re.Match) -> str:
        free = ' data-free="1"' if _DATA_FREE_RE.search(m.group(0)) else ""
        return f'<a href="{m.group(1)}"{free} target="_blank" style="{BODY_LINK_STYLE}">'

    return _emphasis(_autolink_bare_urls(re.sub(r'<a\s+href="([^"]+)"[^>]*>', _restyle, html)))


def _link(text: str, url: str, color: str = BLUE, weight: str = "normal") -> str:
    return (f'<a href="{url}" target="_blank" style="color:{color}; '
            f'text-decoration:none; font-weight:{weight};">{_esc(text)}</a>')


def _web_url(briefing: dict, tier: str) -> str:
    """Latest-edition page; premium emails carry the key that unlocks the
    premium edition on the web."""
    key = briefing.get("_web_key") if tier == "premium" else None
    return f"{WEB_URL}?k={key}" if key else WEB_URL


def _format_date(date_str: str) -> str:
    """'2026-09-02' -> 'Wednesday, September 2, 2026'."""
    try:
        d = datetime.strptime(date_str[:10], "%Y-%m-%d")
    except Exception:
        d = datetime.now(timezone.utc)
    return d.strftime("%A, %B %-d, %Y")


# ── Intro paragraph ────────────────────────────────────────────────────

INTRO_MAX_CHARS = 320
INTRO_MAX_SENTENCES = 3


# Abbreviations that end with a period but do not end a sentence. A
# lowercase word after one of these is left alone.
_ABBREV = {
    "gov", "sen", "rep", "mr", "mrs", "ms", "dr", "prof", "st", "mt", "no", "vs", "inc", "co",
    "corp", "ltd", "jr", "sr", "u.s", "u.k", "e.g", "i.e", "etc", "jan", "feb", "mar", "apr",
    "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec", "fig", "dept", "est", "approx",
    "a.m", "p.m", "gen", "lt", "col", "sgt", "capt", "ave", "blvd", "rd",
}



# ── when house-style rewrites run (owner, 9 Dec 2026) ─────────────────────────
# "Once you've generated the draft, you should not be applying these other rules. Because I'm making edits, and you
# should not supersede those." The rewrites (link narrowing, 'On X, ' insertion, sentence-start capitals, the title's
# first capital) run once, when the draft is built (apply_house_style_md, called by editor/ingest.py). Rendering then
# shows the draft as written. _REWRITES is the mode for the briefing being rendered:
#   "all"      a raw pipeline briefing (shadow sends, previews of a stored brief): the old behaviour
#   "none"     a draft styled at ingest (_house_style_done): no rewrites
#   frozenset  a draft ingested before this change: only these markdown links (unchanged since the pipeline's
#              version 1) are narrowed; nothing else is rewritten
_REWRITES = contextvars.ContextVar("noon_render_rewrites", default="all")


def rewrite_mode(briefing: dict):
    if briefing.get("_house_style_done"):
        return "none"
    if briefing.get("_pipeline_links") is not None:
        return frozenset(briefing["_pipeline_links"])
    return "all"


@contextlib.contextmanager
def rewrites_for(briefing: dict):
    tok = _REWRITES.set(rewrite_mode(briefing))
    try:
        yield
    finally:
        _REWRITES.reset(tok)


def _cap_title(title: str) -> str:
    title = (title or "").strip()
    return title[:1].upper() + title[1:] if _REWRITES.get() == "all" else title


_MD_LINK_FULL_RE = re.compile(r"(?<!!)\[(?:[^\[\]]|\[[^\]]*\])+\]\([^)]+\)")


def md_link_strings(md: str) -> list[str]:
    """Every markdown link in md, as written ('[anchor](url "title")'); images excluded."""
    return _MD_LINK_FULL_RE.findall(str(md or ""))


def _style_links_md(text: str) -> str:
    """Link narrowing + platform naming on markdown, never losing a URL (the old _body_links step)."""
    allowed_loss = set(re.findall(rf"\[@[A-Za-z0-9_]+\]\((https?://[^)\s]+){_MD_TITLE}\)(?=\s*\[)", text))
    narrowed = _name_platforms(_narrow_link_anchors(text))
    lost = [u for u in _MD_URL_RE.findall(text) if u not in narrowed and u not in allowed_loss]
    if lost:
        logger.warning(f"link narrowing would lose {len(lost)} URL(s); using original links: {lost[:2]}")
        narrowed = _name_platforms(text)
    return narrowed


def _narrow_only(text: str, allowed: frozenset) -> str:
    """Narrow only the links in `allowed` (pipeline links unchanged since version 1); every other link is hidden
    behind a placeholder while narrowing runs, so it cannot move. No platform naming."""
    hidden: list[str] = []

    def _hide(m: re.Match) -> str:
        if m.group(0) in allowed:
            return m.group(0)
        hidden.append(m.group(0))
        return f"\x00{len(hidden) - 1}\x00"

    masked = _MD_LINK_FULL_RE.sub(_hide, text)
    narrowed = _narrow_link_anchors(masked)
    if [u for u in _MD_URL_RE.findall(masked) if u not in narrowed]:
        narrowed = masked
    return re.sub(r"\x00(\d+)\x00", lambda m: hidden[int(m.group(1))], narrowed)


_ATTRIB_LINE_RE = re.compile(r"(?m)^--\s.*$")


def apply_house_style_md(md: str) -> str:
    """The render-time house style, applied once to a theme's markdown when the draft is built: sentence-start
    capitals, then link narrowing and platform naming. Images and pull-quote attribution lines are left alone
    (rendering never styled them either)."""
    md = str(md or "")
    keep: list[str] = []

    def _protect(m: re.Match) -> str:
        keep.append(m.group(0))
        return f"\x01{len(keep) - 1}\x01"

    masked = _ATTRIB_LINE_RE.sub(_protect, _MD_IMAGE_RE.sub(_protect, md))
    styled = _style_links_md(_fix_sentence_starts(masked))
    return re.sub(r"\x01(\d+)\x01", lambda m: keep[int(m.group(1))], styled)


def _fix_sentence_starts(text: str) -> str:
    """Capitalise a lowercase word that begins a sentence: at the start of
    the text, after a paragraph break, or after '. ', '! ', '? ' when the
    preceding token is not a known abbreviation. Markdown links are left
    intact (the word inside '[' is handled like any other word)."""
    if not text or _REWRITES.get() != "all":
        return text

    def _cap_first(seg: str) -> str:
        m = re.match(r"^(\s*\[?)([a-z])", seg)
        return seg[:m.end(1)] + m.group(2).upper() + seg[m.end():] if m else seg

    out_paras = []
    for para in text.split("\n\n"):
        para = _cap_first(para)

        def _after_punct(m):
            prev = m.group(1).lower().rstrip(".")
            if prev in _ABBREV or len(prev) <= 1:
                return m.group(0)
            return m.group(1) + m.group(2) + m.group(3) + m.group(4).upper()

        para = re.sub(r"([A-Za-z.]+)([.!?])(\s+\[?)([a-z])", _after_punct, para)
        out_paras.append(para)
    return "\n\n".join(out_paras)


def _shorten_intro(text: str) -> str:
    """Keep the first INTRO_MAX_SENTENCES sentences, stopping early once
    INTRO_MAX_CHARS is reached, always on a sentence boundary. The first
    sentence is always kept even if it alone exceeds the cap."""
    sents = [t for t in re.split(r"(?<=[.!?])\s+", text.strip()) if t]
    out: list[str] = []
    for sent in sents[:INTRO_MAX_SENTENCES]:
        if out and len(" ".join(out)) + 1 + len(sent) > INTRO_MAX_CHARS:
            break
        out.append(sent)
    return " ".join(out) if out else text.strip()


def _intro_text(briefing: dict, entries: list[dict]) -> tuple[str, str]:
    """Return (text, source_label). Priority: `intro` (editor-written) ->
    `pulse` if it is prose (or a dict/list carrying a prose field) ->
    `conversation_pulse` (the v1 synthesis paragraph) -> one sentence
    composed from the top three entry titles."""
    intro = briefing.get("intro")
    if isinstance(intro, str) and intro.strip():
        return intro.strip(), "intro"

    def _prose_from(val):
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, dict):
            for k in ("summary", "text", "paragraph", "prose", "pulse"):
                v = val.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
        if isinstance(val, list):
            for v in val:
                p = _prose_from(v)
                if p:
                    return p
        return ""

    p = _prose_from(briefing.get("pulse"))
    if p:
        return _shorten_intro(p), "pulse"
    p = _prose_from(briefing.get("conversation_pulse"))
    if p:
        return _shorten_intro(p), "conversation_pulse"
    titles = [e.get("title", "").strip().rstrip(".") for e in entries[:3] if e.get("title")]
    if not titles:
        return "", "none"
    if len(titles) == 1:
        joined = titles[0]
    elif len(titles) == 2:
        joined = f"{titles[0]}, and {titles[1][:1].lower() + titles[1][1:]}"
    else:
        joined = (f"{titles[0]}; {titles[1][:1].lower() + titles[1][1:]}; "
                  f"and {titles[2][:1].lower() + titles[2][1:]}")
    return f"Today: {joined}.", "composed"


# ── Tiering ─────────────────────────────────────────────────────────────

# Owner, 7 Dec 2026: "some kind of indicator next to the premium themes ... quite subtle, but so that even people
# who pay know that they're only getting that because they're premium subscribers." Small grey capitals after the
# title, in every tier (the free edition's locked themes carry it too).
PREMIUM_LABEL = ('<span style="font-family:{font}; font-size:11px; line-height:1; font-weight:600; letter-spacing:0.08em; '
                 'color:{muted}; white-space:nowrap; vertical-align:2px;">&nbsp;&nbsp;PREMIUM</span>')


# ── Sharing (owner, 15 Dec 2026) ─────────────────────────────────────────
# Every theme has a permanent page on the web archive (pulse/editor/web.py): /e/<date>/<n>-<slug>.
NOON_WEB_BASE = "https://noon.homeeconomics.us"


def theme_slug(title: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (title or "").lower().replace("'", "").replace("\u2019", "")).strip("-")
    return "-".join(s.split("-")[:10])[:80].strip("-") or "theme"


def theme_url(date: str, num, title: str) -> str:
    return f"{NOON_WEB_BASE}/e/{str(date)[:10]}/{num}-{theme_slug(title)}"


def _share_links_on() -> bool:
    import os
    return os.environ.get("NOON_SHARE_LINKS", "").strip().lower() in ("1", "true", "on", "yes")


def _share_row(briefing: dict, num, title: str) -> str:
    """The small 'Share' link under a theme. Empty unless this render is for the web pages (briefing["_web_share"])
    or the email share links are switched on (NOON_SHARE_LINKS; default off, so the email is unchanged)."""
    web = bool(briefing.get("_web_share"))
    date = str(briefing.get("date") or "")[:10]
    if not date or not (web or (briefing.get("_email_share") and _share_links_on())):
        return ""
    url = theme_url(date, num, title)
    style = f"color:{MUTED}; text-decoration:underline; font-weight:normal;"
    if web:
        return (f'<div style="margin:12px 0 0 0; font-family:{FONT}; font-size:14px; line-height:1.4;">'
                f'<a href="{url}" class="noon-share" data-title="{_esc(title)}" target="_self" style="{style}">Share</a>'
                f'<span style="color:{MUTED};">&nbsp;&nbsp;&middot;&nbsp;&nbsp;</span>'
                f'<a href="{url}" class="noon-permalink" target="_self" style="{style}">Link to this theme</a></div>')
    return (f'<div style="margin:12px 0 0 0; font-family:{FONT}; font-size:14px; line-height:1.4;">'
            f'<a href="{url}?share=1&amp;s=__SHARE_TOKEN__" target="_blank" style="{style}">Share this theme</a></div>')


def _split_entries(entries: list[dict], tier: str) -> tuple[list[dict], list[dict]]:
    """(shown, withheld) for the requested tier."""
    if tier not in ("free", "social"):
        return entries, []
    if any("tier" in e for e in entries):
        shown = [e for e in entries if e.get("tier") != "premium"]
        withheld = [e for e in entries if e.get("tier") == "premium"]
        return shown, withheld
    return entries[:FREE_ENTRY_COUNT], entries[FREE_ENTRY_COUNT:]


# ── Scannable layout (owner, 18 Dec 2026) ───────────────────────────────
# Locked after ten prototype rounds (OVH/2026_12_18_NoonScannable; memory noon-scannable-design-locked). Per theme: a
# grey rule with 56 px of visible space above and below; a small shaded square holding the number; a one-line headline
# (20 px on phones); What happened / Why it matters / My take in a left column of small capitals with the text beside
# it and one soft-yellow highlighted phrase per line; then "The detail" and the full theme; share icons under it. No
# source chips, no Premium label. In the free edition a premium theme shows the first two lines and its verdict, then
# "Upgrade to read why". An index of the themes follows the standfirst. Spacing: one 28 px unit measured between
# visible letters (headline to summary, label column to text, summary to The detail, The detail to its text); the CSS
# values below were set by measurement in headless Chromium (scripts 28 and 31 of that project).
SCAN_RULE = "#E6E6E6"
SCAN_GAP = 56                       # visible space above and below each rule
SCAN_TITLE_GAP = 20.10              # headline -> first bullet (desktop; 33 px baseline to capitals, see below)
SCAN_ROW_GAP = 16
SCAN_COL = 99                       # label column: widest label word ("HAPPENED") + 28
SCAN_LABEL_PAD = 7                  # puts each label's first baseline on its text's first baseline
SCAN_DETAIL = (22.40, 22.43)          # margins above and below "The detail" (33 px baseline to capitals each side)
# Owner, 19 Dec 2026: the numbered box sits on the headline's line, in the bullet column, and the headline starts where
# the bullet text starts; box smaller and bolder; bullets larger; "The detail" bold; three equal gaps (headline to the
# first bullet, last bullet to "The detail", "The detail" to its text), measured from the upper text's baseline to the
# lower text's capital height in headless Chromium (OVH/2026_12_19_NoonOddsEnds/scripts/08_headrow_spacing.py).
# Round 2 (same day): the box's top and bottom edges sit on the top and bottom of the headline's first capital, so its
# height is the capital height (25 px headline on desktop, 20 px on phones); square bullets centred on the first line's
# lower-case letters. Measured with San Francisco (Apple's system font, what the owner reads in) loaded in headless
# Chromium. Pairs are (desktop, phone).
# Round 3 (same day): the box is gone ("I really don't like" it). Above the headline a small-capitals label in brand
# blue, "Theme one", "Theme two" ...; label, headline, bullets, "The detail" and its text share one left edge, and the
# bullet text is indented. Bullets are squares sized and placed in em units on the text's own baseline: side 6/17 em,
# raised so the square's centre sits at half the x-height (San Francisco: x-height 1040/2048 em), whatever the font
# size a mail app ends up using.
SCAN_IND = 22                       # bullet column; the bullet text starts here
SCAN_SQ_EM = 0.3529                 # square side (6 px at 17 px)
# The square uses vertical-align:middle, which CSS defines as "midpoint at the baseline plus half the x-height": the
# centre of the lower-case letters in whatever font the reader sees. A raise in em (tried first) is ignored by some mail
# apps, which drop the square onto the baseline (owner, 19 Dec 2026: "still slightly low").
SCAN_LABEL_GAP = (3.53, 5.13)       # label -> headline (desktop, phone): 14 px from the label baseline to the headline capitals
SCAN_WORDS = ["one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
              "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen", "twenty"]
SCAN_TITLE_GAP_PHONE = 21.23             # phone headline is 20 px, so its baseline sits higher in the line
SCAN_HL = "#D6F1FF"                 # light brand blue (owner, 18 Dec 2026)
SCAN_SIGNUP = "https://homeeconomics.us/noon?src=share"
_SCAN_CAPS = "font-size:11.5px; letter-spacing:0.08em; text-transform:uppercase;"
_SCAN_LABELS = {"what_happened": "What<br>happened", "why_it_matters": "Why it<br>matters", "my_take": "My take",
                "verdict": "My take"}


def _scan_rule(top: int) -> str:
    return (f'<div style="border-top:1px solid {SCAN_RULE}; height:0; line-height:0; font-size:0; '
            f'margin:{top}px 0 {SCAN_GAP}px 0;">&nbsp;</div>')


_SCAN_MARK_RE = re.compile(r"==(.+?)==")


def _scan_unmark(text) -> str:
    """A summary line without its ==highlight== markers (plain text for share emails and first-sentence splitting)."""
    return _SCAN_MARK_RE.sub(r"\1", str(text or "")).replace("==", "")


def _scan_mark(text: str, phrase: str | None = None) -> str:
    """Escaped summary line with its highlight as a light brand-blue wash (owner, 18 Dec 2026: yellow was "ugly"; light
    blue chosen over a blue marker stroke, a blue underline, green and bold). The highlight lives in the text as
    ==words== so edits around it keep it; a line without markers falls back to the older separate phrase."""
    span = (f'<span style="background-color:{SCAN_HL}; border-radius:0.25em; padding:0.1em 0.05em; color:inherit; font-weight:700; '
            f'box-decoration-break:clone; -webkit-box-decoration-break:clone;">')
    raw = str(text or "")
    if "==" in raw:
        out, pos = [], 0
        for m in _SCAN_MARK_RE.finditer(raw):
            out.append(_esc(raw[pos:m.start()].replace("==", "")))
            out.append(span + _esc(m.group(1)) + "</span>")
            pos = m.end()
        out.append(_esc(raw[pos:].replace("==", "")))
        return "".join(out)
    t = _esc(raw)
    p = _esc(phrase or "")
    if not p or p not in t:
        return t
    return t.replace(p, span + p + "</span>", 1)


def _scan_row(key: str, inner: str, last: bool = False) -> str:
    """One summary bullet (owner, 18 Dec 2026: bullets instead of labels; only the take gets a preamble, "My take:",
    in the same style as the rest of the line)."""
    if key in ("my_take", "verdict"):
        inner = "My take: " + inner
    return (f'<table width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 {0 if last else SCAN_ROW_GAP}px 0;"><tr>'
            f'<td width="{SCAN_IND}" valign="top" style="width:{SCAN_IND}px; min-width:{SCAN_IND}px; vertical-align:top; '
            f'padding:0; font-family:{FONT}; font-size:17px; line-height:1.5; color:{INK};">'
            f'<span class="scsq" style="display:inline-block; width:{SCAN_SQ_EM}em; height:{SCAN_SQ_EM}em; overflow:hidden; '
            f'vertical-align:middle; background-color:{INK};"></span></td>'
            f'<td valign="top" style="vertical-align:top; font-family:{FONT}; font-size:17px; line-height:1.5; '
            f'color:{INK};">{inner}</td></tr></table>')


_SENT_END = re.compile(r'(?<=[.!?])\s+(?=[A-Z"“‘\'(])')


def _scan_first_sentence(text: str) -> str:
    """The first sentence of My take: the free edition's tease for a premium theme (owner, 18 Dec 2026: one take, not
    a separate verdict). Splits only where a sentence end is followed by a capital, so "Jan. 4" or "U.S. homes" hold."""
    t = " ".join(str(text or "").split())
    first = _SENT_END.split(t, maxsplit=1)[0] if t else ""
    return first if first.count("==") % 2 == 0 else first.replace("==", "")


SCAN_TITLE_MAX = 28                 # characters; longer theme titles are replaced by the drafted short title


def _scan_title(e: dict) -> str:
    """The theme's own title when it is already short (the owner edits titles in the editor), else the drafted one.
    Owner, 21 Dec 2026: four to six words, on one line in the index even beside the Premium pill at phone width; that
    is about 28 characters (was 42; a 30-character title with wide capitals wrapped beside the pill)."""
    t = _cap_title(e.get("title") or "")
    return t if len(t) <= SCAN_TITLE_MAX else ((e.get("scan") or {}).get("short_title") or t)


# Owner, 21 Dec 2026: the index marks premium themes with a pill in a third column, "clean and nice, and sort of Swiss
# international design": one weight of line, brand blue, small capitals, no fill. The column has a fixed width and the
# pills are identical, so they line up under one another at the right-hand text margin. The pill is 18 px tall and is
# pushed down 3.3 px so it is centred on the capitals of the title's first line (17 px text, 24.65 px line). A theme
# without a pill lets its title run across the pill column, so it does not wrap early on a phone.
SCAN_PILL = (f'<span style="display:inline-block; font-family:{FONT}; font-size:10px; line-height:16px; font-weight:700; '
             f'letter-spacing:0.08em; text-transform:uppercase; color:{BLUE}; border:1px solid {BLUE}; '
             f'border-radius:9px; padding:0 8px; white-space:nowrap;">Premium</span>')
SCAN_PILL_COL = 84                  # pill column width; the pill is right-aligned in it


def _scan_index(listed: list, premium_ids: set | None = None, link: bool = False) -> str:
    """link: in-page links from each title to its theme. Only for the web pages: most mail apps do not follow them,
    so in the email a linked title looked clickable and went nowhere (owner, 21 Dec 2026)."""
    premium_ids = premium_ids or set()

    def title(e, i):
        t = _esc(_scan_title(e))
        n = e.get("rank") if isinstance(e.get("rank"), int) else i
        return f'<a href="#t{n}" style="color:{INK}; text-decoration:none;">{t}</a>' if link else f'<span class="sctitle">{t}</span>'

    def colspan(e):
        # Kept out of the f-string below: GitHub Actions runs Python 3.11, which rejects an f-string that reuses its
        # own quote character inside a {...} field (that stopped the 22 Dec 2026 morning brief).
        return "" if id(e) in premium_ids or not premium_ids else ' colspan="2"'
    rows = "".join(
        f'<tr><td style="font-family:{FONT}; font-size:17px; line-height:1.45; font-weight:700; color:{INK}; '
        f'padding:0 12px 8px 0; vertical-align:top; white-space:nowrap;">{e.get("rank") if isinstance(e.get("rank"), int) else i}</td>'
        f'<td{colspan(e)} style="font-family:{FONT}; font-size:17px; '
        f'line-height:1.45; font-weight:700; padding:0 0 8px 0; vertical-align:top; color:{INK};">'
        f'{title(e, i)}</td>'
        + (f'<td class="scpill" width="{SCAN_PILL_COL}" align="right" valign="top" style="width:{SCAN_PILL_COL}px; '
           f'min-width:{SCAN_PILL_COL}px; padding:3.3px 0 0 0; vertical-align:top; text-align:right; font-size:0; line-height:0;">'
           f'{SCAN_PILL}</td>' if id(e) in premium_ids else "")
        + '</tr>' for i, e in enumerate(listed, start=1))
    return (f'<div style="border-top:1px solid {SCAN_RULE}; height:0; line-height:0; font-size:0; '
            f'margin:{SCAN_GAP}px 0 {SCAN_GAP}px 0;">&nbsp;</div>'
            f'<div style="font-family:{FONT}; font-size:17px; font-weight:700; color:{INK}; margin:0 0 10px 0;">'
            f'Today&rsquo;s themes</div><table width="100%" cellpadding="0" cellspacing="0" style="width:100%;">{rows}</table>\n')


def _scan_plain(md: str) -> str:
    t = _strip_context(_strip_images(_QUOTE_RE.sub("", str(md or ""))))
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    t = re.sub(r"[*_`>]+", "", t)
    t = re.sub(r"<[^>]+>", "", t)
    return "\n\n".join(" ".join(p.split()) for p in re.split(r"\n\s*\n", t) if p.strip())


def _scan_share(briefing: dict, e: dict, num, locked: bool) -> str:
    """Share links under a theme (owner, 18 Dec 2026; words in place of icons since 25 Dec 2026). Email carries the whole theme as this reader sees it, with a
    sign-up line at the top and bottom (paid readers share premium themes in full: owner's decision); LinkedIn and X
    post the theme's web page. data-free keeps the links live in the free edition."""
    from urllib.parse import quote
    s = e.get("scan") or {}
    date = str(briefing.get("date") or "")[:10]
    title = _scan_title(e)
    url = theme_url(date, num, e.get("title") or title)
    top = f"From Housing at Noon, a daily brief on the US housing market by Aziz Sunderji. Get it free by email: {SCAN_SIGNUP}"
    body = [top, "", title.upper(), "", f"What happened: {_scan_unmark(s.get('what_happened'))}", "",
            f"Why it matters: {_scan_unmark(s.get('why_it_matters'))}", ""]
    if locked:
        tk = _scan_unmark(_scan_first_sentence(s.get('my_take')))
        body += [f"My take: {tk} (The rest is in the premium edition: {UPGRADE_URL})" if tk
                 else f"The full theme is in the premium edition: {UPGRADE_URL}"]
    else:
        body += ([f"My take: {_scan_unmark(s.get('my_take'))}", ""] if (s.get('my_take') or '').strip() else []) + ["THE DETAIL", "", _scan_plain(e.get("summary")), "",
                 f"Charts and links: {url}"]
    body += ["", "—", f"Housing at Noon arrives at noon Eastern every weekday. Sign up free: {SCAN_SIGNUP}"]
    mail = f"mailto:?subject={quote('Housing at Noon: ' + title)}&body={quote(chr(10).join(body))}"
    li = f"https://www.linkedin.com/sharing/share-offsite/?url={quote(url + '?src=linkedin', safe='')}"
    xx = f"https://x.com/intent/post?text={quote(title + ': ' + _scan_unmark(s.get('what_happened')))}&url={quote(url + '?src=x', safe='')}"

    # Owner, 25 Dec 2026, choosing among four mock-ups ("make the social icons more simple streamlined and elegant"):
    # words only, no icons or circles: a grey "Share", then Email | LinkedIn | X with a thin grey underline.
    def word(href, text, label):
        return (f'<a href="{_esc(href)}" data-free="1" target="_blank" title="{label}" aria-label="{label}" '
                f'style="color:{INK}; text-decoration:none; border-bottom:1px solid #C9C6C2; padding-bottom:1px;">{text}</a>')
    sep = '<span style="color:#C9C6C2;">&nbsp;&nbsp;&nbsp;|&nbsp;&nbsp;&nbsp;</span>'
    return (f'<table cellpadding="0" cellspacing="0" align="center" style="margin:28px auto 0 auto;"><tr>'
            f'<td style="font-family:{FONT}; font-size:14px; line-height:20px; color:{INK}; white-space:nowrap;">'
            f'<span style="color:#8C8782;">Share</span>&nbsp;&nbsp;&nbsp;'
            + word(mail, "Email", "Email this theme") + sep + word(li, "LinkedIn", "Share on LinkedIn") + sep
            + word(xx, "X", "Share on X") + '</td></tr></table>')


def _scan_entry(briefing: dict, e: dict, num, locked: bool, body_text: str, tier: str) -> str:
    s = e.get("scan") or {}
    hl = s.get("highlights") or {}
    try:
        word = SCAN_WORDS[int(num) - 1]
    except (ValueError, IndexError, TypeError):
        word = str(num)
    head = (f'<a name="t{num}" id="t{num}"></a>' + _scan_rule(SCAN_GAP)
            + f'<div class="sclab" style="font-family:{FONT}; color:{BLUE}; {_SCAN_CAPS} font-weight:700; line-height:1.3; '
              f'margin:0 0 {SCAN_LABEL_GAP[0]}px 0;">Theme {word}</div>'
            + f'<div class="hl hlrow" style="font-family:{FONT}; font-size:25px; line-height:1.25; font-weight:700; '
              f'color:{INK}; margin:0 0 {SCAN_TITLE_GAP}px 0;">{_esc(_scan_title(e))}</div>')
    take = (s.get("my_take") or "").strip()            # owner, 18 Dec 2026: an empty take drops the row
    if not _scan_unmark(take).strip():
        take = ""
    rows = (_scan_row("what_happened", _scan_mark(s.get("what_happened", ""), hl.get("what_happened")))
            + _scan_row("why_it_matters", _scan_mark(s.get("why_it_matters", ""), hl.get("why_it_matters")), last=not take))
    if locked:
        def up(label):
            return (f'<span style="white-space:nowrap;"><a href="{UPGRADE_URL}" target="_blank" style="color:{BLUE}; '
                    f'font-weight:600; text-decoration:none;">{label} &rarr;</a></span>')
        if take:
            rows += _scan_row("my_take", _scan_mark(_scan_first_sentence(take), hl.get("my_take")) + "&nbsp; "
                              + up("Upgrade to read why"), last=True)
        else:
            rows += (f'<div style="margin:{SCAN_ROW_GAP}px 0 0 {SCAN_IND}px; font-family:{FONT}; font-size:17px; '
                     f'line-height:1.5;">{up("Upgrade to read the full theme")}</div>')
        inner = head + rows
    else:
        summary = _fix_sentence_starts((e.get("summary") or "").strip())
        if take:
            rows += _scan_row("my_take", _scan_mark(take, hl.get("my_take")), last=True)
        detail = (f'<div class="scdet" style="font-family:{FONT}; color:{INK}; {_SCAN_CAPS} font-weight:700; line-height:1.3; '
                  f'margin:{SCAN_DETAIL[0]}px 0 {SCAN_DETAIL[1]}px 0;">The detail</div>')
        inner = head + rows + detail + _entry_body(summary, body_text)
    inner += _scan_share(briefing, e, num, locked)
    return f'<table width="100%" cellpadding="0" cellspacing="0"><tr><td style="padding:0;">{inner}</td></tr></table>\n'


ODDS_SOURCE_COL = 120    # left column of Odds and ends: the source in small caps
ODDS_LINK_COL = 40       # right column: the word "link", right-aligned (12 px clear of the headline at least)


def _odds_head(headline: str) -> tuple[str, str]:
    """Headline split before its last word: ("NAR eyes a flat 2027: 9 takeaways from its housing ", "forecast")."""
    h = " ".join(str(headline).split())
    i = h.rfind(" ")
    return (h[:i + 1], h[i + 1:]) if i > 0 else ("", h)


def _odds_ends(briefing: dict, scannable: bool) -> str:
    """Odds and ends (owner, 19 Dec 2026): pieces of the day that did not make the ten themes, after the themes and
    before the paper. Left column the source in small caps, right column the headline linked to the piece. The free
    and social editions wall every link (make_free_variant); the premium edition goes to the source. Rows whose link
    a theme now cites (an entry restored in the editor) are left out."""
    rows = [r for r in (briefing.get("odds_ends") or [])
            if isinstance(r, dict) and r.get("url") and r.get("headline") and r.get("source")]
    if not rows:
        return ""
    cited = set()
    for e in briefing.get("entries") or []:
        if isinstance(e, dict):
            cited |= {u.rstrip("/") for u in re.findall(r"\]\((https?://[^)\s]+)", e.get("summary") or "")}
    rows = [r for r in rows if r["url"].rstrip("/") not in cited]
    if not rows:
        return ""
    body = "".join(
        f'<tr><td width="{ODDS_SOURCE_COL}" valign="top" style="width:{ODDS_SOURCE_COL}px; vertical-align:top; '
        f'padding:4px 14px {14 if i < len(rows) - 1 else 0}px 0; font-family:{FONT}; color:{INK}; {_SCAN_CAPS} '
        f'line-height:1.35;">{_esc(r["source"])}</td>'
        f'<td valign="top" style="vertical-align:top; padding:0 0 {14 if i < len(rows) - 1 else 0}px 0; '
        f'font-family:{FONT}; font-size:16px; line-height:1.45; color:{INK};">'
        # owner, 19 Dec 2026: the whole headline as a link was distracting; plain headline + a small blue "link".
        # 21 Dec 2026: "I don't like how it appears horizontally in a different spot every time ... a third column
        # off to the right." The link cell uses the headline's font size and line height, so the 13 px word sits on
        # the baseline of the headline's first line; it is right-aligned at the text margin.
        f'<span class="oddhl">{_esc(" ".join(str(r["headline"]).split()))}</span></td>'
        f'<td class="oddlk" width="{ODDS_LINK_COL}" align="right" valign="top" style="width:{ODDS_LINK_COL}px; '
        f'min-width:{ODDS_LINK_COL}px; vertical-align:top; text-align:right; white-space:nowrap; '
        f'padding:0 0 {14 if i < len(rows) - 1 else 0}px 0; font-family:{FONT}; font-size:16px; line-height:1.45;">'
        f'<a href="{_esc(r["url"])}" target="_blank" style="color:{BLUE}; text-decoration:underline; '
        f'text-underline-offset:2px; font-size:13px;">link</a></td></tr>'
        for i, r in enumerate(rows))
    if scannable:
        head = (_scan_rule(SCAN_GAP)
                + f'<div style="font-family:{FONT}; font-size:17px; font-weight:700; color:{INK}; margin:0 0 18px 0;">'
                  f'Odds and ends</div>')
    else:
        head = _spacer(SECTION_GAP) + _kicker("Odds and ends")
    return head + f'<table width="100%" cellpadding="0" cellspacing="0">{body}</table>\n'


# ── Main renderer ───────────────────────────────────────────────────────

def render_lunch_html(briefing: dict, tier: str = "premium") -> tuple[str, str, int]:
    with rewrites_for(briefing):
        return _render_lunch_html(briefing, tier)


def _render_lunch_html(briefing: dict, tier: str = "premium") -> tuple[str, str, int]:
    """Render a v4b briefing as the Housing at Noon email.

    Returns (html, top_entry_title, entry_count) where entry_count is the
    number of entries rendered in full for this tier. Mirrors the return
    shape of email_briefing.render_briefing_html so it can drop into
    v3_1_runner._render_variants-style code.

    Tiers: "premium" (everything), "free" (FREE_ENTRY_COUNT entries, the
    rest listed by title, upgrade boxes) and "social" (identical to free
    except the two boxes invite a non-subscriber to sign up; used for the
    public PDF).
    """
    tier = str(tier).lower()
    tier = tier if tier in ("free", "social") else "premium"
    walled = tier in ("free", "social")  # free-style edition (entries withheld, boxes shown)
    # owner, 18 Dec 2026: the scannable layout (see _scan_entry), per edition: draft["layout"] == "scannable"
    scannable = briefing.get("layout") == "scannable" and any(e.get("scan") for e in (briefing.get("entries") or []))

    entries = [e for e in (briefing.get("entries") or []) if isinstance(e, dict)]
    entries.sort(key=lambda e: (e.get("rank") is None, e.get("rank", 10**6)))
    shown, withheld = _split_entries(entries, tier)
    total = len(entries)
    top_title = (shown[0].get("title") if shown else (entries[0].get("title") if entries else "")) or ""

    date_line = _format_date(briefing.get("date") or "")
    intro, _intro_src = _intro_text(briefing, entries)
    paper = briefing.get("paper_of_the_day") or None
    press_mentions = briefing.get("_press_mentions") or []

    body_text = f"font-family:{FONT}; font-size:17px; line-height:1.6; color:{INK};"

    # Title: wordmark image when WORDMARK_URL is set, otherwise the text <h1>.
    if WORDMARK_URL:
        title_html = (f'<img src="{WORDMARK_URL}" alt="{_esc(TITLE)}" width="{WORDMARK_WIDTH}" '
                      f'style="display:block; width:{WORDMARK_WIDTH}px; max-width:100%; '
                      f'height:auto; margin:0 0 8px 0;">')
    else:
        title_html = (f'<h1 style="font-family:{HEAD_FONT}; font-size:38px; line-height:1.1; '
                      f'font-weight:700; letter-spacing:-0.5px; color:{INK}; margin:0 0 8px 0;">'
                      f'{_esc(TITLE)}</h1>')

    parts: list[str] = []
    # Audio edition (owner, 17 Dec 2026): a plain Listen link under the date when the owner has recorded and approved
    # the day's audio. editor/render.render_variants passes {"_listen": {tier: url}, "_listen_label": "12 min"};
    # no key for this tier (social, or free once the audio is behind the paywall) means no link.
    _listen_url = (briefing.get("_listen") or {}).get(tier) if isinstance(briefing.get("_listen"), dict) else None
    listen_html = ""
    if _listen_url:
        _mins = briefing.get("_listen_label") or ""
        if isinstance(_mins, dict):
            _mins = _mins.get(tier) or ""
        listen_html = (f'<div style="font-family:{FONT}; font-size:16px; line-height:1.4; margin:14px 0 0 0;">'
                       f'<a href="{_esc(_listen_url)}" style="{BODY_LINK_STYLE} font-weight:600;">&#9654;&nbsp;Listen to this edition</a>'
                       f'<span style="color:{MUTED};">{("&nbsp;&nbsp;" + _esc(_mins)) if _mins else ""}</span></div>')
    parts.append(f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{_esc(TITLE)}</title>
<style>
/* Mobile: stack the four front-page cells into a single column. */
@media screen and (max-width: 600px) {{
  .fp-row {{ display: block !important; }}
  .fp-cell {{ display: block !important; width: 100% !important; padding: 0 0 18px 0 !important; }}
  .fp-cell img {{ max-width: 100% !important; }}
  .hl {{ font-size: 20px !important; }}
  .hlrow {{ margin-bottom: {SCAN_TITLE_GAP_PHONE}px !important; }}
  .sclab {{ margin-bottom: {SCAN_LABEL_GAP[1]}px !important; }}
}}
</style>
</head>
<body style="margin:0; padding:0; background-color:{WHITE};">
<center>
<table width="100%" cellpadding="0" cellspacing="0" bgcolor="{WHITE}" style="background-color:{WHITE};">
<tr><td align="center">
<table cellpadding="0" cellspacing="0" width="100%" style="max-width:600px; width:100%; {body_text}">
<tr><td style="padding:28px 24px 32px 24px;">

<!-- MASTHEAD: logo (top-left), title, date. No small-caps publisher line. -->
<!-- Oracle (the brand typeface) cannot be embedded in email; system stack used. -->
<table width="100%" cellpadding="0" cellspacing="0" style="margin:0 0 {SECTION_GAP}px 0;"><tr><td valign="top" style="padding:0;"><img src="{LOGO_URL}" alt="{_esc(PUBLISHER)}" width="{LOGO_WIDTH}" style="display:block; width:{LOGO_WIDTH}px; max-width:100%; height:auto;"></td><td valign="top" align="right" style="padding:0; font-family:{FONT}; font-size:13px; line-height:1.4; white-space:nowrap;"><a href="{_web_url(briefing, tier)}" style="{BODY_LINK_STYLE}">Read on the web</a><span style="color:{MUTED};">&nbsp;&nbsp;&middot;&nbsp;&nbsp;</span><a href="{FORWARD_SIGNUP_URL}" style="{BODY_LINK_STYLE}">Sign up</a></td></tr></table>
<!-- WORDMARK SLOT: set WORDMARK_URL (module constant) and the text <h1> is
     replaced by <img src=WORDMARK_URL alt=TITLE width=WORDMARK_WIDTH>. -->
{title_html}
<div style="font-family:{FONT}; font-size:15px; color:{MUTED}; margin:0;">{_esc(date_line)}</div>
{listen_html}
""")

    # ── Standing banner (owner, 20 Oct 2026): why you get this, the free-edition note, and two quiet links ──
    # Shown in every email edition (free and premium) since the Substack list was folded into the free tier;
    # the social/PDF variant keeps its sign-up wording. __UNSUB_URL__ is filled per recipient by render.with_footer.
    banner_html = ""
    n_withheld = len(withheld) if walled else 0
    if tier == "social":
        if n_withheld:
            clause = (f" Today&rsquo;s premium edition has {n_withheld} more "
                      f"{'theme' if n_withheld == 1 else 'themes'} and every link goes to the source.")
        else:
            clause = ""
        banner_text = (
            f'This is the free edition of {_esc(TITLE)}, a daily brief on the U.S. housing '
            f'market by Aziz Sunderji.{clause} Get the free edition by email at noon Eastern. '
            f'{_link("Sign up →", SIGNUP_URL, weight="600")}'
        )
        links_html = ""
    else:
        why = (f'You&rsquo;re receiving this daily briefing because you signed up for {_esc(TITLE)} '
               f'or you subscribe to {_link("Home Economics", "https://homeeconomics.substack.com")} on Substack.')
        if walled:
            if n_withheld:
                clause = (f" This is the free edition: links are disabled, and {n_withheld} of today&rsquo;s {total} "
                          f"themes are only in the premium edition.")
            else:
                clause = " This is the free edition: links are disabled."
            banner_text = why + clause
            links_html = (f'{_link("Unsubscribe", "__UNSUB_URL__", weight="600")}'
                          f'<span style="color:{MUTED};">&nbsp;&nbsp;&middot;&nbsp;&nbsp;</span>'
                          f'{_link("Upgrade", UPGRADE_URL, weight="600")}')
        else:
            banner_text = ""        # premium: nothing at the top (owner, 20 Oct 2026); see the bottom box
            links_html = ""
    if banner_text:
      banner_html = (
        f'<table width="100%" cellpadding="0" cellspacing="0"><tr>'
        f'<td bgcolor="{LIGHT}" style="background-color:{LIGHT}; padding:14px 16px; '
        f'border-radius:6px; font-family:{FONT}; font-size:14px; line-height:1.5; color:{INK};">'
        f'{banner_text}'
        + (f'<div style="margin-top:8px;">{links_html}</div>' if links_html else "")
        + f'</td></tr></table>\n'
      )

    # ── Standfirst (the summary paragraph; no heading) ──
    if intro:
        _segs0 = _split_images(intro)
        parts.append(_spacer(LEAD_PHOTO_TOP if (_segs0 and _segs0[0][0] == "image") else SECTION_GAP))
        # Standfirst: reads as summary through size and measure alone —
        # no heading, no bold, no colour, no italics (owner's rule).
        parts.append(_standfirst_html(intro, body_text))
    if scannable:
        parts.append(_scan_index(entries if (walled and LOCKED_INLINE) else shown,
                                 {id(w) for w in _split_entries(entries, "free")[1]},
                                 link=bool(briefing.get("_web_no_banner"))))
    if banner_html and not briefing.get("_web_no_banner"):  # the web pages carry their own sign-up box
        parts.append(_spacer(32))
        parts.append(banner_html)

    # ── Entries ──
    # Owner, 25 Nov 2026: "be more clear to show people what they're missing. For all the themes that are premium
    # only, show the number and the title of that theme as we normally do, but instead of showing the text and all
    # the charts, etc., have a little writing that says 'Upgrade to read.'" In the free and social tiers every
    # theme appears in rank order; a premium theme is its number and title plus an "Upgrade to read" link
    # (replaces the "More in the premium edition" title box).
    listed = entries if (walled and LOCKED_INLINE) else shown
    locked_ids = {id(w) for w in withheld} if walled else set()
    premium_ids = {id(w) for w in _split_entries(entries, "free")[1]}
    premium_tag = PREMIUM_LABEL.format(font=FONT, muted=MUTED)
    if listed:
        if not scannable:
            parts.append(_spacer(SECTION_GAP))
        for i, e in enumerate(listed, start=1):
            num = e.get("rank") if isinstance(e.get("rank"), int) else i
            title = _cap_title(e.get("title") or "")
            tag = premium_tag if id(e) in premium_ids else ""
            if scannable and e.get("scan"):
                parts.append(_scan_entry(briefing, e, num, id(e) in locked_ids, body_text, tier))
                continue
            if id(e) in locked_ids:
                pad_bottom = 0 if i == len(listed) else 40
                parts.append(
                    f'<table width="100%" cellpadding="0" cellspacing="0"><tr>'
                    f'<td style="padding:0 0 {pad_bottom}px 0;">'
                    f'<table cellpadding="0" cellspacing="0"><tr>'
                    f'<td style="font-family:{FONT}; font-size:19px; line-height:1.3; font-weight:700; '
                    f'color:{BLUE}; padding:0 12px 0 0; vertical-align:top; white-space:nowrap;">{num}</td>'
                    f'<td style="font-family:{FONT}; font-size:19px; line-height:1.3; font-weight:700; '
                    f'color:{INK}; padding:0; vertical-align:top;">{_esc(title)}{tag}</td>'
                    f'</tr></table>'
                    # owner, 25 Nov 2026: "it's easy to skip over those premium themes because they're so small ...
                    # just do a '...' mid-sentence with 'Upgrade to read'": about three lines of the theme in body
                    # text, cut mid-sentence, then the link on the same line
                    f'<div style="{body_text} margin:{ENTRY_TITLE_GAP}px 0 0 0;">'
                    f'{_esc(_locked_teaser(e.get("summary") or "", end_after=e.get("teaser_end")))}&nbsp; '
                    f'<span style="white-space:nowrap;">{_link("Upgrade to read →", UPGRADE_URL, weight="600")}</span></div>'
                    f'</td></tr></table>\n'
                )
                continue
            summary = _fix_sentence_starts((e.get("summary") or "").strip())
            pills = _entry_pills(e)
            pills_html = ""
            if pills:
                pills_html = (f'<div style="margin:10px 0 0 0; line-height:24px;">'
                              f'{"".join(_pill(p) for p in pills)}</div>')
            # Last entry carries no bottom padding so the following section
            # gap is exactly SECTION_GAP (or WALL_GAP) and nothing more.
            pad_bottom = 0 if i == len(listed) else 40
            parts.append(
                f'<table width="100%" cellpadding="0" cellspacing="0"><tr>'
                f'<td style="padding:0 0 {pad_bottom}px 0;">'
                f'<table cellpadding="0" cellspacing="0" style="margin:0 0 {ENTRY_TITLE_GAP}px 0;"><tr>'
                f'<td style="font-family:{FONT}; font-size:19px; line-height:1.3; font-weight:700; '
                f'color:{BLUE}; padding:0 12px 0 0; vertical-align:top; white-space:nowrap;">{num}</td>'
                f'<td style="font-family:{FONT}; font-size:19px; line-height:1.3; font-weight:700; '
                f'color:{INK}; padding:0; vertical-align:top;">{_esc(title)}{tag}</td>'
                f'</tr></table>'
                f'{_entry_body(summary, body_text)}'
                f'{pills_html}'
                f'{_share_row(briefing, num, title)}'
                f'</td></tr></table>\n'
            )

    # ── Withheld entries (free / social tiers): the old title box, off while LOCKED_INLINE ──
    if walled and withheld and not LOCKED_INLINE:
        n = len(withheld)
        upgrade_link = _link("Upgrade →", UPGRADE_URL, weight="600")
        if tier == "social":
            withheld_links = (f'{_link("Sign up free →", SIGNUP_URL, weight="600")}'
                              f'&nbsp;&nbsp;&middot;&nbsp;&nbsp;{upgrade_link}')
        else:
            withheld_links = upgrade_link
        items = "".join(
            f'<div style="{body_text} font-size:16px; margin:0 0 8px 0;">'
            f'{_esc((w.get("title") or "").strip())}</div>'
            for w in withheld
        )
        parts.append(_spacer(36))
        parts.append(
            f'<table width="100%" cellpadding="0" cellspacing="0"><tr>'
            f'<td bgcolor="{LIGHT}" style="background-color:{LIGHT}; padding:18px 18px 14px 18px; border-radius:6px;">'
            f'{_kicker("More in the premium edition", size=19)}'
            f'{items}'
            f'<div style="margin:12px 0 0 0; font-family:{FONT}; font-size:14px;">'
            f'{withheld_links}</div>'
            f'</td></tr></table>\n'
        )

    parts.append(_odds_ends(briefing, scannable))

    if not briefing.get("_web_no_frontpages"):  # archive pages of older editions leave the front pages out
        # ── Front pages ──
        front = _load_front_pages_json()
        _cb = datetime.now(timezone.utc).strftime("%Y%m%d%H")
        _et_now = datetime.now(timezone.utc) - timedelta(hours=4)  # ET ≈ UTC-4 (same as old renderer)
        _ff_day = _et_now.day
        papers = [
            ("nyt", "The New York Times",      "NY_NYT"),
            ("wsj", "The Wall Street Journal", "NY_WSJ"),
            ("lat", "Los Angeles Times",       "CA_LAT"),
            ("hc",  "Houston Chronicle",       "TX_HC"),
        ]
        cells = []
        for slug, label, ff_slug in papers:
            pdf_url = f"https://cdn.freedomforum.org/dfp/pdf{_ff_day}/{ff_slug}.pdf"
            img_url = f"https://noon.homeeconomics.us/frontpages/{slug}.jpg?v={_cb}"
            # images only: the masthead and its own headlines are legible at this
            # size, so no paper label and no pulled headline (owner's call)
            cells.append(
                f'<td class="fp-cell" width="50%" valign="top" style="padding:0 8px 16px 8px;">'
                f'<a href="{pdf_url}" target="_blank">'
                f'<img src="{img_url}" alt="{_esc(label)} front page" width="276" '
                f'style="display:block; width:100%; max-width:100%; height:auto;"></a>'
                f'</td>'
            )
        # Free edition: the withheld block sits right above this heading; give it
        # a larger gap so the wall reads as the end of the entries.
        parts.append(_spacer(WALL_GAP if (walled and withheld) else SECTION_GAP))
        parts.append(_kicker("On the Front Pages"))
        # 2x2 on desktop (each image ~half the 600px column, headlines readable);
        # the .fp-row/.fp-cell media query stacks them single-column on mobile.
        rows = "".join(f'<tr class="fp-row">{cells[i]}{cells[i + 1]}</tr>' for i in range(0, len(cells), 2))
        parts.append(
            f'<table width="100%" cellpadding="0" cellspacing="0" style="margin:0 -8px;">{rows}</table>\n'
        )

    # ── Paper of the Day ──
    if isinstance(paper, dict) and paper.get("title"):
        p_url = paper.get("url") or "#"
        meta = _esc(paper.get("publication") or "")
        if paper.get("date"):
            meta += (" &middot; " if meta else "") + _esc(paper["date"])
        key = (paper.get("key_finding") or "").strip()
        parts.append(_spacer(SECTION_GAP))
        parts.append(_kicker("Paper of the Day"))
        parts.append(
            f'<div style="font-family:{FONT}; font-size:19px; line-height:1.3; font-weight:700; margin:0 0 4px 0;">'
            f'<a href="{p_url}" target="_blank" style="color:{INK}; text-decoration:none;">{_esc(paper["title"])}</a></div>'
            f'<div style="font-family:{FONT}; font-size:14px; color:{INK}; margin:0 0 2px 0;">{_esc(paper.get("authors") or "")}</div>'
            f'<div style="font-family:{FONT}; font-size:13px; color:{MUTED}; margin:0 0 12px 0;">{meta}</div>'
            + (f'<div style="{body_text} font-weight:600; margin:0 0 10px 0;">{_esc(key)}</div>' if key else "")
            + _paper_body(paper.get("summary") or "", body_text)
            + f'<div>{_button("Read the paper →", p_url)}</div>\n'
        )

    # ── From Home Economics (top-level heading with three subsections) ──
    pubs = load_he_publications()
    parts.append(_spacer(SECTION_GAP))
    parts.append(_heading("From Home Economics"))
    subsections: list[str] = []

    # 1. Recent Publications (latest Substack posts). Omitted if the feed
    #    and cache are both unavailable.
    if pubs:
        rows = []
        for pub in pubs:
            date_bit = (f'<span style="color:{MUTED}; font-size:13px; margin-left:8px;">{_esc(pub.get("date") or "")}</span>'
                        if pub.get("date") else "")
            rows.append(
                f'<div style="{body_text} font-size:16px; margin:0 0 8px 0;">'
                f'{_link(pub.get("title") or "", pub.get("url") or "#", color=INK, weight="600")}{date_bit}</div>\n'
            )
        subsections.append(_subkicker("Recent Publications") + "".join(rows))

    # 2. Tools. One paragraph per tool: (name, blurb, cta_text, url). Add
    #    more tuples here as tools are launched.
    tools = [
        ("Pro Map",
         "The Pro Map puts Home Economics&rsquo; county- and ZIP-level housing data on one "
         "interactive map, from prices and rents to migration and permits.",
         "Explore the Pro Map →", PRO_MAP_URL),
    ]
    tool_rows = [
        f'<p style="{body_text} font-size:15px; margin:0 0 10px 0;">'
        f'{blurb} {_link(cta, url, weight="600")}</p>\n'
        for _name, blurb, cta, url in tools
    ]
    subsections.append(_subkicker("Tools") + "".join(tool_rows))

    # 3. Home Economics in the News (press mentions). Omitted entirely when
    #    the briefing carries none; nothing is fabricated.
    if press_mentions:
        rows = []
        for m in press_mentions[:10]:
            url = m.get("url") or ""
            src = (m.get("source") or "").strip()
            head = (m.get("headline") or "").strip()
            date_str = (m.get("date") or "").strip()
            src_html = _link(src, url, weight="600") if url else f'<span style="color:{BLUE}; font-weight:600;">{_esc(src)}</span>'
            head_html = _link(head, url, color=INK) if url else _esc(head)
            date_html = f'<span style="color:{MUTED}; font-size:13px;"> ({_esc(date_str)})</span>' if date_str else ""
            rows.append(
                f'<div style="{body_text} font-size:16px; margin:0 0 8px 0;">'
                f'<span style="font-size:13px;">{src_html}</span> {head_html}{date_html}</div>\n'
            )
        subsections.append(_subkicker("Home Economics in the News") + "".join(rows))

    # 4. Recent posts: the owner's most-liked X posts (up to 3) and LinkedIn
    #    posts (up to 2, "platform": "linkedin"), last five days. Omitted
    #    entirely when there are none.
    own_posts = briefing.get("_own_posts") or []
    if own_posts:
        rows = []
        x_posts = [p for p in own_posts if p.get("platform", "x") != "linkedin"][:3]
        # The owner cross-posts: a LinkedIn post with the same opening as an X
        # post becomes a second link on that row, not a duplicate row.
        _key = lambda p: re.sub(r"[^a-z0-9]", "", (p.get("text") or "").lower())[:50]  # noqa: E731
        x_by_key = {_key(p): p for p in x_posts if len(_key(p)) >= 20}
        li_posts, li_twin = [], {}
        for p in own_posts:
            if p.get("platform") != "linkedin":
                continue
            twin = x_by_key.get(_key(p))
            if twin is not None:
                li_twin[id(twin)] = p
            elif len(li_posts) < 2:
                li_posts.append(p)
        for post in x_posts + li_posts:
            text = (post.get("text") or "").strip()
            if len(text) > 200:
                text = text[:200].rsplit(" ", 1)[0] + "…"
            likes = int(post.get("likes") or 0)
            on_li = post.get("platform") == "linkedin"
            meta = (f'{likes:,} reaction{"s" if likes != 1 else ""}' if on_li
                    else f'{likes:,} like{"s" if likes != 1 else ""}')
            li_extra = ""
            twin = li_twin.get(id(post))
            if twin is not None:
                n = int(twin.get("likes") or 0)
                li_extra = (f' &middot; {n:,} reaction{"s" if n != 1 else ""} &middot; '
                            f'{_link("On LinkedIn →", twin.get("url") or "#", weight="600")}')
            rows.append(
                f'<div style="{body_text} font-size:16px; margin:0 0 10px 0;">'
                f'&ldquo;{_esc(text)}&rdquo; '
                f'<span style="color:{MUTED}; font-size:13px; white-space:nowrap;">{meta} &middot; '
                f'{_link("On LinkedIn →" if on_li else "On X →", post.get("url") or "#", weight="600")}{li_extra}</span></div>\n'
            )
        subsections.append(_subkicker("Recent posts") + "".join(rows))

    parts.append(_spacer(SUBSECTION_GAP).join(subsections))

    # ── Bottom box: the free box again, or for premium the short options box (owner, 20 Oct 2026) ──
    if walled and banner_html:
        parts.append(_spacer(SECTION_GAP))
        parts.append(banner_html)
    elif tier == "premium":
        parts.append(_spacer(SECTION_GAP))
        parts.append(
            f'<table width="100%" cellpadding="0" cellspacing="0"><tr>'
            f'<td bgcolor="{LIGHT}" style="background-color:{LIGHT}; padding:12px 16px; '
            f'border-radius:6px; font-family:{FONT}; font-size:13px; line-height:1.5; color:{MUTED};">'
            f'You&rsquo;re a premium subscriber to {_esc(TITLE)}. '
            f'{_link("Manage or cancel your subscription", MANAGE_URL, weight="600")}'
            f'<span style="color:{MUTED};">&nbsp;&nbsp;&middot;&nbsp;&nbsp;</span>'
            f'{_link("Unsubscribe from these emails", "__UNSUB_URL__", weight="600")}'
            f'</td></tr></table>\n'
        )

    # ── Footer ──
    parts.append(_spacer(SECTION_GAP))
    parts.append(
        f'<div style="font-family:{FONT}; font-size:13px; color:{MUTED}; text-align:center;">'
        f'{_esc(TITLE)} &middot; {_esc(PUBLISHER)}</div>\n'
    )

    parts.append("""
</td></tr>
</table>
</td></tr>
</table>
</center>
</body>
</html>""")

    html = "".join(parts)
    if tier in ("premium", "free"):
        html = _tag_promap_links(html)
    return html, top_title, len(shown)


__all__ = [
    "render_lunch_html", "load_he_publications", "FREE_ENTRY_COUNT",
    "UPGRADE_URL", "SIGNUP_URL", "PRO_MAP_URL", "HE_FEED_URL", "SOURCE_CANON",
    "TITLE", "LOGO_URL", "WORDMARK_URL", "SECTION_GAP", "WALL_GAP",
]
