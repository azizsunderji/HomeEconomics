"""Mirror the substack.com-hosted competitor feeds, and every OPML feed, from the droplet.

Substack's own domain answers HTTP 403 to GitHub Actions and to Browserbase, so
17 of the 45 configured newsletters never produced an item (every run since at
least 2026-06-18). The droplet is not blocked. This script fetches each feed
whose host ends in .substack.com and writes it to FEEDS_DIR/<slug>.xml, which
Caddy serves at https://noon.homeeconomics.us/feeds/<slug>.xml; the collector
(collectors/rss_substacks.py) reads the mirror first when SUBSTACK_MIRROR_BASE
is set. Runs hourly from noon-feeds.timer. A failed fetch keeps the previous
file; index.json records the status and time of every feed.

2026-09-05: also mirrors every feed in the RSS OPML (pulse/data/Feeds.opml) as
f_<sha1(xmlUrl)[:12]>.xml. The RSS collector (collectors/rss_feeds.py) fetches
directly first and reads the mirror only when a feed answers non-200 from
GitHub Actions (14 did, among them the housing journals and Inman). Three
feeds block the droplet too (Century 21, both Wiley journals) and stay dark.

2026-09-08: Google News section searches (GNEWS_SEARCHES) are published as plain
RSS files gn_<slug>.xml with every link decoded to the publisher's URL (the
googlenewsdecoder needs Google, which GitHub Actions cannot reach). The OPML
lists the mirror URL directly, so the RSS collector treats it as an ordinary
feed. First use: the Journal's real estate section, which has no RSS feed and
which Brave Search does not index. Decoded links are cached in gnews_cache.json.

Fetches with urllib on purpose: from this droplet Cloudflare answers httpx with a
bot challenge (403, cf-mitigated: challenge) but serves urllib and curl the feed.

2026-09-09: Wiley's journal feeds (Real Estate Economics, Journal of Regional Science)
answer 403 from everywhere, so CROSSREF_JOURNALS builds cr_<slug>.xml from the Crossref
API (newest 25 works by publication date, DOI links, abstract as description when
Crossref carries one). The OPML lists those mirror URLs under the journals' old titles.

2026-12-19 (owner: more regional, think-tank and ideological sources, "no reason you should be hitting blocks; we've
got IPRoyal"): FETCH_ROUTES names the hosts that plain urllib cannot read. "cffi" fetches with curl_cffi
(impersonate="chrome") straight from this server; "cffi_proxy" does the same through the IPRoyal proxy on
127.0.0.1:3128 (one fixed IP, so requests to the same host are spaced PROXY_GAP_S apart). Every other host still
uses urllib. The OPML keeps the publisher's own feed URL for these feeds: GitHub Actions reads it directly when it
can and otherwise falls back to this mirror's f_<sha1> copy, so no OPML change is needed per route. More Google
News searches (GNEWS_SEARCHES) cover publishers with no readable feed.
"""
from __future__ import annotations

import hashlib
import html
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from config import COMPETITOR_SUBSTACKS  # noqa: E402
from collectors.rss_feeds import parse_opml, DEFAULT_OPML_PATH  # noqa: E402

# (file slug, feed title, Google News query). Newest GNEWS_MAX items are decoded per run.
GNEWS_SEARCHES = [
    ("wsj-real-estate", "WSJ > Real Estate (via Google News)", "site:wsj.com/real-estate"),
    # 2026-09-21: urban.org answers 403 to this server and GitHub Actions and has no usable RSS. Covers the
    # research behind the owner's Housing Finance Policy Update and Housing and Communities Policy Update emails.
    ("urban-institute-housing", "Urban Institute: housing research (via Google News)",
     "site:urban.org housing OR mortgage OR homeownership OR renters OR zoning when:14d"),

    # 6 Dec 2026: Inman (www.inman.com/feed) and City Limits (citylimits.org/feed/) answer every hourly fetch with a
    # Cloudflare challenge (HTTP 403, cf-mitigated: challenge) for every user agent and alternate feed URL, from this
    # server and GitHub Actions alike (Inman last fetched OK 2 Nov, City Limits 16 Sep). Google News site searches
    # carry their headlines and decoded article links instead; the OPML points at these mirror files.
    ("inman", "Inman (via Google News)", "site:inman.com when:14d"),
    ("city-limits", "City Limits (via Google News)", "site:citylimits.org when:14d"),
    # 15 Dec 2026 (owner: New York sources for a New York section): both answer 403 to this server.
    ("new-york-yimby", "New York YIMBY (via Google News)", "site:newyorkyimby.com when:7d"),
    ("nyu-furman-center", "NYU Furman Center (via Google News)", "site:furmancenter.org when:30d"),
]

