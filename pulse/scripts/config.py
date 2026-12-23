"""Pulse configuration — topics, keywords, sources, thresholds."""

from __future__ import annotations
import os

# ── Topic taxonomy (20 topics) ────────────────────────────────────────────────
# Each item gets one or more topic tags from Haiku classification.
TOPICS = {
    "mortgage_rates": {
        "label": "Mortgage Rates",
        "keywords": ["mortgage rate", "30-year", "15-year", "fed rate", "interest rate",
                      "rate lock", "buy down", "points", "ARM", "fixed rate"],
    },
    "home_prices": {
        "label": "Home Prices",
        "keywords": ["home price", "house price", "median price", "price cut",
                      "price growth", "appreciation", "HPI", "ZHVI", "case-shiller"],
    },
    "inventory_supply": {
        "label": "Inventory & Supply",
        "keywords": ["inventory", "listings", "new listings", "active listings",
                      "months supply", "housing supply", "days on market", "DOM"],
    },
    "affordability": {
        "label": "Affordability",
        "keywords": ["affordability", "price to income", "housing cost burden",
                      "rent burden", "cost of living", "first time buyer",
                      "priced out", "unaffordable"],
    },
    "rent_market": {
        "label": "Rental Market",
        "keywords": ["rent", "rental", "asking rent", "rent growth", "landlord",
                      "tenant", "eviction", "lease", "multifamily", "apartment"],
    },
    "construction": {
        "label": "Construction & New Build",
        "keywords": ["housing starts", "permits", "new construction", "builder",
                      "homebuilder", "new home sales", "completions", "construction cost"],
    },
    "migration_population": {
        "label": "Migration & Population",
        "keywords": ["migration", "moving", "population growth", "domestic migration",
                      "net migration", "inflow", "outflow", "sunbelt", "moving to",
                      "leaving", "exodus", "remote work migration"],
    },
    "federal_reserve": {
        "label": "Fed & Monetary Policy",
        "keywords": ["federal reserve", "fed", "FOMC", "rate cut", "rate hike",
                      "powell", "monetary policy", "QT", "quantitative tightening",
                      "inflation target"],
    },
    "inflation_cpi": {
        "label": "Inflation & CPI",
        "keywords": ["inflation", "CPI", "PCE", "shelter inflation", "OER",
                      "owners equivalent rent", "core inflation", "disinflation"],
    },
    "employment_labor": {
        "label": "Employment & Labor",
        "keywords": ["jobs report", "unemployment", "payroll", "labor market",
                      "hiring", "layoff", "BLS", "employment", "wage growth",
                      "average hourly earnings"],
    },
    "recession_economy": {
        "label": "Recession & GDP",
        "keywords": ["recession", "GDP", "economic growth", "slowdown", "soft landing",
                      "hard landing", "contraction", "expansion", "GDI"],
    },
    "housing_policy": {
        "label": "Housing Policy",
        "keywords": ["zoning", "YIMBY", "NIMBY", "housing policy", "rent control",
                      "section 8", "public housing", "LIHTC", "housing voucher",
                      "inclusionary", "ADU", "upzoning"],
    },
    "commercial_real_estate": {
        "label": "Commercial Real Estate",
        "keywords": ["commercial real estate", "CRE", "office vacancy", "retail space",
                      "industrial", "CMBS", "cap rate", "office to residential",
                      "return to office"],
    },
    "fintech_proptech": {
        "label": "Fintech & Proptech",
        "keywords": ["proptech", "iBuyer", "Opendoor", "Offerpad", "Zillow offers",
                      "real estate tech", "fintech", "digital mortgage", "AI real estate"],
    },
    "demographics": {
        "label": "Demographics",
        "keywords": ["millennial", "gen z", "boomer", "household formation",
                      "birth rate", "aging", "generational wealth", "inheritance",
                      "first time homebuyer age"],
    },
    "wealth_inequality": {
        "label": "Wealth & Inequality",
        "keywords": ["wealth gap", "inequality", "housing wealth", "home equity",
                      "net worth", "racial wealth gap", "intergenerational",
                      "housing as investment"],
    },
    "regional_markets": {
        "label": "Regional Markets",
        "keywords": ["austin", "boise", "phoenix", "tampa", "miami", "nashville",
                      "denver", "seattle", "san francisco", "new york",
                      "housing market", "local market", "metro area"],
    },
    "mortgage_industry": {
        "label": "Mortgage Industry",
        "keywords": ["origination", "refinance", "refi", "mortgage application",
                      "MBA", "Fannie Mae", "Freddie Mac", "GSE", "FHA", "VA loan",
                      "non-QM", "mortgage servicing"],
    },
    "climate_insurance": {
        "label": "Climate & Insurance",
        "keywords": ["insurance crisis", "home insurance", "flood insurance",
                      "wildfire", "climate risk", "natural disaster", "hurricane",
                      "FEMA", "insurance premium", "uninsurable"],
    },
    "consumer_sentiment": {
        "label": "Consumer Sentiment",
        "keywords": ["consumer confidence", "sentiment", "housing sentiment",
                      "good time to buy", "Fannie Mae survey", "Michigan survey",
                      "buyer sentiment", "seller sentiment"],
    },
}

