#!/usr/bin/env python3
"""Fetch full article text for RSS/news items in pulse.db using playwright + Chrome cookies.

Runs locally before synthesis. Updates the body field for items that only have
RSS-teaser-level text (< 500 chars). Uses the user's logged-in Chrome session so
paywalled articles (NYT, WSJ, FT, Bloomberg) are fully accessible.

Usage:
    python enrich_articles.py [--hours 36] [--limit 60] [--dry-run]
"""

from __future__ import annotations

import os
import argparse
import asyncio
import logging
import re
import sqlite3
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import async_playwright

try:
    import browser_cookie3
except ImportError:
    # Only needed for local Chrome-cookie mode; cloud mode uses Browserbase.
    browser_cookie3 = None

import os as _os_db

# Match the canonical resolution used by v2_runner.py and
# capture_frontpages.py: prefer the PULSE_DB env var (set by GHA to the
# workspace path; set locally to the canonical Dropbox path), fall back
# to the in-repo data/ copy if neither is set.
#
# Without this override, local runs of enrich_articles.py silently
# pointed at the stale pulse/data/pulse.db Dropbox-sync copy (last
# updated whenever GHA last pushed). That made it look like there were
# zero items to enrich locally, masking the real cross-source extension.
DB_PATH = Path(_os_db.environ.get(
    "PULSE_DB",
    "/Users/azizsunderji/Dropbox/Home Economics/Data/Pulse/pulse.db"
    if Path("/Users/azizsunderji/Dropbox/Home Economics/Data/Pulse/pulse.db").exists()
    else str(Path(__file__).parent / "data" / "pulse.db"),
))
LOG_PATH = Path("/tmp/pulse_enrich.log")

_CHROME_BASE = "/Users/azizsunderji/Library/Application Support/Google/Chrome"
_CHROME_PROFILES = ["Default"] + [f"Profile {i}" for i in range(1, 6)]

# Sites known to block headless even with valid cookies — skip them
SKIP_DOMAINS = {
    "bloomberg.com",  # bodies come from the Mac Chrome job (bloomberg_bodies.py); Browserbase only gets robot pages (16 Oct 2026)
    "google.com", "google.news.com", "t.co", "twitter.com", "x.com",
    "linkedin.com", "facebook.com",
    # CoStar is a commercial-real-estate trade publication behind a hard
    # paywall ($5K+/yr enterprise). Both "OK" and "THIN" enrichment outcomes
    # for CoStar URLs are misleading — they just return the navigation chrome
    # + a 100-200-char teaser. Skip entirely to save ~5 min/run of fruitless
    # Browserbase time. Their RSS teasers are kept (collected earlier in the
    # pipeline) — those are what synthesis sees for CoStar items.
    "costar.com",
}

# Minimum body length to consider "already enriched"
MIN_BODY_LEN = 500
# Owner, 23 Dec 2026: "I've subscribed to ... The Real Deal ... I want to make sure to get into HousingAtNoon."
# The Real Deal's RSS summary is about 730 characters, which passed the 500-character "already has full text" gate,
# so none of its items was ever sent to the Reader. For these hosts an RSS item counts as un-enriched until it has
# been enriched once (enrich_mode set) or its body is at least this long.
LONG_TEASER_HOSTS = {"therealdeal.com": 1500}

# Hosts read through the server's Reader service (logged-in server Chrome) rather than
# Browserbase: WSJ hard-blocks Browserbase's address, Bloomberg serves it a bot check
# (owner, 16 Oct 2026). READER_URL like https://queue.homeeconomics.us/read, READER_TOKEN its key.
# Default is wsj.com only (owner, 16 Oct 2026): Bloomberg shows its robot check in the server Chrome too;
# its bodies now come from the owner's Mac Chrome (editor/bloomberg_bodies.py, private feed bloomberg_bodies.xml).
READER_URL = os.environ.get("READER_URL", "").rstrip("/")
READER_TOKEN = os.environ.get("READER_TOKEN", "")
# 15 Dec 2026 (owner: "yes"): Crain's New York and The Real Deal also read through the Reader (both give full text there).
READER_HOSTS = tuple(h for h in os.environ.get("READER_HOSTS", "wsj.com,crainsnewyork.com,therealdeal.com").split(",") if h)
READER_GAP_SECONDS = 3.0


def _reader_fetch(url: str) -> tuple[str, str]:
    """(text, title) from the Reader service, or ("", "") when unavailable or thin."""
    if not (READER_URL and READER_TOKEN):
        return "", ""
    import urllib.request, urllib.parse, json as _json
    q = f"{READER_URL}?k={urllib.parse.quote(READER_TOKEN)}&format=json&url={urllib.parse.quote(url, safe='')}"
    try:
        with urllib.request.urlopen(urllib.request.Request(q, headers={"User-Agent": "pulse-enrich"}), timeout=150) as r:
            d = _json.loads(r.read().decode("utf-8", "replace"))
        text = (d.get("text") or "").strip()
        return (text, d.get("title") or "") if len(text) >= MIN_BODY_LEN and not _is_blocked_page(text) else ("", d.get("title") or "")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"  READER error {url[:60]}: {type(e).__name__}: {e}"[:200])
        return "", ""