# 19 Dec 2026 (owner: more regional, think-tank and left/right voices): publishers whose own feed is unreadable
# (bizjournals, Axios Local, the big dailies, Mercatus, ...) or whose site-wide feed is mostly off-topic and has no
# housing tag feed. Housing-keyword Google News site searches, newest 7 days; the OPML lists the gn_<slug>.xml
# mirror under the publication's own name.
_HOUSING_TERMS = 'housing OR rent OR "real estate" OR zoning OR apartments OR mortgage OR homebuilder OR "home prices"'
_GN_SITES = [
    ("aei", "AEI", "aei.org"),
    ("cato", "Cato Institute", "cato.org"),
    ("mercatus", "Mercatus Center", "mercatus.org"),
    ("niskanen", "Niskanen Center", "niskanencenter.org"),
    ("pacific-legal", "Pacific Legal Foundation", "pacificlegal.org"),
    ("washington-policy-center", "Washington Policy Center", "washingtonpolicy.org"),
    ("illinois-policy", "Illinois Policy Institute", "illinoispolicy.org"),
    ("the-nation", "The Nation", "thenation.com"),
    ("in-these-times", "In These Times", "inthesetimes.com"),
    ("american-prospect", "The American Prospect", "prospect.org"),
    ("jacobin", "Jacobin", "jacobin.com"),
    ("planetizen", "Planetizen", "planetizen.com"),
    ("orange-county-register", "Orange County Register", "ocregister.com"),
    ("publicola", "PubliCola", "publicola.com"),
    ("the-stranger", "The Stranger", "thestranger.com"),
    ("puget-sound-business-journal", "Puget Sound Business Journal", "bizjournals.com/seattle"),
    ("axios-seattle", "Axios Seattle", "axios.com/local/seattle"),
    ("atlanta-journal-constitution", "Atlanta Journal-Constitution", "ajc.com"),
    ("saportareport", "SaportaReport", "saportareport.com"),
    ("atlanta-business-chronicle", "Atlanta Business Chronicle", "bizjournals.com/atlanta"),
    ("dallas-morning-news", "Dallas Morning News", "dallasnews.com/business/real-estate"),
    ("dallas-business-journal", "Dallas Business Journal", "bizjournals.com/dallas"),
    ("houston-chronicle", "Houston Chronicle", "houstonchronicle.com/business/real-estate"),
    ("houston-business-journal", "Houston Business Journal", "bizjournals.com/houston"),
    ("wlrn", "WLRN", "wlrn.org"),
    ("south-florida-business-journal", "South Florida Business Journal", "bizjournals.com/southflorida"),
    ("florida-phoenix", "Florida Phoenix", "floridaphoenix.com"),
    ("arizona-republic", "Arizona Republic", "azcentral.com/story/money/real-estate"),
    ("phoenix-business-journal", "Phoenix Business Journal", "bizjournals.com/phoenix"),
    ("arizona-mirror", "Arizona Mirror", "azmirror.com"),
    ("austin-american-statesman", "Austin American-Statesman", "statesman.com/business/real-estate"),
    ("austin-business-journal", "Austin Business Journal", "bizjournals.com/austin"),
    ("axios-austin", "Axios Austin", "axios.com/local/austin"),
    ("denverite", "Denverite", "denverite.com"),
    ("colorado-sun", "Colorado Sun", "coloradosun.com"),
    ("businessden", "BusinessDen", "businessden.com"),
    ("denver-business-journal", "Denver Business Journal", "bizjournals.com/denver"),
    ("crains-chicago-business", "Crain's Chicago Business", "chicagobusiness.com"),
    ("block-club-chicago", "Block Club Chicago", "blockclubchicago.org"),
    ("boston-globe", "Boston Globe", "bostonglobe.com/metro"),
    ("boston-business-journal", "Boston Business Journal", "bizjournals.com/boston"),
    ("sf-chronicle", "San Francisco Chronicle", "sfchronicle.com/realestate"),
    ("mission-local", "Mission Local", "missionlocal.org"),
    ("the-oaklandside", "The Oaklandside", "oaklandside.org"),
    ("calmatters-housing", "CalMatters", "calmatters.org/housing"),
    ("voice-of-san-diego", "Voice of San Diego", "voiceofsandiego.org"),
    ("san-diego-union-tribune", "San Diego Union-Tribune", "sandiegouniontribune.com"),
]
_GN_SLOW = {"mercatus", "axios-seattle", "arizona-mirror"}   # publish a housing item every few weeks: 30-day window
GNEWS_SEARCHES += [(slug, title, f"site:{site} ({_HOUSING_TERMS}) when:{'30d' if slug in _GN_SLOW else '7d'}")
                   for slug, title, site in _GN_SITES]