# ── Google News search queries ────────────────────────────────────────────────
# Dropped: site: queries duplicated OPML RSS feeds; reporter queries duplicated
# Google Alert RSS feeds already in OPML (30 alerts, "Alert: Name Pub" feeds).
# Both returned mostly stale articles (99%+ older than 48h). Google Alerts RSS
# in OPML provides the same reporter coverage with same-day freshness.
GOOGLE_NEWS_QUERIES: list = []

# ── Competitor Substacks ──────────────────────────────────────────────────────
COMPETITOR_SUBSTACKS = [
    # Housing/real estate focused
    ("Calculated Risk", "https://calculatedrisk.substack.com/feed"),
    ("Kevin Erdmann", "https://kevinerdmann.substack.com/feed"),
    ("Logan Mohtashami", "https://loganmohtashami.com/feed/"),
    # Removed 2026-09-09: apricitas.io/feed (same feed as apricitas.substack.com) has no post since 3 May 2026.
    #   ("Apricitas Economics", "https://www.apricitas.io/feed"),
    ("Construction Physics", "https://www.construction-physics.com/feed"),
    ("Ben Carlson", "https://awealthofcommonsense.com/feed/"),
    ("Matthew Yglesias - Slow Boring", "https://www.slowboring.com/feed"),
    ("Noah Smith - Noahpinion", "https://www.noahpinion.blog/feed"),
    # Removed 2026-06-17: resiclub.com/feed returns 404 — Lance Lambert appears to have moved.
    #   ("Lance Lambert - ResiClub", "https://www.resiclub.com/feed"),
    # 2026-09-09: the Bloomberg author feed is now "Former Bloomberg Opinion Columnist" (last item
    # 26 Jun 2026); his Substack replaces it.
    ("Conor Sen - The Housing Frame", "https://conorsen.substack.com/feed"),
    ("Employ America", "https://www.employamerica.org/feed"),
    ("Matthew Klein - The Overshoot", "https://theovershoot.co/feed"),
    ("Ernie Tedeschi", "https://www.stripeeconomics.com/feed"),
    # Removed 2026-06-17: feed parses but entries have no `published`/`updated` timestamps, so the 72h filter drops everything. Investigate.
    #   ("Jason Furman", "https://jasonfurman.substack.com/feed"),
    ("Ethan Mollick - One Useful Thing", "https://www.oneusefulthing.org/feed"),
    # AI
    ("Ben Thompson - Stratechery", "https://stratechery.com/feed"),
    ("Zvi Mowshowitz", "https://thezvi.substack.com/feed"),
    ("Simon Willison", "https://simonwillison.net/atom/everything/"),
    ("Jasmine Sun", "https://jasmi.news/feed"),
    # Economics/Demographics
    ("Matt Clancy - New Things Under the Sun", "https://mattsclancy.substack.com/feed"),
    ("Derek Thompson", "https://derekthompson.substack.com/feed"),
    # Removed 2026-09-09: last item 24 Aug 2026, and the NYT feeds already carry his columns.
    #   ("Ezra Klein", "https://www.nytimes.com/svc/collections/v1/publish/www.nytimes.com/column/ezra-klein/rss.xml"),
    ("Lenny Rachitsky", "https://www.lennysnewsletter.com/feed"),
    ("Tangle", "https://www.readtangle.com/feed"),
    ("Paul Goldsmith-Pinkham", "https://paulgp.substack.com/feed"),
    ("Heather Cox Richardson", "https://heathercoxrichardson.substack.com/feed"),
    ("Cameron Murray", "https://fresheconomicthinking.substack.com/feed"),
    ("Not Boring", "https://www.notboring.co/feed"),
    # Removed 2026-09-09: Verge consumer-tech author feed, unrelated to housing, last item 15 Aug 2026.
    #   ("David Pierce", "https://www.theverge.com/authors/david-pierce/rss"),
    ("Ryan Avent", "https://ryanavent.substack.com/feed"),
    ("Mike DelPrete", "https://www.mikedp.com/articles?format=rss"),  # valid feed; last post 22 Jan 2026
    ("Alexander Kustov", "https://alexanderkustov.substack.com/feed"),
    ("Sarah O'Connor - FT", "https://www.ft.com/sarah-o-connor?format=rss"),
    ("Jonathan Levin - Bloomberg Opinion", "https://www.bloomberg.com/authors/APdpbRfjZ5g/jonathan-levin.rss"),
    ("Shadow Price Macro (Robin Brooks)", "https://robinjbrooks.substack.com/feed"),
    ("Maximum New York", "https://maximumnewyork.substack.com/feed"),
    ("Nominal News", "https://nominalnews.substack.com/feed"),
    ("L.A. Reported", "https://lareported.substack.com/feed"),
    ("Casey Newton (Platformer)", "https://www.platformer.news/rss/"),
    ("Paul Krugman", "https://paulkrugman.substack.com/feed"),
    ("Jonathan Miller - Miller Samuel", "https://millersamuel.com/feed/"),  # posts a few times a year
    ("The Argument", "https://www.theargumentmag.com/feed"),
    ("Understanding AI (Tim Lee)", "https://www.understandingai.org/feed"),
    ("SemiAnalysis (Dylan Patel)", "https://newsletter.semianalysis.com/feed"),
    ("Dwarkesh Patel", "https://www.dwarkesh.com/feed"),
    ("Jack Clark - Import AI", "https://importai.substack.com/feed"),
    ("Hugh Clarke - A Thread of Order", "https://hughclarke.substack.com/feed"),
    # 19 Dec 2026 (owner: more regional coverage): regional and housing-policy newsletters vetted in 2026_12_19_NoonOddsEnds
    ("UCLA Housing Voice", "https://uclahousingvoice.substack.com/feed"),
    ("Contrarian Boston", "https://scottvanvoorhis.substack.com/feed"),
    ("DFW Housing Weekly", "https://dfwhousingweekly.substack.com/feed"),
    ("Phoenix Housing Weekly", "https://phoenixhousingweekly.substack.com/feed"),
    ("SoCal Housing Weekly", "https://socalweekly.substack.com/feed"),
    ("Miami Condo Market Intelligence", "https://peterzalewski.substack.com/feed"),
    ("Wit & Wendy", "https://wendyhooperross.substack.com/feed"),
    ("Westside Realty Advisors", "https://westsiderealtymarketnews.substack.com/feed"),
    ("The Real Signal", "https://therealsignal.substack.com/feed"),
    ("Future of Where", "https://futureofwhere.substack.com/feed"),
    # Owner, 23 Dec 2026: subscribed (paid) and wants it in Housing at Noon. Every post is paid-only, so the feed
    # carries the free preview; the emailed copy reaches the corpus through the Gmail collector.
    ("Melody Wright - M3_Melody", "https://m3melody.substack.com/feed"),
]

