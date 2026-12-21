"""Render a draft exactly the way the send does.

This mirrors v4b_runner._render_lunch_variants / _lunch_footer /
_lunch_subject without importing v4b_runner (which pulls in numpy,
hdbscan and the Anthropic client). If the runner's send path changes,
change this too — the point of the editor preview is that what the
owner sees is what goes out.
"""
from __future__ import annotations

import os
import re
from datetime import datetime

import paths  # noqa: F401  (sys.path setup)
from delivery.email_lunch import SIGNUP_URL, render_lunch_html
from delivery.variants import make_free_variant, scrub_archive_links

PRODUCT_NAME = "Housing at Noon"
EMAIL_FROM = "Housing at Noon <pulse@home-economics.us>"
OWN_DOMAINS = ("homeeconomics.substack.com", "home-economics.us", "homeeconomics.us")
# The owner's own posts are advertising: they stay live in the free email and
# the social PDF. Matched by handle in the URL, plus the exact URLs of the
# "Recent posts" block (draft["_own_posts"]), which may use x.com/i/status/… forms.
OWN_HANDLE = os.environ.get("NOON_OWN_HANDLE", "azizsunderji")
_OWN_URL_RE = re.compile(
    r"https?://(?:www\.)?(?:x\.com|twitter\.com)/" + re.escape(OWN_HANDLE) + r"(?:/|$)"
    r"|https?://bsky\.app/profile/" + re.escape(OWN_HANDLE) +
    r"|https?://(?:www\.)?linkedin\.com/(?:in/" + re.escape(OWN_HANDLE) + r"|posts/" + re.escape(OWN_HANDLE) + r"_)",
    re.IGNORECASE)
PULSE_POSTAL_ADDRESS = "Home Economics, 12 East 49th Street, 11th floor, New York, NY 10017"


def _own_post_urls(draft: dict) -> set:
    return {p.get("url") for p in (draft.get("_own_posts") or []) if isinstance(p, dict) and p.get("url")}


def _protect_own_links(html: str, own_urls: set | None = None) -> tuple[str, dict]:
    keep: dict = {}
    own_urls = own_urls or set()

    def _sub(m):
        href = m.group(1)
        if any(d in href for d in OWN_DOMAINS) or href in own_urls or _OWN_URL_RE.search(href):
            key = f"__OWNLINK_{len(keep)}__"
            keep[key] = href
            return f'href="{key}"'
        return m.group(0)

    return re.sub(r'href="([^"]+)"', _sub, html), keep


def _restore_own_links(html: str, keep: dict) -> str:
    for key, href in keep.items():
        html = html.replace(f'href="{key}"', f'href="{href}"')
    return html


def with_pipeline_links(draft: dict) -> dict:
    """A draft ingested before 9 Dec 2026 has no _house_style_done: give it _pipeline_links (the links of the
    pipeline's version 1), so rendering narrows only those and leaves every link the owner wrote or moved alone."""
    if draft.get("_house_style_done") or draft.get("_pipeline_links") is not None or not draft.get("date"):
        return draft
    import drafts
    from delivery.email_lunch import md_link_strings
    links: list[str] = []
    try:
        v1 = drafts.get_version(draft["date"], 1)
        for e in (v1 or {}).get("entries") or []:
            links += md_link_strings(e.get("summary") or "")
        links += md_link_strings(((v1 or {}).get("paper_of_the_day") or {}).get("summary") or "")
    except Exception:  # noqa: BLE001
        links = []
    return dict(draft, _pipeline_links=links)


def render_variants(draft: dict) -> tuple[str, str, str]:
    """(premium_html, free_html, top_title) — same steps as the runner."""
    import auth
    draft = dict(with_pipeline_links(draft), _web_key=auth.web_token())  # premium "Read on the web" link
    try:  # audio edition (17 Dec 2026): Listen link when the owner approved a recording; never blocks a render
        import audio
        urls = audio.listen_urls(str(draft.get("date") or "")[:10])
        if urls:
            draft["_listen"] = urls
            draft["_listen_label"] = audio.listen_labels(str(draft.get("date"))[:10])
    except Exception:  # noqa: BLE001
        pass
    premium_html, top, _n = render_lunch_html(draft, tier="premium")
    premium_html = scrub_archive_links(premium_html)
    free_raw, _t, _n2 = render_lunch_html(draft, tier="free")
    free_raw = scrub_archive_links(free_raw)
    protected, keep = _protect_own_links(free_raw, _own_post_urls(draft))
    free_html = _restore_own_links(make_free_variant(protected), keep)
    return premium_html, free_html, top or ""