GNEWS_MAX = 25

# (file slug, feed title, ISSN). Feed title must match the OPML entry: run_pipeline.py's
# housing-journal set and the health report's journal probe match on it.
CROSSREF_JOURNALS = [
    ("real-estate-economics", "Wiley: Real Estate Economics: Table of Contents", "1080-8620"),
    ("journal-of-regional-science", "Journal of Regional Science", "0022-4146"),
]
CROSSREF_ROWS = 25
CROSSREF_MAILTO = "aziz@home-economics.us"

# (file slug, feed title, listing page, host). Sites with no RSS that answer 403 to plain clients
# (urban.org blocks this server, GitHub Actions and Google News does not index it). Read through
# Browserbase at most once per BROWSER_EVERY_HOURS; article text is cached, so each article is
# visited once. 2026-09-21: How Housing Matters, the owner's Urban Institute housing newsletter.
BROWSER_LISTINGS = [
    ("urban-housing-matters", "Urban Institute: How Housing Matters",
     "https://housingmatters.urban.org/", "housingmatters.urban.org"),
]
BROWSER_EVERY_HOURS = 20

# (file slug, feed title, sitemap URL, article path prefix). Sites with no usable RSS whose pages answer plain
# requests: the newest SITEMAP_MAX article URLs by <lastmod> are fetched (once each, cached) and published as
# sm_<slug>.xml with title, date and body text. 2026-09-24: ResiClub (beehiiv; no feed, emails carry only
# link.mail.beehiiv.com tracking links that answer 403 to the link resolver, so briefs could not cite it).
SITEMAP_SITES = [
    ("resiclub", "ResiClub", "https://www.resiclubanalytics.com/sitemap.xml", "https://www.resiclubanalytics.com/p/"),
]
SITEMAP_MAX = 25
BROWSER_MAX_NEW = 8

# host (matches the host and its subdomains) -> route, for feeds that answer plain urllib with 403 or a bot challenge.
FETCH_ROUTES = {
    # curl_cffi from this server (urllib gets 403 or a bot page; a Chrome TLS fingerprint passes)
    "feeds.mcclatchy.com": "cffi", "urbanland.uli.org": "cffi", "pioneerinstitute.org": "cffi",
    # curl_cffi through the IPRoyal proxy (blocked from this server's own address)
    "seattletimes.com": "cffi_proxy", "windermere.com": "cffi_proxy",
    "candysdirt.com": "cffi_proxy",
}
PROXY_URL = "http://127.0.0.1:3128"
PROXY_GAP_S = 3.0   # minimum seconds between two requests to the same routed host (the proxy is one fixed IP)
_routed_last: dict[str, float] = {}


def _route_for(url: str) -> str | None:
    host = (urlsplit(url).hostname or "").lower()
    for h, route in FETCH_ROUTES.items():
        if host == h or host.endswith("." + h):
            return route
    return None