# ── Bluesky configuration ────────────────────────────────────────────────────
# Primary strategy: follow specific housing/econ accounts (no auth needed)
# Only accounts verified as active on Bluesky with recent posts
BLUESKY_ACCOUNTS = [
    # Also tracked on Twitter (cross-platform convergence)
    "calculatedrisk.bsky.social",       # Bill McBride — housing data
    "loganmohtashami.bsky.social",      # Logan Mohtashami — housing wire
    "conorsen.bsky.social",             # Conor Sen — housing/macro
    "mattyglesias.bsky.social",         # Matt Yglesias — housing policy
    "jasonfurman.bsky.social",          # Jason Furman — macro/policy
    "apricitas.bsky.social",            # Joseph Politano — econ data
    # Bluesky-primary voices (NOT on Twitter list — unique signal)
    "jennyschuetz.bsky.social",         # Jenny Schuetz — Arnold Ventures VP of Housing
    "markzandi.bsky.social",            # Mark Zandi — Moody's chief economist
    "deanbaker13.bsky.social",          # Dean Baker — CEPR, called the housing bubble
    "jerusalem.bsky.social",            # Jerusalem Demsas — The Atlantic, housing/urbanism
    "mikesimonsen.bsky.social",         # Mike Simonsen — Altos Research/Compass
    "mnolangray.bsky.social",           # M. Nolan Gray — California YIMBY
    "econcunningham.bsky.social",       # Chris Cunningham — former Fed, housing/urban econ
    "econberger.bsky.social",           # Guy Berger — labor markets, ex-LinkedIn economist
    "dismalscientist86.bsky.social",    # Dani Sandler — Census Bureau, housing/eviction
    "resi-analyst.bsky.social",         # Neal Hudson — UK housing market analyst
    "cwhitzman.bsky.social",            # Carolyn Whitzman — U of Toronto housing researcher
    "claesbackman.bsky.social",         # Claes Bäckman — housing/mortgage economist
    # "ternerhousing.bsky.social",      # Terner Center: account deleted (profile not found, 29 Sep 2026)
    "resnikoff.bsky.social",            # Ned Resnikoff — California housing/policy writer
]

# Secondary: search terms (only works with auth)
BLUESKY_SEARCH_TERMS = []

BLUESKY_MAX_PER_QUERY = 30

# ── Hacker News configuration ────────────────────────────────────────────────
HN_MIN_SCORE = 20  # Higher threshold — HN is lower relevance
HN_KEYWORDS = [
    "housing", "mortgage", "rent", "real estate", "home price",
    "affordability", "zoning", "NIMBY", "YIMBY", "migration",
    "inflation", "CPI", "federal reserve", "interest rate",
    "recession", "economy", "employment", "labor market",
]