def render_social(draft: dict) -> str:
    """HTML for the public PDF (posted on social media): the free edition
    with sign-up copy, walled links pointing at the sign-up page rather
    than the upgrade wall. Same protect/restore of own-domain links as
    the free email; no web key (the social edition never unlocks premium)."""
    raw, _t, _n = render_lunch_html(with_pipeline_links(draft), tier="social")
    raw = scrub_archive_links(raw)
    protected, keep = _protect_own_links(raw, _own_post_urls(draft))
    return _restore_own_links(make_free_variant(protected, wall_url=SIGNUP_URL), keep)


def with_footer(html: str, unsub_url: str | None, share_token: str | None = None) -> str:
    if "__SHARE_TOKEN__" in html:  # only when the email share links are on (NOON_SHARE_LINKS)
        import auth
        html = html.replace("__SHARE_TOKEN__", share_token or auth.share_generic())
    # the standing banner's Unsubscribe link (email_lunch, 20 Oct 2026) is per recipient
    html = html.replace("__UNSUB_URL__", unsub_url or "https://homeeconomics.us/noon")
    parts = []
    if unsub_url:
        parts.append(f'<a href="{unsub_url}" style="color:#888888;">Unsubscribe</a>')
    if PULSE_POSTAL_ADDRESS:
        parts.append(PULSE_POSTAL_ADDRESS)
    if not parts:
        return html
    footer = (
        '<div style="max-width:600px;margin:24px auto 0;padding:16px 24px 24px;'
        'font-size:12px;color:#888888;text-align:center;">'
        f"You&rsquo;re receiving {PRODUCT_NAME} at this address. "
        + " &middot; ".join(parts) + "</div>"
    )
    idx = html.lower().rfind("</body>")
    return html[:idx] + footer + html[idx:] if idx != -1 else html + footer


def with_trap(html: str) -> str:
    """Adds the hidden scanner-trap link (clicks.TRAP_URL) at the very end of the body. Applied only to emails that
    are sent (sender.py), never to previews, web pages or PDFs. One link, own domain, no text, hidden from sight, from
    keyboard focus and from screen readers. It is at the end, not the top, because Resend builds the plain-text part
    from the HTML and prints the link's address there: at the top it became the first line of the text version."""
    import re as _re
    import clicks
    tag = ('<div aria-hidden="true" style="display:none; max-height:0; max-width:0; overflow:hidden; font-size:0; '
           'line-height:0; mso-hide:all;">'
           f'<a href="{clicks.TRAP_URL}" tabindex="-1" aria-hidden="true" style="display:none; font-size:0; '
           'line-height:0; color:transparent; text-decoration:none; mso-hide:all;"></a></div>')
    i = html.lower().rfind("</body>")
    return html[:i] + tag + html[i:] if i != -1 else html + tag


def date_label(date: str) -> str:
    """'2026-09-03' -> 'Thursday, September 3, 2026'."""
    return datetime.strptime(date[:10], "%Y-%m-%d").strftime("%A, %B %-d, %Y")


def subject(date: str) -> str:
    # The From name is already the product name, so repeating it here only
    # pushes the date out of the visible part of the inbox line.
    return date_label(date)


def preview(draft: dict, tier: str) -> str:
    premium_html, free_html, _ = render_variants(draft)
    return with_footer(premium_html if tier == "premium" else free_html, None)


def free_count(draft: dict) -> tuple[int, int]:
    """(shown_in_free, total) — the numbers the free banner will print."""
    entries = [e for e in (draft.get("entries") or []) if isinstance(e, dict)]
    shown = sum(1 for e in entries if e.get("tier") != "premium")
    return shown, len(entries)