def fetch_feed(url: str, headers: dict) -> tuple[int, bytes]:
    """(status, body). urllib by default (raises on HTTP errors); curl_cffi for hosts in FETCH_ROUTES."""
    route = _route_for(url)
    if route is None:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=25) as r:
            return r.status, r.read()
    from curl_cffi import requests as cffi_requests
    host = (urlsplit(url).hostname or "").lower()
    wait = PROXY_GAP_S - (time.time() - _routed_last.get(host, 0.0))
    if wait > 0:
        time.sleep(wait)
    _routed_last[host] = time.time()
    proxies = {"http": PROXY_URL, "https": PROXY_URL} if route == "cffi_proxy" else None
    r = cffi_requests.get(url, impersonate="chrome", timeout=30, proxies=proxies)
    _routed_last[host] = time.time()
    return r.status_code, r.content


FEEDS_DIR = Path(os.environ.get("NOON_FEEDS_DIR", "/home/aziz/work/noon/feeds"))
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0 Safari/537.36 NewsAtNoon/1.0")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("noon.feeds")


def opml_slug(feed_url: str) -> str:
    """Mirror file name for an OPML feed; rss_feeds.py computes the same."""
    return "f_" + hashlib.sha1(feed_url.strip().encode()).hexdigest()[:12]


def _gnews_feed(slug: str, title: str, query: str, cache: dict) -> tuple[bool, str]:
    """Fetch a Google News RSS search, decode its links, write gn_<slug>.xml. Returns (ok, note)."""
    import feedparser
    from urllib.parse import quote
    from googlenewsdecoder import new_decoderv1
    url = f"https://news.google.com/rss/search?q={quote(query)}&hl=en-US&gl=US&ceid=US:en"
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=25) as r:
        raw = r.read()
    parsed = feedparser.parse(raw)
    entries = list(parsed.entries)[:GNEWS_MAX]
    out_items, decoded_now = [], 0
    for e in entries:
        link = e.get("link", "")
        real = cache.get(link)
        if not real and "news.google.com" in link:
            try:
                res = new_decoderv1(link, interval=1)
                real = res.get("decoded_url") if res.get("status") else None
                decoded_now += 1
            except Exception as ex:  # noqa: BLE001
                log.warning(f"gnews decode failed: {ex}")
                real = None
            if real:
                cache[link] = real
        if not real:
            continue
        if len((e.get("title") or "").rsplit(" - ", 1)[0].split()) < 3:
            continue  # section index pages ("Urban Wire", "Press Releases"), not articles
        t = html.escape((e.get("title") or "").rsplit(" - ", 1)[0].strip())
        d = html.escape(e.get("published") or "")
        desc = html.escape(re.sub(r"<[^>]+>", "", e.get("summary") or "")[:500])
        out_items.append(f"<item><title>{t}</title><link>{html.escape(real)}</link><guid>{html.escape(real)}</guid>"
                         f"<pubDate>{d}</pubDate><description>{desc}</description></item>")
    xml = ("<?xml version=\"1.0\" encoding=\"UTF-8\"?><rss version=\"2.0\"><channel>"
           f"<title>{html.escape(title)}</title><link>https://noon.homeeconomics.us/feeds/gn_{slug}.xml</link>"
           f"<description>Google News search: {html.escape(query)}; links decoded on the droplet</description>"
           + "".join(out_items) + "</channel></rss>").encode()
    tmp = FEEDS_DIR / f"gn_{slug}.xml.tmp"
    tmp.write_bytes(xml)
    os.chmod(tmp, 0o644)
    tmp.replace(FEEDS_DIR / f"gn_{slug}.xml")
    return bool(out_items), f"{len(entries)} entries, {len(out_items)} with decoded links ({decoded_now} decoded this run)"