# ── Twitter/Apify configuration ──────────────────────────────────────────────
TWITTER_SEARCH_QUERIES = []  # No discovery queries — account tracking provides full coverage

TWITTER_ACCOUNTS = [
    # Housing analysts & journalists
    "_brianpotter", "aaronAcarr", "abcampbell", "AlecStapp", "amandafung",
    "americanhousing", "arpitrage", "BillMcBride4", "BobKnakal",
    "brendanwhitsitt", "ByKyleCampbell", "calculatedrisk", "CandaceETaylor",
    "CarolWalshReal1", "commobserver",
    "ConorSen", "cremieuxrecueil", "DavidFBrand", "DKThomp",
    "dmlevitt", "donweinland",
    "FullStackEcon", "gandhisahil",
    "HomeLoanBill", "jasonfurman", "jburnmurdoch",
    "JedKolko", "jonathanmiller", "JosephPolitano",
    "keegan_tweets", "LanceRLambert",
    "LoganMohtashami", "MarcGoldwein",
    "mattkahn1966", "mattyglesias",
    "ModeledBehavior", "moorehn", "MoreBirths",
    "MTabarrok", "NateSilver538", "nberpubs",
    "nfergus", "Noahpinion",
    "palladiummag", "profstonge",
    "R2Rsquared", "RickPalaciosJr", "rileymeik", "robin_j_brooks",
    "robinhanson", "S_Stantcheva",
    "slatestarcodex", "stevecuozzo",
    "TenantBloc", "TheStalwart", "trdny", "trq212",
    "UrbanDigs", "urbanistvc",
    "xurbanxcowboyx",
    "YIMBYLAND",
    # Individual voices requested
    "ezraklein", "jabornesworth",
    # VIP accounts (also in TWITTER_VIP_ACCOUNTS)
    "phfloor",
    "scottlincicome",
    "aarmlovi",
    "michael_wiebe",
    "kaerdmann",
    "mnolangray",
    "jayparsons",
    "mikefellman",
    "josephpolitano",
    "pyradius",
    "TheStalwart",
    "ConorSen",
    "producercities",
    # AI Roundup accounts (also in AI_ROUNDUP_ACCOUNTS below)
    "claudeai", "felixrieseberg", "bcherny", "CaseyNewton", "kevinroose",
]

# Authors whose tweets should never reach the briefing, regardless of engagement.
# Match is case-insensitive against the username (without @).
TWITTER_AUTHOR_BLOCKLIST = {
    "lymanstoneky",
    "jonbrooks",
    # Owner, 30 Nov 2026: mostly off-topic (65% of November items scored under 30/100);
    # also removed from the X list. Kept here so retweets and stray scrapes stay out.
    "Kalshi",
    "elonmusk",
    "Duderichy",
}

# AI Roundup accounts: shown in a separate "AI Roundup" section in the email.
# These accounts are EXCLUDED from the main Twitter Roundup to avoid duplication.
AI_ROUNDUP_ACCOUNTS = [
    "trq212",          # Thariq — Claude/Anthropic
    "claudeai",        # Claude AI official
    "felixrieseberg",  # Felix Rieseberg — Anthropic
    "bcherny",         # Boris Cherny — Anthropic
    "emollick",        # Ethan Mollick — AI + work
    "CaseyNewton",     # Casey Newton — Platformer, AI/tech
    "kevinroose",      # Kevin Roose — NYT AI/tech
]

# Twitter handle → real name map. Used to prevent Sonnet from inventing
# wrong names (e.g. calling @aarmlovi "Lubock"). If a handle isn't in
# this map, use the @handle directly in the summary.
# One person behind several handles or outlets. Keys are lower-case author keys after the
# platform suffix (.bsky.social) is stripped; values are the canonical person key. The
# synthesizer caps and groups social items per person, and the writer treats them as one
# voice. Owner, 2026-09-24: @calculatedrisk.bsky.social is Bill McBride (Calculated Risk).
SAME_PERSON = {
    "calculatedrisk": "bill mcbride",
    "billmcbride4": "bill mcbride",
    "calculated risk": "bill mcbride",
}
SAME_PERSON_NOTE = "Bill McBride writes Calculated Risk and posts as @calculatedrisk.bsky.social on Bluesky and @BillMcBride4 on X: one voice, cite once."