# Pages that are a wall, not an article. Matched against the first 300 lowercased characters.
_BLOCKED_PAGE_MARKERS = (
    "are you a robot?", "we've detected unusual activity from your computer network",
    "verify you are human", "verify you are a human", "just a moment...", "access denied",
    "enable javascript and cookies to continue", "please enable js and disable any ad blocker",
    "checking if the site connection is secure", "attention required! | cloudflare",
    "request blocked", "your access to this site has been limited",
)


def _is_blocked_page(text: str) -> bool:
    head = (text or "")[:300].lower()
    return any(m in head for m in _BLOCKED_PAGE_MARKERS)


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout),
        logging.FileHandler(str(LOG_PATH), mode="a"),
    ],
)
logger = logging.getLogger("enrich")


def _get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    return conn


def _get_items_to_enrich(conn: sqlite3.Connection, hours: int, limit: int) -> list[dict]:
    # one-time and ongoing hygiene: a stored bot-check page is not a body (16 Oct 2026)
    try:
        n = conn.execute("UPDATE items SET body = '' WHERE body LIKE 'Bloomberg - Are you a robot?%' "
                         "OR body LIKE 'Are you a robot?%' OR body LIKE 'Access Denied%' "
                         "OR body LIKE 'Just a moment...%'").rowcount
        conn.commit()
        if n:
            logger.info(f"blanked {n} stored bot-check page(s) so the items are re-enriched")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"robot-body cleanup skipped: {e}")
    """Find recent items needing article-body enrichment.

    Was previously restricted to source='rss'. Extended 2026-06-05 to
    cover gmail (newsletter teasers with a 'read more' link), substack
    (publishers serve only excerpts in RSS), and hackernews (item URL
    points at the linked story). Filters out housekeeping URLs
    (subscribe / unsubscribe / preferences / mail.google.com) so we
    don't waste a Browserbase session on a manage-subscription page.

    Also adds an SQL-level body-length filter: items whose body is
    already >= MIN_BODY_LEN chars are presumed enriched (either from
    the publisher's full-text RSS or a prior run) and skipped, instead
    of being fetched then thrown out.
    """
    from datetime import datetime, timezone, timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    # The body-length gate applies only to RSS and HN. For those sources
    # `body` IS the article-excerpt content, so a long body means we
    # already have full text. For gmail + substack, `body` is the
    # newsletter text and `url` points to the linked article — we want
    # to fetch the article body regardless of how chatty the newsletter
    # body is.
    rows = conn.execute("""
        SELECT id, url, title, body, source, feed_name, relevance_score
        FROM items
        WHERE source IN ('rss', 'gmail', 'substack', 'hackernews')
          AND collected_at >= ?
          AND url != ''
          AND url NOT LIKE 'https://t.co/%'
          AND url NOT LIKE 'https://x.com/%'
          AND url NOT LIKE 'https://news.google.com/%'
          AND url NOT LIKE 'https://mail.google.com/%'
          AND url NOT LIKE 'https://substack.com/redirect/%'
          AND url NOT LIKE '%/unsubscribe%'
          AND url NOT LIKE '%/manage_subscription%'
          AND url NOT LIKE '%/email-preferences%'
          AND url NOT LIKE '%/preferences%'
          AND url NOT LIKE '%action=unsubscribe%'
          AND (
            source IN ('gmail', 'substack')
            OR (source IN ('rss', 'hackernews')
                AND LENGTH(COALESCE(body, '')) < ?)
            OR (source = 'rss' AND enrich_mode IS NULL AND (""" + " OR ".join(
                f"(url LIKE 'https://{h}/%' AND LENGTH(COALESCE(body, '')) < {int(n)})" for h, n in LONG_TEASER_HOSTS.items()) + """))
          )
          AND platform_tags NOT LIKE '%Journals%'
        ORDER BY COALESCE(relevance_score, 0) DESC
        LIMIT ?
    """, (cutoff, MIN_BODY_LEN, limit)).fetchall()
    return [dict(r) for r in rows]


def _get_cookies(url: str) -> list[dict]:
    """Load Chrome cookies for the given URL across all profiles."""
    parsed = urlparse(url)
    domain = parsed.netloc
    if domain.startswith("www."):
        domain = "." + domain[4:]
    else:
        domain = "." + domain

    seen, raw_cookies = set(), []
    for profile in _CHROME_PROFILES:
        try:
            jar = browser_cookie3.chrome(
                domain_name=domain,
                cookie_file=f"{_CHROME_BASE}/{profile}/Cookies",
            )
            for c in jar:
                key = (c.name, c.domain)
                if key not in seen:
                    seen.add(key)
                    raw_cookies.append(c)
        except Exception:
            pass

    return [
        {"name": c.name, "value": c.value, "domain": c.domain,
         "path": c.path, "secure": bool(c.secure), "httpOnly": False}
        for c in raw_cookies
    ]