def _crossref_feed(slug: str, title: str, issn: str) -> tuple[bool, str]:
    """Build cr_<slug>.xml from Crossref's works list for one journal. Returns (ok, note)."""
    from email.utils import format_datetime
    from datetime import datetime as _dt
    from config import is_non_paper_title
    url = (f"https://api.crossref.org/journals/{issn}/works?sort=published&order=desc"
           f"&rows={CROSSREF_ROWS}&mailto={CROSSREF_MAILTO}")
    req = urllib.request.Request(url, headers={
        "User-Agent": f"NewsAtNoon/1.0 (https://noon.homeeconomics.us; mailto:{CROSSREF_MAILTO})",
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read())
    works = data.get("message", {}).get("items", []) or []
    out_items, skipped = [], 0
    for w in works:
        t = " ".join(((w.get("title") or [""])[0] or "").split())
        doi = w.get("DOI") or ""
        if not t or not doi or is_non_paper_title(t):
            skipped += 1
            continue
        parts = ((w.get("published") or w.get("issued") or {}).get("date-parts") or [[]])[0]
        try:
            y, m, d = (list(parts) + [1, 1])[:3]
            pub = format_datetime(_dt(int(y), int(m), int(d), tzinfo=timezone.utc))
        except Exception:  # noqa: BLE001
            pub = ""
        abstract = re.sub(r"<[^>]+>", " ", w.get("abstract") or "")
        abstract = " ".join(html.unescape(abstract).split())[:2000]
        authors = ", ".join(
            " ".join(x for x in (a.get("given"), a.get("family")) if x)
            for a in (w.get("author") or [])[:6]
        )
        link = f"https://doi.org/{doi}"
        out_items.append(
            f"<item><title>{html.escape(t)}</title><link>{html.escape(link)}</link>"
            f"<guid isPermaLink=\"true\">{html.escape(link)}</guid>"
            + (f"<pubDate>{pub}</pubDate>" if pub else "")
            + (f"<author>{html.escape(authors)}</author>" if authors else "")
            + f"<description>{html.escape(abstract)}</description></item>"
        )
    xml = ("<?xml version=\"1.0\" encoding=\"UTF-8\"?><rss version=\"2.0\"><channel>"
           f"<title>{html.escape(title)}</title><link>https://noon.homeeconomics.us/feeds/cr_{slug}.xml</link>"
           f"<description>Crossref works for ISSN {issn}, newest first; built on the droplet</description>"
           + "".join(out_items) + "</channel></rss>").encode()
    tmp = FEEDS_DIR / f"cr_{slug}.xml.tmp"
    tmp.write_bytes(xml)
    os.chmod(tmp, 0o644)
    tmp.replace(FEEDS_DIR / f"cr_{slug}.xml")
    return bool(out_items), f"{len(works)} works, {len(out_items)} items ({skipped} non-papers skipped)"


def _browser_feed(slug: str, title: str, listing: str, host: str, cache: dict) -> tuple[bool, str]:
    """Read a listing page and its new articles through Browserbase, write bb_<slug>.xml. Returns (ok, note)."""
    from email.utils import format_datetime
    from browserbase import Browserbase
    from playwright.sync_api import sync_playwright
    env = dict(os.environ)
    sec = Path.home() / ".secrets/browserbase.env"
    if sec.exists():
        for line in sec.read_text().splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1); env.setdefault(k.strip(), v.strip().strip('"'))
    js_links = ("() => JSON.stringify([...document.querySelectorAll('a[href]')].map(a => "
                "[a.href.split('#')[0].split('?')[0], (a.innerText||'').trim().replace(/\\s+/g,' ')]))")
    js_body = ("() => JSON.stringify({text: [...document.querySelectorAll('article p, main p')].map(e => e.innerText.trim())"
               ".filter(t => t.length > 45).join('\\n'), date: (document.querySelector('meta[property=\"article:published_time\"]')||{}).content"
               " || (document.querySelector('time')||{}).innerText || ''})")
    bb = Browserbase(api_key=env["BROWSERBASE_API_KEY"])
    sess = bb.sessions.create(project_id=env["BROWSERBASE_PROJECT_ID"],
                              browser_settings={"context": {"id": env["BROWSERBASE_CONTEXT_ID"], "persist": True}})
    new = 0
    try:
        with sync_playwright() as pw:
            b = pw.chromium.connect_over_cdp(sess.connect_url, timeout=90000)
            pg = b.contexts[0].pages[0] if b.contexts[0].pages else b.contexts[0].new_page()
            pg.goto(listing, wait_until="domcontentloaded", timeout=90000)
            pg.wait_for_timeout(6000)
            order = []
            for href, text in json.loads(pg.evaluate(js_links)):
                # an article link: on the host, below the root, with a headline-length anchor
                if urlsplit(href).netloc == host and urlsplit(href).path.strip("/") and len(text) > 25 and href not in order:
                    order.append(href)
                    cache.setdefault(href, {"title": text, "first_seen": datetime.now(timezone.utc).isoformat()})
            for href in [h for h in order if "body" not in cache[h]][:BROWSER_MAX_NEW]:
                try:
                    pg.goto(href, wait_until="domcontentloaded", timeout=90000)
                    pg.wait_for_timeout(3500)
                    d = json.loads(pg.evaluate(js_body))
                    cache[href].update(body=d["text"][:8000], date=d["date"].strip()[:40])
                    new += 1
                except Exception as ex:  # noqa: BLE001
                    log.warning(f"{title}: {href}: {ex}")
            b.close()
    finally:
        try:
            bb.sessions.update(sess.id, project_id=env["BROWSERBASE_PROJECT_ID"], status="REQUEST_RELEASE")
        except Exception:  # noqa: BLE001
            pass
    items = []
    for href in order:
        c = cache[href]
        if len(c.get("body") or "") < 300:
            continue
        when = None
        for fmt in ("%B %d, %Y", "%b %d, %Y"):
            try:
                when = datetime.strptime(c.get("date", ""), fmt).replace(hour=12, tzinfo=timezone.utc)
                break
            except ValueError:
                pass
        if when is None:
            try:
                when = datetime.fromisoformat(c.get("date", "").replace("Z", "+00:00"))
            except ValueError:
                when = datetime.fromisoformat(c["first_seen"])  # no date on the page: first time this server saw it
        items.append(f"<item><title>{html.escape(c['title'])}</title><link>{html.escape(href)}</link>"
                     f"<guid>{html.escape(href)}</guid><pubDate>{format_datetime(when)}</pubDate>"
                     f"<description>{html.escape(c['body'])}</description></item>")
    xml = ("<?xml version=\"1.0\" encoding=\"UTF-8\"?><rss version=\"2.0\"><channel>"
           f"<title>{html.escape(title)}</title><link>{html.escape(listing)}</link>"
           f"<description>Built on the noon server through Browserbase from {html.escape(listing)}</description>"
           + "".join(items) + "</channel></rss>").encode()
    tmp = FEEDS_DIR / f"bb_{slug}.xml.tmp"
    tmp.write_bytes(xml)
    os.chmod(tmp, 0o644)
    tmp.replace(FEEDS_DIR / f"bb_{slug}.xml")
    return bool(items), f"{len(order)} listed, {len(items)} in feed ({new} articles read this run)"