TWITTER_REAL_NAMES = {
    "arpitrage": "Arpit Gupta",
    "emollick": "Ethan Mollick",
    "jasonfurman": "Jason Furman",
    "cremieuxrecueil": "Cremieux",
    "phfloor": "Pierre",
    "trq212": "Thariq",
    "scottlincicome": "Scott Lincicome",
    "aarmlovi": "Alex Armlovich",
    "greg_ip": "Greg Ip",
    "michael_wiebe": "Michael Wiebe",
    "kaerdmann": "Kevin Erdmann",
    "mnolangray": "M Nolan Gray",
    "jayparsons": "Jay Parsons",
    "mikefellman": "Mike Fellman",
    "alecstapp": "Alec Stapp",
    "josephpolitano": "Joseph Politano",
    "thestalwart": "Joe Weisenthal",
    "conorsen": "Conor Sen",
    "producercities": "Producer Cities",
    "claudeai": "Claude",
    "felixrieseberg": "Felix Rieseberg",
    "bcherny": "Boris Cherny",
    "caseynewton": "Casey Newton",
    "kevinroose": "Kevin Roose",
    "jasminewsun": "Jasmine Sun",
    "_brianpotter": "Brian Potter",
    "abcampbell": "AB Campbell",
    "amandafung": "Amanda Fung",
    "americanhousing": "American Housing",
    "billmcbride4": "Bill McBride (Calculated Risk)",
    "bobknakal": "Bob Knakal",
    "bykylecampbell": "Kyle Campbell",
    "calculatedrisk": "Bill McBride (Calculated Risk)",
    "candaceetaylor": "Candace Taylor",
    "carolwalshreal1": "Carol Walsh",
    "conorsen": "Conor Sen",
    "davidfbrand": "David Brand",
    "dkthomp": "Derek Thompson",
    "donweinland": "Don Weinland",
    "fullstackecon": "Full Stack Economics",
    "gandhisahil": "Sahil Gandhi",
    "homeloanbill": "Bill (HomeLoanBill)",
    "jburnmurdoch": "John Burn-Murdoch",
    "jedkolko": "Jed Kolko",
    "jonathanmiller": "Jonathan Miller",
    "loganmohtashami": "Logan Mohtashami",
    "marcgoldwein": "Marc Goldwein",
    "mattkahn1966": "Matt Kahn",
    "mattyglesias": "Matt Yglesias",
    "modeledbehavior": "Adam Ozimek",
    "moorehn": "Heidi Moore",
    "morebirths": "More Births",
    "mtabarrok": "Maxwell Tabarrok",
    "natesilver538": "Nate Silver",
    "nfergus": "Niall Ferguson",
    "noahpinion": "Noah Smith",
    "palladiummag": "Palladium Magazine",
    "profstonge": "Prof Stonge",
    "rickpalaciosjr": "Rick Palacios Jr",
    "rileymeik": "Riley Meik",
    "robin_j_brooks": "Robin Brooks",
    "robinhanson": "Robin Hanson",
    "s_stantcheva": "Stefanie Stantcheva",
    "slatestarcodex": "Scott Alexander",
    "stevecuozzo": "Steve Cuozzo",
    "tenantbloc": "Tenant Bloc",
    "thestalwart": "Joe Weisenthal",
    "trdny": "The Real Deal",
    "urbandigs": "UrbanDigs",
    "urbanistvc": "Urbanist VC",
    "xurbanxcowboyx": "Urban Cowboy",
    "yimbyland": "YIMBYland",
    "ezraklein": "Ezra Klein",
    "jabornesworth": "Jabor Nesworth",
}

TWITTER_MIN_LIKES = 2    # Was 1; bumped 2026-05-10 per user. Floor at 2 still admits
                         # specialist tweets (Wiebe @ 3 likes) but trims true zero-signal
                         # noise that 1 leaves through. Was 5 originally — that filtered
                         # too aggressively (cut Wiebe's 3-like / 481-view tweet).
TWITTER_MAX_PER_QUERY = 60  # Per batch; more results = better coverage of quiet accounts
TWITTER_DAILY_BUDGET_CENTS = 600  # raised from 300 on 15 Dec 2026 so a one-off backfill scrape does not block the day's later collections. Earlier note: # $3/day cap; normal days spend ~115¢ over 4 runs, the headroom covers manual re-runs (raised 2026-09-08 after 5 test dispatches exhausted 200¢)

TWITTER_VIP_ACCOUNTS = []  # Removed — all accounts earn placement on merit

# Master switch for the SuperSmart amplification mechanism. When False
# (default 2026-06-08), no items get the super_smart tag at intake, no
# author-membership shortcut applies, and the dedicated SuperSmart-list
# Twitter scrape is skipped — every handle competes on merit (engagement
# + relevance) like any other voice. Set True to re-enable the original
# behavior (the SUPER_SMART_HANDLES roster below is preserved so it can
# be reinstated without rebuilding the list).
SUPER_SMART_ENABLED = False

# "SuperSmart" handles — when SUPER_SMART_ENABLED is True, any tweet
# from these accounts gets tagged platform_tags=['super_smart']
# regardless of which scrape captured it, AND bypasses the
# TWITTER_MIN_LIKES floor and synthesis relevance threshold. This is
# the SOURCE OF TRUTH for SuperSmart membership; the separate Apify
# scrape of the Twitter list (id 2053622551553744939) is a complement
# (catches accounts not on the Pulse list at all). To add/remove: edit
# this set + the Twitter list.
SUPER_SMART_HANDLES = {
    "phfloor",
    "pmcondon2",
    "arpitrage",
    "mikefellman",
    "drcameronmurray",
    "graff2023",
    "realsaadasad",
    "michael_wiebe",
    "cselmendorf",
    "aarmlovi",
    "richard_florida",
}