# ── Outbound hyperlink extraction (NEW 2026-06-08) ──────────────────────
# When we enrich an article we also capture every outbound <a href> inside
# the article body. The synth pipeline can use those as secondary
# references — "the WSJ piece also linked to the Maine moratorium" type
# additions. User feedback 2026-06-08.

from urllib.parse import urljoin as _urljoin, urlparse as _urlparse

_ARTICLE_CONTAINER_PATTERNS = [
    r'<article[^>]*>(.*?)</article>',
    r'<div[^>]*\bdata-component="body"[^>]*>(.*?)</div>\s*<div[^>]*\bdata-component="(?:footer|recommended)"',
    r'<div[^>]*\bclass="[^"]*\bbody-content\b[^"]*"[^>]*>(.*?)</div>',
    r'<div[^>]*\bclass="[^"]*\bbody-copy\b[^"]*"[^>]*>(.*?)</div>',
    r'<section[^>]*\bclass="[^"]*\bbody-(?:content|copy)\b[^"]*"[^>]*>(.*?)</section>',
    r'<div[^>]*\bclass="[^"]*\barticle-body\b[^"]*"[^>]*>(.*?)</div>',
    r'<div[^>]*\bclass="[^"]*\bstory-body\b[^"]*"[^>]*>(.*?)</div>',
    r'<div[^>]*\bclass="[^"]*\bpost-content\b[^"]*"[^>]*>(.*?)</div>',
    r'<div[^>]*\bclass="[^"]*\barticle__body\b[^"]*"[^>]*>(.*?)</div>',
    r'<div[^>]*\bclass="[^"]*\bcontent-body\b[^"]*"[^>]*>(.*?)</div>',
    r'<main[^>]*>(.*?)</main>',
]

_LINK_DROP_PATH_PARTS = (
    "/author/", "/byline/", "/tag/", "/tags/", "/topic/", "/topics/",
    "/category/", "/section/", "/share/", "/newsletter", "/subscribe",
    "/account/", "/login", "/signin", "/privacy", "/terms", "/cookie",
    "/about-us", "/contact", "/rss",
)
_LINK_DROP_DOMAIN_FRAGMENTS = (
    "twitter.com/intent", "facebook.com/sharer", "linkedin.com/share",
    "reddit.com/submit", "whatsapp.com/send", "instagram.com/share",
)


def _extract_article_links(html: str, base_url: str,
                           max_links: int = 25) -> list[dict]:
    """Pull outbound <a href> links from inside the article body.

    Returns a list of {anchor_text, url, domain, internal} dicts, deduped
    by URL. Filters out nav/share/topic/author pages and same-domain
    links that don't look like articles.
    """
    article_html = html
    for pattern in _ARTICLE_CONTAINER_PATTERNS:
        m = re.search(pattern, html, re.DOTALL | re.IGNORECASE)
        if m and len(m.group(1)) > 200:
            article_html = m.group(1)
            break

    base_domain = _urlparse(base_url).netloc.lower().replace("www.", "")
    seen = set()
    out: list[dict] = []
    for m in re.finditer(
        r'<a\b[^>]*\bhref="([^"]+)"[^>]*>(.*?)</a>',
        article_html, re.DOTALL | re.IGNORECASE
    ):
        raw = (m.group(1) or "").strip()
        if not raw or raw.startswith(("#", "mailto:", "javascript:", "tel:")):
            continue
        if any(d in raw for d in _LINK_DROP_DOMAIN_FRAGMENTS):
            continue
        if raw.startswith("//"):
            absolute = "https:" + raw
        elif raw.startswith("/"):
            absolute = _urljoin(base_url, raw)
        elif raw.startswith(("http://", "https://")):
            absolute = raw
        else:
            absolute = _urljoin(base_url, raw)
        try:
            parsed = _urlparse(absolute)
        except ValueError:
            continue
        if not parsed.netloc:
            continue
        domain = parsed.netloc.lower().replace("www.", "")
        path = parsed.path.lower()
        if any(p in path for p in _LINK_DROP_PATH_PARTS):
            continue
        if domain == base_domain:
            looks_like_article = (
                re.search(r"/\d{4}/\d{2}/\d{2}/", path)
                or re.search(r"/\d{4}/", path)
                or re.search(r"/[a-z0-9-]+-[a-z0-9]+/?$", path)
                or path.endswith(".html")
            )
            if not looks_like_article:
                continue
        anchor_html = m.group(2) or ""
        anchor_text = re.sub(r"<[^>]+>", "", anchor_html).strip()
        anchor_text = re.sub(r"\s+", " ", anchor_text)
        if not anchor_text or len(anchor_text) < 2:
            continue
        anchor_text = anchor_text[:140]
        key = absolute.split("#")[0].rstrip("/")
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "anchor_text": anchor_text,
            "url": absolute,
            "domain": domain,
            "internal": domain == base_domain,
        })
        if len(out) >= max_links:
            break
    return out