def _sitemap_feed(slug: str, title: str, sitemap: str, prefix: str, cache: dict) -> tuple[bool, str]:
    """Newest article pages from a sitemap -> sm_<slug>.xml. Returns (ok, note)."""
    import xml.etree.ElementTree as ET
    from email.utils import format_datetime
    req = urllib.request.Request(sitemap, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        root = ET.fromstring(r.read())
    ns = {"s": "http://www.sitemaps.org/schemas/sitemap/0.9"}
    pages = []
    for u in root.findall("s:url", ns):
        loc = (u.findtext("s:loc", default="", namespaces=ns) or "").strip()
        mod = (u.findtext("s:lastmod", default="", namespaces=ns) or "").strip()
        if loc.startswith(prefix):
            pages.append((mod, loc))
    pages.sort(reverse=True)
    newest = [loc for _, loc in pages[:SITEMAP_MAX]]
    fetched = 0
    for loc in newest:
        if loc in cache:
            continue
        try:
            with urllib.request.urlopen(urllib.request.Request(loc, headers={"User-Agent": UA}), timeout=30) as r:
                page = r.read().decode("utf-8", "replace")
            def meta(prop):
                m = re.search(r'<meta[^>]+(?:property|name)="%s"[^>]+content="([^"]*)"' % re.escape(prop), page)
                return html.unescape(m.group(1)) if m else ""
            paras = [re.sub(r"<[^>]+>", "", x) for x in re.findall(r"<p[^>]*>(.*?)</p>", page, re.S)]
            body = "\n".join(html.unescape(t).strip() for t in paras if len(t.strip()) > 40)
            cache[loc] = {"title": meta("og:title") or meta("twitter:title"), "date": meta("article:published_time"),
                          "body": body[:8000], "fetched": datetime.now(timezone.utc).isoformat()}
            fetched += 1
            time.sleep(2)
        except Exception as ex:  # noqa: BLE001
            log.warning(f"{title}: {loc}: {ex}")
    items = []
    for loc in newest:
        c = cache.get(loc)
        if not c or not c["title"] or len(c["body"]) < 300:
            continue
        try:
            when = datetime.fromisoformat(c["date"].replace("Z", "+00:00"))
        except ValueError:
            when = datetime.fromisoformat(c["fetched"])
        items.append(f"<item><title>{html.escape(c['title'])}</title><link>{html.escape(loc)}</link><guid>{html.escape(loc)}</guid>"
                     f"<pubDate>{format_datetime(when)}</pubDate><description>{html.escape(c['body'])}</description></item>")
    xml = ("<?xml version=\"1.0\" encoding=\"UTF-8\"?><rss version=\"2.0\"><channel>"
           f"<title>{html.escape(title)}</title><link>{html.escape(prefix)}</link>"
           f"<description>Built on the noon server from {html.escape(sitemap)}</description>" + "".join(items) + "</channel></rss>").encode()
    tmp = FEEDS_DIR / f"sm_{slug}.xml.tmp"
    tmp.write_bytes(xml); os.chmod(tmp, 0o644); tmp.replace(FEEDS_DIR / f"sm_{slug}.xml")
    return bool(items), f"{len(pages)} pages in sitemap, {len(items)} in feed ({fetched} fetched this run)"


def slug_for(feed_url: str) -> str | None:
    host = urlsplit(feed_url).netloc.lower()
    return host.split(".")[0] if host.endswith(".substack.com") else None


def main() -> int:
    FEEDS_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(FEEDS_DIR, 0o755)
    index_path = FEEDS_DIR / "index.json"
    index = {}
    if index_path.exists():
        try:
            index = json.loads(index_path.read_text()).get("feeds", {})
        except Exception:
            index = {}
    targets = [(n, u, slug_for(u)) for n, u in COMPETITOR_SUBSTACKS if slug_for(u)]
    try:
        seen: set[str] = set()
        for f in parse_opml(DEFAULT_OPML_PATH):
            # Not deduped against the substack.com targets: an OPML feed that
            # shares a URL with one (Calculated Risk) must exist under its f_ slug
            # too, because rss_feeds.py looks it up by that name.
            if f["url"] not in seen and "noon.homeeconomics.us/feeds/" not in f["url"]:
                targets.append((f["title"], f["url"], opml_slug(f["url"])))
                seen.add(f["url"])
    except Exception as e:  # noqa: BLE001
        log.warning(f"OPML not mirrored: {e}")
    ok = 0
    headers = {"User-Agent": UA, "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.8"}
    if True:
        for name, url, slug in targets:
            now = datetime.now(timezone.utc).isoformat()
            try:
                status, body = fetch_feed(url, headers)
                head = body[:4000]
                looks_like_feed = status == 200 and len(body) > 100 and (b"<rss" in head or b"<feed" in head or b"<rdf:RDF" in head)
                if not looks_like_feed:
                    raise RuntimeError(f"HTTP {status}, {len(body)} bytes")
                tmp = FEEDS_DIR / f"{slug}.xml.tmp"
                tmp.write_bytes(body)
                os.chmod(tmp, 0o644)
                tmp.replace(FEEDS_DIR / f"{slug}.xml")
                index[slug] = {"name": name, "url": url, "ok": True, "fetched_at": now, "bytes": len(body)}
                ok += 1
            except Exception as e:  # noqa: BLE001
                prev = index.get(slug, {})
                index[slug] = {"name": name, "url": url, "ok": False, "error": str(e)[:200],
                               "failed_at": now, "fetched_at": prev.get("fetched_at")}
                log.warning(f"{name}: {e}")
            time.sleep(0.3)
    # Google News section searches, decoded on the droplet.
    cache_path = FEEDS_DIR / "gnews_cache.json"
    try:
        cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    except Exception:
        cache = {}
    for slug, title, query in GNEWS_SEARCHES:
        now = datetime.now(timezone.utc).isoformat()
        try:
            good, note = _gnews_feed(slug, title, query, cache)
            index[f"gn_{slug}"] = {"name": title, "url": query, "ok": good, "fetched_at": now, "note": note}
            log.info(f"{title}: {note}")
            ok += int(good)
        except Exception as e:  # noqa: BLE001
            index[f"gn_{slug}"] = {"name": title, "url": query, "ok": False, "error": str(e)[:200], "failed_at": now}
            log.warning(f"{title}: {e}")
    # Crossref-built journal feeds (Wiley blocks its own feeds everywhere).
    for slug, title, issn in CROSSREF_JOURNALS:
        now = datetime.now(timezone.utc).isoformat()
        try:
            good, note = _crossref_feed(slug, title, issn)
            index[f"cr_{slug}"] = {"name": title, "url": f"crossref:{issn}", "ok": good, "fetched_at": now, "note": note}
            log.info(f"{title}: {note}")
            ok += int(good)
        except Exception as e:  # noqa: BLE001
            index[f"cr_{slug}"] = {"name": title, "url": f"crossref:{issn}", "ok": False, "error": str(e)[:200], "failed_at": now}
            log.warning(f"{title}: {e}")
        time.sleep(1.0)
    # Browserbase-built feeds, at most once per BROWSER_EVERY_HOURS each.
    bb_cache_path = FEEDS_DIR / "bb_cache.json"
    try:
        bb_cache = json.loads(bb_cache_path.read_text()) if bb_cache_path.exists() else {}
    except Exception:
        bb_cache = {}
    for slug, title, listing, host in BROWSER_LISTINGS:
        out = FEEDS_DIR / f"bb_{slug}.xml"
        if out.exists() and time.time() - out.stat().st_mtime < BROWSER_EVERY_HOURS * 3600:
            ok += 1
            continue
        now = datetime.now(timezone.utc).isoformat()
        try:
            good, note = _browser_feed(slug, title, listing, host, bb_cache.setdefault(slug, {}))
            index[f"bb_{slug}"] = {"name": title, "url": listing, "ok": good, "fetched_at": now, "note": note}
            log.info(f"{title}: {note}")
            ok += int(good)
        except Exception as e:  # noqa: BLE001
            index[f"bb_{slug}"] = {"name": title, "url": listing, "ok": False, "error": str(e)[:200], "failed_at": now}
            log.warning(f"{title}: {e}")
    # Sitemap-built feeds (plain fetches, hourly; articles cached so each is read once).
    sm_cache_path = FEEDS_DIR / "sitemap_cache.json"
    try:
        sm_cache = json.loads(sm_cache_path.read_text()) if sm_cache_path.exists() else {}
    except Exception:
        sm_cache = {}
    for slug, title, sitemap, prefix in SITEMAP_SITES:
        now = datetime.now(timezone.utc).isoformat()
        try:
            good, note = _sitemap_feed(slug, title, sitemap, prefix, sm_cache.setdefault(slug, {}))
            index[f"sm_{slug}"] = {"name": title, "url": sitemap, "ok": good, "fetched_at": now, "note": note}
            log.info(f"{title}: {note}")
            ok += int(good)
        except Exception as e:  # noqa: BLE001
            index[f"sm_{slug}"] = {"name": title, "url": sitemap, "ok": False, "error": str(e)[:200], "failed_at": now}
            log.warning(f"{title}: {e}")
    for slug in list(sm_cache):  # keep the cache bounded
        if len(sm_cache[slug]) > 200:
            sm_cache[slug] = dict(sorted(sm_cache[slug].items(), key=lambda kv: kv[1].get("date", ""))[-150:])
    sm_cache_path.write_text(json.dumps(sm_cache)); os.chmod(sm_cache_path, 0o600)
    bb_cache_path.write_text(json.dumps(bb_cache))
    os.chmod(bb_cache_path, 0o600)
    if len(cache) > 2000:
        cache = dict(list(cache.items())[-1500:])
    cache_path.write_text(json.dumps(cache))
    os.chmod(cache_path, 0o600)
    index_path.write_text(json.dumps({"generated_at": datetime.now(timezone.utc).isoformat(),
                                      "feeds": index}, indent=1))
    os.chmod(index_path, 0o644)
    log.info(f"mirrored {ok} of {len(targets) + len(GNEWS_SEARCHES) + len(CROSSREF_JOURNALS) + len(BROWSER_LISTINGS) + len(SITEMAP_SITES)} feeds into {FEEDS_DIR}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