# ── Gmail configuration ──────────────────────────────────────────────────────
GMAIL_SENDER_WHITELIST = []  # No whitelist — let Haiku classify everything in the inbox

# Personal-email domains. Anything from these MUST be rejected at intake
# unless it's also matched by an explicit institutional / newsletter
# allowlist below. Without this guard the IMAP collector ingested
# personal reply chains (e.g. Aziz<->Mike Fellman housing-policy email
# debate) and the synthesizer wove the private content into a public
# briefing theme — major privacy leak (2026-06-08).
PERSONAL_EMAIL_DOMAINS = {
    "gmail.com", "yahoo.com", "hotmail.com", "outlook.com", "icloud.com",
    "aol.com", "comcast.net", "sbcglobal.net", "verizon.net", "msn.com",
    "live.com", "me.com", "mac.com", "ymail.com", "rocketmail.com",
    "att.net", "cox.net", "earthlink.net", "frontier.com", "mindspring.com",
    "protonmail.com", "proton.me", "fastmail.com", "fastmail.fm",
    "tutanota.com", "hey.com", "duck.com",
}

# The user's own email addresses. Replies/sent items from these must
# never be ingested as briefing content.
USER_OWN_EMAIL_ADDRESSES = {
    "aziz.sunderji@gmail.com",
    "aziz@home-economics.us",
}


def is_personal_correspondence(sender: str, subject: str) -> bool:
    """True if the email looks like private correspondence and must NOT
    be ingested. Apply this as the FIRST gate in any Gmail collector.

    Rules (any one triggers rejection):
      1. Sender address is the user's own (their own sent items).
      2. Subject starts with Re:/Fwd:/Fw: (reply chain or forward — by
         definition private correspondence).
      3. Sender domain is a personal-email provider (gmail.com,
         yahoo.com, etc.) AND not matched by an institutional/newsletter
         allowlist.

    Note: this filter is intentionally stricter than the existing
    blocklist-based filter. The blocklist defaulted to ACCEPT-unless-
    blocked; that's the wrong default for personal email. This is
    REJECT-unless-explicitly-allowed.
    """
    import re as _re_pe
    sender_lower = (sender or "").lower()
    subject_lower = (subject or "").lower().strip()

    # Rule 1: user's own addresses
    if any(addr in sender_lower for addr in USER_OWN_EMAIL_ADDRESSES):
        return True

    # Rule 2: reply chain / forward
    if subject_lower.startswith(("re:", "fwd:", "fw:")):
        return True

    # Rule 3: personal-email domain
    m = _re_pe.search(r'<([^>]+@[^>]+?)>', sender or "") \
        or _re_pe.search(r'([^\s<]+@[^\s>]+)', sender or "")
    if m:
        addr = m.group(1).lower().strip("<>")
        domain = addr.split("@")[-1].split(">")[0].strip()
        if domain in PERSONAL_EMAIL_DOMAINS:
            return True

    return False

GMAIL_LABELS = ["INBOX"]
GMAIL_MAX_RESULTS = 250  # bumped 2026-05-07: 50 was too tight for high-volume inbox; institutional newsletters (Urban Institute, Thesis Driven, etc.) were getting cut off when daily volume spiked above the cap

# Junk sender patterns for institutional signal filtering (blocklist approach)
GMAIL_JUNK_SENDER_PATTERNS = [
    "stripe.com", "github.com", "statuspage.io", "apify.com",
    "calendar-notification", "google.com/calendar", "calendly.com",
    "noreply", "no-reply", "donotreply", "notifications@",
    "buildinglink.com", "notify@",
    "harkaudio.com",
    "thecity.nyc",
    "amazon.com", "uber.com", "doordash.com",
    "linkedin.com", "facebook.com",
]

GMAIL_JUNK_TITLE_PATTERNS = [
    "invitation:", "accepted:", "updated invitation", "tentative accepted:",
    "daily agenda", "password", "payment receipt",
    "payout for", "run failed:", "new subscriber", "new paid subscriber",
    "new free subscriber", "unsubscription", "meeting today",
    "re: founders", "gemini-notes",
]

# Headlines: strict domain allowlist
HEADLINE_DOMAIN_ALLOWLIST = {
    "nytimes.com": "New York Times",
    "ft.com": "Financial Times",
    "bloomberg.com": "Bloomberg",
    "wsj.com": "Wall Street Journal",
    "washingtonpost.com": "Washington Post",
    "economist.com": "The Economist",
}

# No longer used for headlines (RSS-only now), but kept for reference
HEADLINE_AUTHOR_ALLOWLIST = {}

HEADLINE_FEED_BLOCKLIST = [
    "ft opinion",
]