def _extract_article_text(html: str) -> str:
    """Extract main article body from rendered HTML."""
    # Strip script/style/nav/header/footer blocks
    html = re.sub(
        r"<(script|style|nav|header|footer|aside|noscript)[^>]*>.*?</\1>",
        "", html, flags=re.DOTALL | re.IGNORECASE,
    )
    # Try common article containers first. Bloomberg-specific selectors added
    # because the generic 'article-body' / 'story-body' didn't match their
    # actual markup, causing 478/515 Bloomberg articles to return only the
    # 654-char OpenGraph meta description.
    for pattern in [
        r'<article[^>]*>(.*?)</article>',
        # Bloomberg-specific: data-component attributes
        r'<div[^>]*\bdata-component="body"[^>]*>(.*?)</div>\s*<div[^>]*\bdata-component="(?:footer|recommended)"',
        r'<div[^>]*\bclass="[^"]*\bbody-content\b[^"]*"[^>]*>(.*?)</div>',
        r'<div[^>]*\bclass="[^"]*\bbody-copy\b[^"]*"[^>]*>(.*?)</div>',
        r'<section[^>]*\bclass="[^"]*\bbody-(?:content|copy)\b[^"]*"[^>]*>(.*?)</section>',
        # Generic patterns (existing)
        r'<div[^>]*\bclass="[^"]*\barticle-body\b[^"]*"[^>]*>(.*?)</div>',
        r'<div[^>]*\bclass="[^"]*\bstory-body\b[^"]*"[^>]*>(.*?)</div>',
        r'<div[^>]*\bclass="[^"]*\bpost-content\b[^"]*"[^>]*>(.*?)</div>',
        r'<div[^>]*\bclass="[^"]*\barticle__body\b[^"]*"[^>]*>(.*?)</div>',
        r'<div[^>]*\bclass="[^"]*\bcontent-body\b[^"]*"[^>]*>(.*?)</div>',
        r'<main[^>]*>(.*?)</main>',
    ]:
        m = re.search(pattern, html, re.DOTALL | re.IGNORECASE)
        if m and len(m.group(1)) > 200:
            html = m.group(1)
            break

    # Convert block elements to newlines, strip tags
    html = re.sub(r"</(p|div|h[1-6]|li|blockquote)>", "\n", html, flags=re.IGNORECASE)
    html = re.sub(r"<br\s*/?>", "\n", html, flags=re.IGNORECASE)
    html = re.sub(r"<[^>]+>", "", html)

    # Decode common HTML entities
    for entity, char in [
        ("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'),
        ("&#39;", "'"), ("&nbsp;", " "), ("&mdash;", "—"), ("&ndash;", "–"),
        ("&rsquo;", "'"), ("&lsquo;", "'"), ("&rdquo;", '"'), ("&ldquo;", '"'),
    ]:
        html = html.replace(entity, char)

    # Collapse whitespace
    lines = [" ".join(line.split()) for line in html.split("\n")]
    text = "\n".join(line for line in lines if line.strip())
    return text.strip()


import os

BROWSERBASE_API_KEY = os.environ.get("BROWSERBASE_API_KEY", "")
BROWSERBASE_PROJECT_ID = os.environ.get("BROWSERBASE_PROJECT_ID", "")
# Optional context_id for persistent paywall cookies (WSJ/FT/NYT/etc.).
# Created via Browserbase API; the user logs into each site once via the
# Browserbase live-view, cookies persist for months.
BROWSERBASE_CONTEXT_ID = os.environ.get("BROWSERBASE_CONTEXT_ID", "")


# ---- Browserbase cost controls (owner-approved, 2 Nov 2026) ----
# Proxy data is billed per GB. From 16 Oct to 1 Nov 2026 every site went through the proxy (about 500 MB a
# day, ~$84 in two weeks). Only NYT and WSJ block Browserbase's own address, so only they (and their asset and
# bot-check hosts) use the proxy; everything else goes direct. BROWSERBASE_PROXIES: "0" = no proxy,
# "all" or "1" = proxy every site (the old setting, for a quick rollback), unset = this routing.
PROXY_DOMAINS_RE = (r"^([a-zA-Z0-9-]+\.)*(nytimes\.com|nyt\.com|wsj\.com|wsj\.net|dowjones\.com"
                    r"|datadome\.co|captcha-delivery\.com)$")


def browserbase_proxies():
    mode = os.environ.get("BROWSERBASE_PROXIES", "").strip().lower()
    if mode == "0":
        return False
    if mode in ("1", "all"):
        return True
    return [{"type": "browserbase", "domain_pattern": PROXY_DOMAINS_RE}, {"type": "none"}]


# The job keeps article text only, so pictures, video, fonts, stylesheets and ad/tracker calls are dropped
# before they load (about 1.7 MB per article went through the paid proxy before this).
BLOCK_RESOURCE_TYPES = {"image", "media", "font", "stylesheet"}
BLOCK_HOSTS_RE = re.compile(
    r"(doubleclick|googlesyndication|googletagmanager|googletagservices|google-analytics|googleadservices|"
    r"adservice\.google|amazon-adsystem|adnxs|criteo|taboola|outbrain|scorecardresearch|chartbeat|quantserve|"
    r"moatads|pubmatic|rubiconproject|casalemedia|openx\.net|indexww|krxd|bluekai|facebook\.net|hotjar|"
    r"newrelic|nr-data|optimizely|permutive|parsely|brightcove|jwplayer|connatix|teads|sharethrough|"
    r"33across|lijit|yieldmo|smartadserver|adsrvr|doubleverify|adsafeprotected|bing\.com/bat|clarity\.ms)",
    re.IGNORECASE)


async def _block_heavy(route):
    req = route.request
    try:
        if req.resource_type in BLOCK_RESOURCE_TYPES or BLOCK_HOSTS_RE.search(req.url.split("?", 1)[0]):
            await route.abort()
        else:
            await route.continue_()
    except Exception:
        pass  # the page closed mid-request


async def block_heavy_requests(context) -> None:
    """Install the request filter on a Browserbase browser context (once per session)."""
    try:
        await context.route("**/*", _block_heavy)
    except Exception as e:
        logger.warning(f"could not install the request filter: {e}")


_BB_SESSIONS: list[str] = []  # sessions this run opened, released when the run is done


def release_browserbase_sessions() -> None:
    """Ask Browserbase to end every session this run opened. With keep_alive a session otherwise stays up
    (and billed) until its 30-60 minute lifetime runs out after the job has finished with it."""
    if not _BB_SESSIONS:
        return
    try:
        from browserbase import Browserbase
        bb = Browserbase(api_key=BROWSERBASE_API_KEY)
    except Exception as e:
        logger.warning(f"Browserbase release skipped: {e}")
        return
    while _BB_SESSIONS:
        sid = _BB_SESSIONS.pop()
        try:
            bb.sessions.update(sid, project_id=BROWSERBASE_PROJECT_ID, status="REQUEST_RELEASE")
            logger.info(f"Released Browserbase session {sid}")
        except Exception as e:
            logger.warning(f"Browserbase session {sid} release failed: {e}")


def _create_browserbase_session():
    """Create a new Browserbase session with the configured project + context.

    Returns the session object (has .id and .connect_url). Returns None if
    Browserbase isn't configured — caller falls back to local Playwright.
    """
    if not BROWSERBASE_API_KEY or not BROWSERBASE_PROJECT_ID:
        return None
    try:
        from browserbase import Browserbase
        bb = Browserbase(api_key=BROWSERBASE_API_KEY)
        kwargs = {
            "project_id": BROWSERBASE_PROJECT_ID,
            # `api_timeout` is the SESSION lifetime in seconds (not to be
            # confused with `timeout` which is the HTTP request timeout for
            # the create call). Default session is ~5 min — too short for a
            # 150-article batch. 30 min was too short for 300 items at ~10 s each
            # (the session ended at 30:12 on 21 Oct 2026 with 21 items unfetched);
            # 60 min, and _enrich_batch reconnects if the session still ends early.
            "api_timeout": 3600,
            "keep_alive": True,
            # residential proxy for NYT/WSJ only: they block the datacenter IP outright (16 Oct 2026);
            # every other site goes direct (2 Nov 2026, see browserbase_proxies)
            "proxies": browserbase_proxies(),
        }
        if BROWSERBASE_CONTEXT_ID:
            # Persist cookies/storage across sessions — enables paywall auth
            kwargs["browser_settings"] = {
                "context": {"id": BROWSERBASE_CONTEXT_ID, "persist": True}
            }
        session = bb.sessions.create(**kwargs)
        _BB_SESSIONS.append(session.id)
        return session
    except Exception as e:
        logger.warning(f"Browserbase session creation failed: {e}")
        return None


async def _connect_browser(p) -> tuple[object, str]:
    """Connect to a remote (Browserbase) or local browser. Returns (browser, mode).

    Mode is one of: "browserbase", "local-fallback".

    Primary path: Browserbase. Hosted Chrome with residential proxies + stealth
    posture. Handles paywall bot-detection that local Playwright trips
    (Bloomberg confirmed working, expect similar for WSJ/FT/NYT once auth
    cookies are stored in a Browserbase context).

    Fallback: local headless Chrome + cookie injection. Used if Browserbase is
    misconfigured/unreachable. Same fragile behavior as before but at least
    keeps pulse running.
    """
    session = _create_browserbase_session()
    if session is not None:
        try:
            browser = await p.chromium.connect_over_cdp(session.connect_url)
            logger.info(f"Connected to Browserbase session {session.id} "
                        f"(context_id={'set' if BROWSERBASE_CONTEXT_ID else 'none'})")
            if browser.contexts:
                await block_heavy_requests(browser.contexts[0])
            return browser, "browserbase"
        except Exception as e:
            logger.warning(f"Browserbase CDP connect failed: {e}; falling back to local")

    # Local fallback
    logger.warning("Using local headless Chrome with cookie injection (Browserbase unavailable)")
    browser = await p.chromium.launch(
        headless=True,
        channel="chrome",
        args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
    )
    return browser, "local-fallback"


async def _try_archive_ph(context, original_url: str) -> str:
    """Last-resort fetch via archive.ph cached snapshot.

    Called when direct fetch returns < MIN_BODY_LEN chars (paywall, bot block).
    archive.ph blocks raw HTTP scrapers but allows real browsers, so this uses
    the Browserbase context's browser.

    Returns extracted text (>= 200 chars) on success, empty string on failure.
    """
    from urllib.parse import urlparse as _up, urlunparse as _uu
    parsed = _up(original_url)
    # Strip query + fragment — archive.ph indexes the canonical URL
    clean_url = _uu((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))
    archive_search = f"https://archive.ph/newest/{clean_url}"

    page = None
    try:
        page = await context.new_page()
        # archive.ph "newest" redirects to the latest snapshot; on a long fetch
        # we cap at 25s — archived pages render fast.
        await page.goto(archive_search, wait_until="domcontentloaded", timeout=25000)
        await page.wait_for_timeout(3500)
        final_url = page.url
        # If archive.ph couldn't find a snapshot, the URL stays on archive.ph/<path>
        # or hits a "no archived versions" page. Snapshot pages have short hash
        # URLs like archive.ph/abc12 or archive.ph/wip/... (in-progress).
        if "archive.ph" not in final_url:
            return ""  # navigated somewhere unexpected
        # Detect "no snapshot" page
        body_text = await page.evaluate("document.body ? document.body.innerText.slice(0,400) : ''")
        if "no archived versions" in body_text.lower() or "no snapshots" in body_text.lower():
            return ""
        # Detect captcha
        if "captcha" in body_text.lower() or "are you human" in body_text.lower():
            return ""
        html = await page.content()
        text = _extract_article_text(html)
        return text if len(text) >= 200 else ""
    except Exception as e:
        logger.warning(f"  archive.ph fetch failed for {original_url[:60]}: {type(e).__name__}")
        return ""
    finally:
        if page is not None:
            try: await page.close()
            except Exception: pass


# ── Paywall auth probe ─────────────────────────────────────────────────
# Sites the Browserbase context should be logged into. Expired cookies
# don't fail loudly — thin fetches just drift to the archive.ph fallback —
# so each run checks the homepages directly and records the result for
# the pipeline health report. Markers match against lowercased body text;
# a site is logged_out only when ALL logged-out markers are present.
PAYWALL_AUTH_SITES = [
    # (site, url, logged_out_markers, logged_in_markers)
    ("nytimes.com", "https://www.nytimes.com/", ["log in", "subscribe for"], []),
    ("ft.com", "https://www.ft.com/", ["sign in"], ["myft", "my account"]),
    ("wsj.com", "https://www.wsj.com/", ["sign in"], ["sign out"]),
]


async def _check_paywall_auth(context) -> list[dict]:
    """Probe login state for subscription sites in the Browserbase context.

    Returns [{site, status, detail}] with status logged_in / logged_out /
    unknown. A page under 500 chars didn't render → unknown. A rendered
    page with a logged-in marker, or without the full logged-out marker
    set, counts as logged_in."""
    rows: list[dict] = []
    for site, url, out_markers, in_markers in PAYWALL_AUTH_SITES:
        page = None
        try:
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
            await page.wait_for_timeout(4000)
            text = (await page.inner_text("body")).lower()
            if len(text) < 500:
                # slow render (nytimes.com read as len=0 on 2026-09-19 while
                # logged in): reload once and wait longer before calling it unknown
                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                await page.wait_for_timeout(10000)
                text = (await page.inner_text("body")).lower()
            hits_out = [m for m in out_markers if m in text]
            hits_in = [m for m in in_markers if m in text]
            if len(text) < 500:
                status = "unknown"
            elif hits_in:
                status = "logged_in"
            elif len(hits_out) == len(out_markers):
                status = "logged_out"
            else:
                status = "logged_in"
            detail = f"in={hits_in} out={hits_out} len={len(text)}"
        except Exception as e:
            status, detail = "unknown", f"{type(e).__name__}: {e}"[:200]
        finally:
            if page is not None:
                try: await page.close()
                except Exception: pass
        logger.info(f"  AUTH {site}: {status} ({detail[:100]})")
        rows.append({"site": site, "status": status, "detail": detail})
    return rows


async def _enrich_batch(items: list[dict], dry_run: bool = False
                        ) -> tuple[dict[str, dict], list[dict]]:
    """Fetch full text + outbound hyperlinks for a batch of items.

    Returns ({item_id: {"body": str, "links": list[dict], "mode": str}},
    paywall_auth_rows). Items where body extraction failed are omitted
    entirely. Items where body succeeded but link extraction returned
    nothing get an empty links list. mode is "direct" or "archive"."""
    results: dict[str, dict] = {}
    blocked_pages = 0
    auth_rows: list[dict] = []

    async with async_playwright() as p:
        browser, mode = await _connect_browser(p)

        if mode == "browserbase":
            try:
                auth_rows = await _check_paywall_auth(browser.contexts[0])
            except Exception as e:
                logger.warning(f"paywall auth probe failed: {e}")

        reconnects = 0
        for item in items:
            url = item["url"]
            item_id = item["id"]
            title = item.get("title", "")[:60]

            parsed = urlparse(url)
            # removeprefix, not lstrip: lstrip("www.") strips any leading w or dot, so
            # www.wsj.com became "sj.com" and WSJ never matched READER_HOSTS (16-21 Oct 2026)
            domain = parsed.netloc.lower().removeprefix("www.")
            if any(domain == skip or domain.endswith("." + skip) for skip in SKIP_DOMAINS):
                logger.info(f"  SKIP {domain}: {title}")
                continue

            if READER_URL and READER_TOKEN and any(domain == h or domain.endswith("." + h) for h in READER_HOSTS):
                text, _rt = _reader_fetch(url)
                await asyncio.sleep(READER_GAP_SECONDS)
                if text:
                    results[item_id] = {"body": text[:8000], "links": [], "mode": "server-chrome"}
                    logger.info(f"  OK-READER ({len(text)}c) {domain}: {title}")
                    continue
                # thin or failed Reader read: fall through to Browserbase (+ archive.ph) below
                logger.info(f"  THIN-READER {domain}: {title} — trying Browserbase")

            if mode == "browserbase" and (not browser.is_connected() or not browser.contexts):
                # The Browserbase session ended (lifetime reached or closed remotely). Open a
                # new one instead of failing every remaining item (21 of 300 on 21 Oct 2026).
                if reconnects >= 2:
                    logger.warning(f"  FAIL {url[:60]}: Browserbase session gone, reconnect limit reached")
                    continue
                reconnects += 1
                logger.warning(f"Browserbase session gone after {len(results)} results; reconnecting ({reconnects}/2)")
                try:
                    await browser.close()
                except Exception:
                    pass
                release_browserbase_sessions()
                browser, mode = await _connect_browser(p)

            page = None
            context = None
            try:
                if mode == "browserbase":
                    # Use the persistent auth context but spawn a fresh page per
                    # URL — sharing a single page across many gotos caused a
                    # navigation cascade where a Bloomberg redirect to
                    # chrome-error:// poisoned the page state for subsequent
                    # URLs ("interrupted by another navigation"). A new page
                    # per URL is fully isolated.
                    context = browser.contexts[0]
                    page = await context.new_page()
                else:
                    # Local fallback: spawn per-URL context with cookies
                    cookies = _get_cookies(url)
                    context = await browser.new_context(
                        user_agent=(
                            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/147.0.0.0 Safari/537.36"
                        ),
                        java_script_enabled=True,
                    )
                    if cookies:
                        await context.add_cookies(cookies)
                    page = await context.new_page()

                await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                # Browserbase sometimes needs longer for JS-rendered content to
                # stabilize (Bloomberg, FT). 4s is the sweet spot per testing.
                await page.wait_for_timeout(4000 if mode == "browserbase" else 2000)

                html = await page.content()

                text = _extract_article_text(html)
                if _is_blocked_page(text):
                    # a bot check or access-denied page is not an article (Bloomberg's
                    # "Are you a robot?" page was stored as a 654-char body 143 times in the
                    # week to 16 Oct 2026); treat as thin so the fallback runs
                    logger.info(f"  BLOCKED ({len(text)}c) {domain}: {text[:60]!r}")
                    blocked_pages += 1
                    text = ""
                # NEW 2026-06-08: also pull outbound hyperlinks from
                # inside the article body. Used by the synth pipeline as
                # secondary references the writer can cite.
                links = _extract_article_links(html, url)

                if len(text) < 200:
                    # Try archive.ph fallback (Browserbase only — local Chrome
                    # would be blocked by archive.ph). Catches paywalled sites
                    # we don't subscribe to (Atlantic, New Yorker preview-only,
                    # niche trades, etc.) since archive.ph caches them.
                    if mode == "browserbase":
                        logger.info(f"  THIN ({len(text)}c) {domain} — trying archive.ph…")
                        archive_text = await _try_archive_ph(context, url)
                        if archive_text:
                            archive_text = archive_text[:8000]
                            results[item_id] = {"body": archive_text,
                                                "links": links,
                                                "mode": "archive"}
                            logger.info(f"  OK-ARCHIVE ({len(archive_text)}c, "
                                        f"{len(links)} links) {domain}: {title}")
                            await asyncio.sleep(1.5)
                            continue
                    logger.info(f"  THIN ({len(text)}c) {domain}: {title}")
                    continue

                # Cap at 8000 chars — enough for synthesis, not a memory hog
                text = text[:8000]
                results[item_id] = {"body": text, "links": links,
                                    "mode": "direct"}
                logger.info(f"  OK ({len(text)}c, {len(links)} links) {domain}: {title}")

                # Brief pause between requests to the same domain
                await asyncio.sleep(1.5)

            except Exception as e:
                logger.warning(f"  FAIL {url[:60]}: {e}")
            finally:
                # Always close the per-URL page to release the slot.
                # For local mode also close the per-URL context.
                if page is not None:
                    try: await page.close()
                    except Exception: pass
                if mode != "browserbase" and context is not None:
                    try: await context.close()
                    except Exception: pass

        await browser.close()

    if blocked_pages:

        logger.info(f"blocked pages (bot check / access denied), not stored: {blocked_pages}")

    return results, auth_rows


def _update_db(conn: sqlite3.Connection,
                enriched: dict[str, dict]) -> int:
    """Write enriched bodies AND outbound links back to pulse.db.

    enriched value is a dict {"body": str, "links": list[dict]}. The
    links column is stored as JSON. Skips columns the DB doesn't
    have (e.g., older deployments without the enrich_links column)."""
    import json as _json
    cols = {r[1] for r in conn.execute("PRAGMA table_info(items)").fetchall()}
    if "enrich_mode" not in cols:
        # direct vs archive.ph fallback — lets the health report spot a
        # subscribed domain drifting to 100% fallback (expired cookies)
        try:
            conn.execute("ALTER TABLE items ADD COLUMN enrich_mode TEXT")
            cols.add("enrich_mode")
        except sqlite3.OperationalError:
            pass
    has_links_col = "enrich_links" in cols
    has_mode_col = "enrich_mode" in cols
    updated = 0
    for item_id, payload in enriched.items():
        body = payload.get("body", "") if isinstance(payload, dict) else payload
        links = payload.get("links", []) if isinstance(payload, dict) else []
        emode = payload.get("mode") if isinstance(payload, dict) else None
        sets, vals = ["body = ?"], [body]
        if has_links_col:
            sets.append("enrich_links = ?")
            vals.append(_json.dumps(links) if links else None)
        if has_mode_col and emode:
            sets.append("enrich_mode = ?")
            vals.append(emode)
        conn.execute(
            f"UPDATE items SET {', '.join(sets)} WHERE id = ?",
            (*vals, item_id),
        )
        updated += 1
    conn.commit()
    return updated


def _save_auth_status(conn: sqlite3.Connection, rows: list[dict]) -> None:
    """Record paywall login-state checks for the pipeline health report."""
    from datetime import datetime, timezone
    conn.execute(
        "CREATE TABLE IF NOT EXISTS paywall_auth ("
        "site TEXT, checked_at TEXT, status TEXT, detail TEXT)"
    )
    now = datetime.now(timezone.utc).isoformat()
    for r in rows:
        conn.execute(
            "INSERT INTO paywall_auth (site, checked_at, status, detail) "
            "VALUES (?, ?, ?, ?)",
            (r["site"], now, r["status"], r["detail"]),
        )
    conn.commit()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=int, default=36)
    parser.add_argument("--limit", type=int, default=150)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    logger.info(f"=== PULSE ARTICLE ENRICHMENT (last {args.hours}h, limit {args.limit}) ===")
    t0 = time.time()

    conn = _get_db()
    items = _get_items_to_enrich(conn, args.hours, args.limit)
    logger.info(f"Found {len(items)} items needing enrichment")

    if not items:
        logger.info("Nothing to enrich.")
        return

    try:
        enriched, auth_rows = asyncio.run(_enrich_batch(items, dry_run=args.dry_run))
    finally:
        release_browserbase_sessions()

    if auth_rows:
        logger.info("Paywall auth: " + ", ".join(
            f"{r['site']}={r['status']}" for r in auth_rows))

    if args.dry_run:
        logger.info(f"Dry run — would update {len(enriched)} items")
    else:
        updated = _update_db(conn, enriched)
        logger.info(f"Updated {updated} items in pulse.db")
        if auth_rows:
            _save_auth_status(conn, auth_rows)

    elapsed = time.time() - t0
    logger.info(f"Enrichment complete in {elapsed:.0f}s — {len(enriched)}/{len(items)} items enriched")


if __name__ == "__main__":
    main()