# Curated feeds that skip the relevance filter for headlines — these are
# editorially curated by the publication, so everything in them is relevant
HEADLINE_CURATED_FEEDS = [
    "nyt dealbook", "nyt economy", "nyt the upshot", "nyt real estate",
    "nyt > business > dealbook", "nyt > business > economy", "nyt > real estate",
    "nyt calculator", "calculator",
]

# Gmail senders that should route to Newsletters section (not institutional signal)
# These are individual writers/columnists whose emails read like newsletter posts.
GMAIL_NEWSLETTER_SENDERS = [
    "brandondonnelly",          # Brandon Donnelly (Paragraph)
    "newsletters.ft.com",       # FT newsletters (Unhedged/Robert Armstrong, etc.)
    "noreply@news.bloomberg",   # Bloomberg Opinion newsletters (Conor Sen, etc.)
    # Owner, 2026-09-18: ResiClub should compete for themes like any other
    # newsletter. It was only on INSTITUTIONAL_SENDER_ALLOWLIST below, which
    # keeps an item out of the newsletter/columnist pool the synthesis reads.
    "resiclubanalytics",        # Lance Lambert (ResiClub); the site has no public RSS
    # Owner, 23 Nov 2026: Goldman's economics notes (data-release reactions such as housing starts)
    # arrive by email as well as in the "Goldman Sachs Research" RSS mirror. They were only on
    # INSTITUTIONAL_SENDER_ALLOWLIST, which keeps them out of the pool the theme writer reads.
    # This is eligibility only: they compete on relevance like every other item, no reserved slot.
    "alerts.publishing.gs.com", # GS Macro Economics Research; David Mericle, Arun Manohar notes
]

# Gmail senders that should route to Headlines section
GMAIL_HEADLINE_SENDERS = [
    # Conor Sen's Bloomberg column should be in headlines, not institutional
]

# Institutional signal: only these senders qualify.
# Built from triage votes. Everything else from Gmail is excluded.
INSTITUTIONAL_SENDER_ALLOWLIST = [
    "thesis driven", "thesisdriven",
    "gothamist",
    "the city scoop", "thecity",
    "dan rasmussen", "verdadcap",
    "gs macro", "goldman",
    "torsten slok", "apollo",
    "aei", "edward pinto",
    "daily shot",
    "resiclub", "lance lambert",
    "pulsenomics",
    "zillow research",
    "fannie mae", "freddie mac",
    "fhfa",
    "fed", "newyorkfed", "ny.frb.org",
    "nber",
    "census.gov", "bls.gov",
    "brookings",
    "atlantafed", "atlanta fed",
    "prakash loungani",
    "crain",
    # Added 2026-04-10
    "capital economics",
    "missing middle", "missingmiddle",
    "hbr.org", "harvard business review",
    "jay parsons", "jayparsons",
    "calculatedrisk", "calculated risk",
    "jchs.harvard", "joint center for housing",
    "urban.org", "urban institute",
    "politico",
]

# Gmail senders that should route to the unified AI section
GMAIL_AI_HEADLINE_SENDERS = [
    "superhuman",
    "theneurondaily", "the neuron",
    "platformer",
    "john burn-murdoch", "the ai shift",
]

# Substack authors whose posts should route to the unified AI section
# (matched against the 'author' field in substacker_takes)
AI_SUBSTACK_AUTHORS = [
    "understanding ai", "tim lee",
    "ethan mollick", "one useful thing",
    "ben thompson", "stratechery",
    "zvi",
    "simon willison",
    "casey newton", "platformer",
    "semianalysis", "dylan patel",
    "dwarkesh",
    "jack clark", "import ai",
]

JOURNAL_FEED_PATTERNS = [
    "sciencedirect", "journal of", "housing studies", "real estate economics",
    "cornell real estate", "nber", "wiley", "taylor & francis",
    "journal of urban economics", "journal of housing economics", "cities",
]

# ── Classification thresholds ─────────────────────────────────────────────────
RELEVANCE_THRESHOLD_INCLUDE = 30  # Below this, skip entirely
RELEVANCE_THRESHOLD_HIGHLIGHT = 70  # Above this, feature in briefing
CONVERGENCE_ALERT_THRESHOLD = 4  # Platforms required for push alert

# ── Delivery ──────────────────────────────────────────────────────────────────
EMAIL_TO = "aziz@home-economics.us"
EMAIL_FROM = "Pulse <pulse@home-economics.us>"

# ── Source weights (conversation pivot) ───────────────────────────────────────
# Higher weight = more prominent in briefing. Conversation sources dominate.
SOURCE_WEIGHTS = {
    "twitter": 4,
    "hackernews": 4,
    "bluesky": 3,
    "linkedin": 3,
    "substack": 3,
    "gmail": 2,       # institutional research via email
    "google_news": 1,
    "rss": 1,
}

# RSS feeds whose items are institutional research with full text (built on the noon server) and
# should compete for the newsletter/columnist slots like the same research arriving by email.
# Owner, 29 Sep 2026: Goldman research was rarely appearing in the brief.
# Named email voices (owner, 15 Oct 2026): people whose daily emails carry their own views. Items from
# these senders get a clean author and feed name and keep the email itself as their URL (not the first
# link in the body), so the writer sees them as the person's own commentary. Keyed by sender address.
NAMED_EMAIL_VOICES = {
    "ls@compass.com": {"author": "Leonard Steinberg", "feed_name": "Leonard Steinberg (Compass)",
                       "role": "Compass's chief evangelist; his daily email rounds up housing news and adds his own views"},
}

INSTITUTIONAL_RESEARCH_FEEDS = {"Goldman Sachs Research"}

MIN_COMMENTS_FOR_CONVERSATION = 10  # Below this, a post is a link share, not a conversation

# ── Data lake path (for crosswalk) ────────────────────────────────────────────
DATA_LAKE_PATH = os.environ.get("DATA_LAKE_PATH", "/Users/azizsunderji/Dropbox/Home Economics/Data")
DATA_LAKE_CATALOG_PATH = os.environ.get("DATA_LAKE_CATALOG_PATH", "/Users/azizsunderji/Dropbox/Home Economics/Reference/data_lake_catalog.md")


# ── Corpus window ─────────────────────────────────────────────────────────────
# Housing at Noon is a Monday-to-Friday product (owner decision 2026-09-04). The
# Monday edition covers the weekend: its "today" pool reaches back 72 hours
# (Friday 7am ET to Monday 7am ET) instead of 24. Both the v1 synthesis
# (analysis/synthesize.py) and the v4b runner read this so they agree.
CORPUS_LOOKBACK_HOURS = 24
MONDAY_LOOKBACK_HOURS = 72


# ── Journal feeds: non-paper entries ────────────────────────────────────────
# Journal RSS feeds and Crossref list front matter alongside papers. These are
# excluded from the daily journal picks and from the abstract fetcher (an
# "Editorial Board" pick has no abstract and was counted as a fetch miss).
import re as _re_journal_cfg
JOURNAL_NON_PAPER_TITLE_RE = _re_journal_cfg.compile(
    r"\b(foreword|preface|editorial\s+board|issue\s+information|table\s+of\s+contents|erratum|errata|"
    r"corrigendum|corrigenda|retraction|retracted|correction|announcement|call\s+for\s+papers|"
    r"front\s+matter|back\s+matter|masthead|editor'?s'?\s+note|list\s+of\s+reviewers|"
    r"acknowledg(?:e)?ment\s+(?:of|to)\s+reviewers|volume\s+contents|author\s+index)\b",
    _re_journal_cfg.IGNORECASE,
)


def is_non_paper_title(title: str) -> bool:
    """True for journal-feed entries that are not papers: a title that starts
    with one of the front-matter phrases (e.g. "Corrigendum to ..."), or a
    title under four words that contains one (e.g. "Editorial Board")."""
    t = " ".join((title or "").split()).strip(" .:-—–")
    if not t:
        return True
    m = JOURNAL_NON_PAPER_TITLE_RE.search(t)
    if not m:
        return False
    return m.start() == 0 or len(t.split()) < 4


_MONDAY_WEEK_PHRASES = (
    ("Earlier this week", "Last week"), ("earlier this week", "last week"),
    ("Earlier in the week", "Last week"), ("earlier in the week", "last week"),
)


def monday_week_phrasing(obj, now=None):
    """On a Monday (US Eastern) the past-6-days items the prompts stamp as
    "Earlier this week" are from the week before, so the Monday edition says
    "Last week" (owner, 21 Sep 2026). Walks every string in a briefing dict;
    returns obj unchanged on other days."""
    from datetime import datetime
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    now = now or datetime.now(et)
    if now.tzinfo is not None:
        now = now.astimezone(et)
    if now.weekday() != 0:
        return obj

    def walk(v):
        if isinstance(v, str):
            for old, new in _MONDAY_WEEK_PHRASES:
                v = v.replace(old, new)
            return v
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        return v
    return walk(obj)


def corpus_lookback_hours(now=None) -> int:
    """Hours of items the daily synthesis treats as today's pool.

    72 on a Monday (US Eastern), 24 otherwise. The PULSE_LOOKBACK_HOURS
    environment variable overrides both (the workflow sets it so the shell
    steps and the Python steps use one number).
    """
    env = os.environ.get("PULSE_LOOKBACK_HOURS")
    if env:
        return int(env)
    from datetime import datetime
    from zoneinfo import ZoneInfo
    et = ZoneInfo("America/New_York")
    now = now or datetime.now(et)
    if now.tzinfo is not None:
        now = now.astimezone(et)
    return MONDAY_LOOKBACK_HOURS if now.weekday() == 0 else CORPUS_LOOKBACK_HOURS
