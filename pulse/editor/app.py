"""Housing at Noon editor — FastAPI app (127.0.0.1:8240 behind Caddy).

Routes
  GET  /                     editor UI (owner only)
  GET  /login, POST /login   password -> signed cookie
  GET  /magic?d=&k=          one-tap link from the draft-ready email
  GET  /api/draft?d=today    draft row (+ live free count); ingests on demand
  PUT  /api/draft/{date}     {version, json} -> saves a new version (409 if stale)
  POST /api/draft/{date}/status   {status: draft|held}
  POST /api/draft/{date}/send-test {tier}
  POST /api/draft/{date}/send-now  {confirm: true}
  POST /api/draft/{date}/reset     rebuild from the stored brief (discards edits)
  POST /api/upload           multipart PNG/JPEG (<= 8 MB) -> {url, width, height};
                             stored under NOON_IMAGES_DIR/YYYY/MM/<sha1[:12]>.<ext>
  GET  /images/...           public: the uploaded images (StaticFiles)
  GET  /preview/{date}?tier=       the exact HTML that would be sent
  GET  /api/drafts           recent days
  GET  /latest[?k=]        public: latest edition (free; premium with the emailed key)
  GET  /archive, /e/<date>, /e/<date>/<n>-<slug>   public: every sent edition and each theme (web.py)
  GET  /sharecard/<date>/<n>.png, /sitemap.xml, /robots.txt   public: link-preview image, sitemap, robots
  POST /api/signup         public: the sign-up box on the web pages -> the site's subscribe endpoint
  GET  /latest.pdf          public: most recent edition as PDF (the social
                            version: free edition with sign-up copy)
  GET  /latest-premium.pdf  owner: most recent premium edition as PDF
  GET  /pdf/{date}?tier=    owner: render the draft to PDF now
                            (tier = premium | free | social)
  GET  /health
  GET  /cards/{date}          owner: render the cards (one per free theme, then a sign-up card) and the carousel
                              PDF, and show them with a text panel per card (static/cards.html, cards.js)
  GET  /cards/{date}/{n}      owner: card n (PNG); /cards/{date}/carousel.pdf the PDF
  GET  /api/cards/{date}      per card: pos, title, body, budget, has_override (+ image URL, title size, fit)
  PUT  /api/cards/{date}/{pos}     {title, body} -> the owner's text for that card (pos 0 = CTA line)
  DELETE /api/cards/{date}/{pos}   back to the generated text
  POST /api/cards/{date}/render    re-render all cards and the PDF (no Claude call for edited cards)
  GET  /cards-font/medium.otf owner: the card title font, so the panel can check the one-line title
  GET  /sources               owner: LinkedIn accounts the collector reads (sources.py)
  GET  /api/sources           accounts with recent activity and include state
  POST /api/sources/include   {key, include} -> rewrites linkedin_targets.json
  POST /api/sources/fetch     {keys} -> recent posts from Apify (<= 25 accounts, cached)
  POST /api/sources/publish   commit and push linkedin_targets.json
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import struct
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

import paths
import auth
import clicks
import ingest
import render
import sender
import drafts
import sources
import sendflow

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logger = logging.getLogger("noon.app")

app = FastAPI(title="Housing at Noon editor", docs_url=None, redoc_url=None)
STATIC = paths.EDITOR_DIR / "static"
app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")
# Images the owner drops into a theme from the editor (POST /api/upload). Served by
# this app so the Caddy config need not change; the public URL is
# https://noon.homeeconomics.us/images/YYYY/MM/<id>.png and the email embeds it.
IMAGES_DIR = Path(os.environ.get("NOON_IMAGES_DIR", str(Path.home() / "work" / "noon" / "images")))
IMAGES_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/images", StaticFiles(directory=str(IMAGES_DIR)), name="images")
IMAGE_MAX_BYTES = 8 * 1024 * 1024

# The timer fires at 11:59 ET, not noon; labels come from sendflow.status_label (16 Nov 2026).


# ── auth helpers ────────────────────────────────────────────────────────

def _authed(request: Request) -> bool:
    return auth.session_ok(request.cookies.get(auth.COOKIE))


def _require(request: Request) -> None:
    if not _authed(request):
        raise HTTPException(status_code=401, detail="not signed in")


def _set_cookie(resp: Response) -> Response:
    resp.set_cookie(auth.COOKIE, auth.make_session(), max_age=auth.SESSION_DAYS * 86400,
                    httponly=True, samesite="lax", secure=paths.BASE_URL.startswith("https"))
    return resp


@app.middleware("http")
async def no_store(request: Request, call_next):
    resp = await call_next(request)
    if request.url.path.startswith("/api/") or request.url.path.startswith("/preview/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


# ── pages ───────────────────────────────────────────────────────────────

@app.get("/favicon.ico", include_in_schema=False)
def favicon_ico():
    """Same Home Economics mark as the main site, so bookmarks and tabs for the
    editor, the web edition and the PDFs carry the icon."""
    return FileResponse(STATIC / "favicon.ico", media_type="image/x-icon",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/icon.svg", include_in_schema=False)
def favicon_svg():
    return FileResponse(STATIC / "icon.svg", media_type="image/svg+xml",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    if not _authed(request):
        return RedirectResponse("/login", status_code=302)
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, bad: int = 0):
    if _authed(request):
        return RedirectResponse("/", status_code=302)
    html = (STATIC / "login.html").read_text()
    return HTMLResponse(html.replace("{{ERROR}}", "Wrong password." if bad else ""))


@app.post("/login")
async def login(request: Request):
    form = await request.form()
    if auth.password_ok(str(form.get("password", ""))):
        return _set_cookie(RedirectResponse("/", status_code=303))
    return RedirectResponse("/login?bad=1", status_code=303)


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=302)
    resp.delete_cookie(auth.COOKIE)
    return resp


@app.get("/magic")
def magic(d: str, k: str):
    if not auth.magic_ok(d, k, drafts.today_et()):
        raise HTTPException(status_code=403, detail="link expired or invalid")
    return _set_cookie(RedirectResponse(f"/?d={d}", status_code=302))


# ── public web pages (web.py; owner, 15 Dec 2026: archive online, shareable themes, sign-up on the page) ──

def _visitor(request: Request) -> dict:
    return {"ua": request.headers.get("user-agent"), "subscriber": request.cookies.get("noon_sub") == "1"}


def _page(html: str, private: bool = False) -> HTMLResponse:
    return HTMLResponse(html, headers={"Cache-Control": "no-store" if private else "public, max-age=300"})


@app.get("/latest", response_class=HTMLResponse)
def latest(request: Request, k: str | None = None, s: str | None = None, src: str | None = None):
    """Public 'Read on the web' page: the latest sent edition. Free unless the premium key from a premium email is
    present. Sign-up box on top for anyone who is not a subscriber."""
    import web
    dates = web.sent_dates()
    row = web.sent_row(dates[0]) if dates else None
    if row is None:
        raise HTTPException(status_code=404, detail="no edition yet")
    v = _visitor(request); key_ok = auth.web_token_ok(k)
    web.log_view("latest", row["date"], None, src, s if web.share_token_ok(s) else None, key_ok, v["ua"])
    return _page(web.edition_page(row, latest=True, key_ok=key_ok, share_tok=s, src=src, subscriber=v["subscriber"]),
                 private=bool(k or s or v["subscriber"]))


@app.get("/archive", response_class=HTMLResponse)
def archive(request: Request, src: str | None = None, q: str | None = None):
    import web
    v = _visitor(request)
    web.log_view("archive-search" if q else "archive", "", None, src, None, False, v["ua"])
    return _page(web.archive_page(src, v["subscriber"], q), private=v["subscriber"] or bool(q))


@app.get("/e/{date}", response_class=HTMLResponse)
def edition(request: Request, date: str, k: str | None = None, s: str | None = None, src: str | None = None):
    import web
    row = web.sent_row(date)
    if row is None:
        raise HTTPException(status_code=404, detail="no such edition")
    v = _visitor(request); key_ok = auth.web_token_ok(k)
    web.log_view("edition", date, None, src, s if web.share_token_ok(s) else None, key_ok, v["ua"])
    return _page(web.edition_page(row, latest=False, key_ok=key_ok, share_tok=s, src=src, subscriber=v["subscriber"]),
                 private=bool(k or s or v["subscriber"]))


@app.get("/e/{date}/{slug}", response_class=HTMLResponse)
def theme(request: Request, date: str, slug: str, k: str | None = None, s: str | None = None, src: str | None = None,
          share: str | None = None):
    import web
    row = web.sent_row(date)
    if row is None and date == drafts.today_et() and web.share_token_ok(s):
        row = drafts.get(date)   # today's edition before the send: reachable only through a share link (test sends)
    m = re.match(r"^(\d{1,2})(?:-|$)", slug)
    if row is None or not m:
        raise HTTPException(status_code=404, detail="no such theme")
    t = next((t for t in web.themes(row["json"]) if t["n"] == int(m.group(1))), None)
    if t is None:
        raise HTTPException(status_code=404, detail="no such theme")
    if slug != f"{t['n']}-{t['slug']}":          # an old or shortened address: send it to the permanent one
        q = request.url.query
        return RedirectResponse(t["path"] + (f"?{q}" if q else ""), status_code=301)
    v = _visitor(request); key_ok = auth.web_token_ok(k); s_ok = web.share_token_ok(s)
    full, _live = web.access(t, s_ok, key_ok)
    web.log_view("share-open" if share else "theme", date, t["n"], src, s if s_ok else None, full, v["ua"])
    return _page(web.theme_page(row, t, share_tok=s, key_ok=key_ok, share_mode=bool(share), src=src, subscriber=v["subscriber"]),
                 private=bool(k or s or share or v["subscriber"]))


@app.get("/sharecard/{date}/{n}.png")
def sharecard(date: str, n: int):
    import web
    f = web.card_for(date, n)
    if f is None:
        raise HTTPException(status_code=404, detail="no such card")
    return FileResponse(str(f), media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/sitemap.xml")
def sitemap():
    import web
    return Response(web.sitemap_xml(), media_type="application/xml", headers={"Cache-Control": "public, max-age=3600"})


@app.get("/robots.txt")
def robots():
    import web
    return Response(web.ROBOTS, media_type="text/plain", headers={"Cache-Control": "public, max-age=3600"})


@app.post("/api/signup")
def web_signup(request: Request, body: dict[str, Any] = Body(...)):
    """Public: the sign-up box on the web pages. Hands the address to the site's own subscribe endpoint."""
    import web
    ip = (request.headers.get("x-forwarded-for") or (request.client.host if request.client else "") or "unknown").split(",")[0].strip()
    code, out = web.signup(str(body.get("email") or ""), str(body.get("website") or ""), body.get("source"), body.get("share"), ip)
    return JSONResponse(out, status_code=code)


@app.get("/latest.pdf")
def latest_pdf():
    """Public: the most recent edition PDF (written after each send). This
    is the social version — the free edition with sign-up copy."""
    import pdf
    f = pdf.PDF_DIR / "latest-free.pdf"
    if not f.exists():
        raise HTTPException(status_code=404, detail="no PDF yet")
    return FileResponse(str(f), media_type="application/pdf",
                        headers={"Cache-Control": "no-store", "Content-Disposition": "inline; filename=\"Housing at Noon.pdf\""})


@app.get("/latest-premium.pdf")
def latest_premium_pdf(request: Request):
    """Owner: the most recent premium edition PDF (every theme, live links)."""
    _require(request)
    import pdf
    f = pdf.PDF_DIR / "latest.pdf"
    if not f.exists():
        raise HTTPException(status_code=404, detail="no PDF yet")
    return FileResponse(str(f), media_type="application/pdf",
                        headers={"Cache-Control": "no-store", "Content-Disposition": "inline; filename=\"Housing at Noon premium.pdf\""})


@app.get("/pdf/{date}")
def draft_pdf(request: Request, date: str, tier: str = "premium"):
    """Owner: render this draft to PDF now and show it (tier: premium | free | social)."""
    _require(request)
    import pdf
    row = drafts.get(date)
    if row is None:
        raise HTTPException(status_code=404, detail="no such draft")
    tier = tier if tier in ("premium", "free", "social") else "free"
    out = pdf.PDF_DIR / "preview" / f"Housing at Noon {date} {tier}.pdf"
    pdf.make_pdf(row["json"], out, tier)
    return FileResponse(str(out), media_type="application/pdf",
                        headers={"Cache-Control": "no-store",
                                 "Content-Disposition": f"inline; filename=\"Housing at Noon {date}.pdf\""})


# ── own-chart updater (owner, 16 Oct 2026) ─────────────────────────────
# "We need to integrate into the system an updater. It needs to be clever to figure out whether that chart needs
# updating or not." The callback stage (GitHub Actions) asks here when a callback's chart is an out-of-date time
# series; own_chart_refresh.py decides, re-renders and hosts. Auth: x-refresh-token (HMAC of PULSE_UNSUB_SECRET,
# which both sides already hold) or the editor session.
_REFRESH_LOCKS: dict[str, threading.Lock] = {}


def _refresh_token() -> str:
    import hmac
    sec = os.environ.get("PULSE_UNSUB_SECRET", "")
    return hmac.new(sec.encode(), b"own-chart-refresh", hashlib.sha256).hexdigest() if sec else ""


# Welcome edition (owner, 20 Oct 2026): "when someone signs up, it emails them the most recent edition". The portal's
# sign-up route posts {email} here with x-welcome-token = HMAC(PULSE_UNSUB_SECRET, "welcome:" + email); welcome.py
# sends the latest free edition with a note on top. Sent in a thread so the portal's call returns at once.
def _welcome_token(email: str) -> str:
    import hmac
    sec = os.environ.get("PULSE_UNSUB_SECRET", "")
    return hmac.new(sec.encode(), f"welcome:{email.strip().lower()}".encode(), hashlib.sha256).hexdigest() if sec else ""


@app.post("/api/welcome")
def welcome_api(request: Request, body: dict[str, Any] = Body(...)):
    import hmac
    email = str(body.get("email") or "").strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise HTTPException(status_code=400, detail="email")
    want = _welcome_token(email)
    if not ((want and hmac.compare_digest(request.headers.get("x-welcome-token", ""), want)) or _authed(request)):
        raise HTTPException(status_code=401, detail="not authorised")
    import welcome

    def _go():
        try:
            welcome.send_welcome(email)
        except Exception as e:  # noqa: BLE001
            logging.getLogger("noon.welcome").warning(f"welcome edition to {email} failed: {e}")
    threading.Thread(target=_go, daemon=True).start()
    return JSONResponse({"ok": True, "email": email})


@app.post("/api/own-chart-refresh")
def own_chart_refresh_api(request: Request, body: dict[str, Any] = Body(...)):
    import hmac
    want = _refresh_token()
    if not ((want and hmac.compare_digest(request.headers.get("x-refresh-token", ""), want)) or _authed(request)):
        raise HTTPException(status_code=401, detail="not authorised")
    slug = str(body.get("slug") or "")
    try:
        n = int(body.get("n") or 0)
    except (TypeError, ValueError):
        n = 0
    as_of = str(body.get("as_of") or "")[:10] or None
    if not re.fullmatch(r"[a-z0-9-]{1,200}", slug) or n < 1 or (as_of and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", as_of)):
        raise HTTPException(status_code=400, detail="slug, n, as_of")
    timeout = max(20, min(int(body.get("timeout") or 90), 90))
    import own_chart_refresh
    lock = _REFRESH_LOCKS.setdefault(f"{slug}/{n}", threading.Lock())
    if not lock.acquire(timeout=timeout):
        return JSONResponse({"status": "stale-unrefreshable", "current_url": None, "reason": "another refresh of this chart is running"})
    try:
        res = own_chart_refresh.refresh_and_record(slug, n, as_of=as_of, timeout=timeout)
    except Exception as e:  # noqa: BLE001
        logger.exception("own-chart refresh failed")
        res = {"status": "stale-unrefreshable", "current_url": None, "reason": f"{type(e).__name__}: {e}"[:300]}
    finally:
        lock.release()
    return JSONResponse(res)


# Recency rule for callbacks (owner, 22 Oct 2026: "You've put in the mortgage payments versus higher home prices driving
# higher affordability costs repeatedly in every edition this week."). The callback stage on GitHub Actions has no copy of
# the sent editions, so it asks here which of his pieces ran in the last n sent editions. Same token as the updater.
@app.get("/api/own-recent-usage")
def own_recent_usage_api(request: Request, before: str = "", n: int = 10):
    import hmac
    want = _refresh_token()
    if not ((want and hmac.compare_digest(request.headers.get("x-refresh-token", ""), want)) or _authed(request)):
        raise HTTPException(status_code=401, detail="not authorised")
    before = before[:10] or drafts.today_et()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", before):
        raise HTTPException(status_code=400, detail="before")
    from analysis.own_callbacks import usage_from_drafts_db
    return JSONResponse({"before": before, "editions": usage_from_drafts_db(drafts.NOON_DB, before, max(1, min(n, 30)))})


@app.get("/api/recent-entries")
def recent_entries_api(request: Request, before: str = "", n: int = 5):
    """Entries of the last n sent editions before a date (pipeline first draft, sent text, owner-deleted entries), for the
    GitHub Actions repeat filter (analysis/repeat_filter.py). Same auth as /api/own-recent-usage."""
    import hmac
    want = _refresh_token()
    if not ((want and hmac.compare_digest(request.headers.get("x-refresh-token", ""), want)) or _authed(request)):
        raise HTTPException(status_code=401, detail="not authorised")
    before = before[:10] or drafts.today_et()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", before):
        raise HTTPException(status_code=400, detail="before")
    from analysis.repeat_filter import recent_entries_from_drafts_db
    return JSONResponse({"before": before, "editions": recent_entries_from_drafts_db(drafts.NOON_DB, before, max(1, min(n, 10)))})


@app.get("/health")
def health():
    return {"ok": True, "send_mode": paths.SEND_MODE, "today": drafts.today_et()}


# ── API ─────────────────────────────────────────────────────────────────

def _payload(row: dict) -> dict:
    shown, total = render.free_count(row["json"])
    return {
        "date": row["date"], "version": row["version"], "status": row["status"],
        "status_label": sendflow.status_label(row),
        "date_label": render.date_label(row["date"]),
        "sent_at": row.get("sent_at"), "send_log": row.get("send_log"),
        "updated_at": row["updated_at"], "source_id": row.get("source_id"),
        "free_shown": shown, "total": total, "json": row["json"],
        "today": drafts.today_et(), "send_mode": paths.SEND_MODE,
    }


@app.get("/api/draft")
def get_draft(request: Request, d: str = Query("today")):
    _require(request)
    date = drafts.today_et() if d == "today" else d
    row = drafts.get(date)
    if row is None and date == drafts.today_et():
        row = ingest.ingest(date)
    if row is None:
        raise HTTPException(status_code=404, detail=f"No brief for {date} yet.")
    return _payload(row)


@app.put("/api/draft/{date}")
def put_draft(request: Request, date: str, body: dict[str, Any] = Body(...)):
    _require(request)
    version = body.get("version")
    obj = body.get("json")
    if not isinstance(version, int) or not isinstance(obj, dict):
        raise HTTPException(status_code=400, detail="need {version:int, json:object}")
    obj["date"] = date
    try:
        row = drafts.save(date, obj, version)
    except KeyError:
        raise HTTPException(status_code=404, detail="no such draft")
    except drafts.Conflict as c:
        return JSONResponse(status_code=409, content={"detail": "draft changed elsewhere",
                                                     "current": _payload(c.current)})
    return _payload(row)


@app.post("/api/draft/{date}/status")
def set_status(request: Request, date: str, body: dict[str, Any] = Body(...)):
    _require(request)
    status = body.get("status")
    if status not in ("draft", "held"):
        raise HTTPException(status_code=400, detail="status must be draft or held")
    row = drafts.get(date)
    if row is None:
        raise HTTPException(status_code=404, detail="no such draft")
    if row["status"] == "sent":
        raise HTTPException(status_code=400, detail="already sent")
    was = row["status"]
    payload = _payload(drafts.set_status(date, status))
    if status == "draft" and was == "held" and date == drafts.today_et():
        ph = sendflow.phase(date)
        if ph == "after_send":
            # Released after the 11:59 timer already looked: send now through the same claim the timer uses.
            # Claim inside the request (atomic, same claim as the timer), send in a thread.
            if drafts.claim_send(date, "release"):
                threading.Thread(target=_send_after_release, args=(date,), daemon=True).start()
                payload = _payload(drafts.get(date))
                payload["notice"] = ("Released after the send time — sending now. "
                                     "The status changes to Sent when it finishes.")
            else:
                payload["notice"] = "A send for this edition is already in progress or done."
        elif ph == "after_cutoff":
            payload["notice"] = (f"Released after the {sendflow.CUTOFF_LABEL} cutoff, so it will not send "
                                 "automatically. Use Send now to send it.")
    return payload


def _send_after_release(date: str) -> None:
    outcome, text = sendflow.send_edition(date, "release", claimed=True)
    logger.info(f"{date}: release-after-send-time: {outcome}: {text}")


@app.post("/api/draft/{date}/send-test")
def send_test(request: Request, date: str, body: dict[str, Any] = Body(default={})):
    _require(request)
    tier = body.get("tier", "free")
    if tier not in ("free", "premium"):
        raise HTTPException(status_code=400, detail="tier must be free or premium")
    row = drafts.get(date)
    if row is None:
        raise HTTPException(status_code=404, detail="no such draft")
    ok = sender.send_test(row["json"], tier)
    if not ok:
        raise HTTPException(status_code=502, detail="Resend rejected the test email")
    return {"ok": True, "to": paths.OWNER_EMAIL, "tier": tier}


@app.post("/api/draft/{date}/send-now")
def send_now(request: Request, date: str, body: dict[str, Any] = Body(default={})):
    _require(request)
    if body.get("confirm") is not True:
        raise HTTPException(status_code=400, detail="confirm required")
    row = drafts.get(date)
    if row is None:
        raise HTTPException(status_code=404, detail="no such draft")
    if row["status"] == "sent":
        raise HTTPException(status_code=400, detail="already sent")
    # Claim first (atomic), send second: a second click or the noon timer cannot send twice (owner, 22 Oct 2026).
    if not drafts.claim_send(date, "manual"):
        raise HTTPException(status_code=409, detail="already sent or a send is in progress")
    try:
        ok, line = sender.send_final(row["json"])
    except Exception as e:  # noqa: BLE001
        drafts.release_send(date, repr(e))
        raise
    if not ok:
        drafts.release_send(date, line)
        raise HTTPException(status_code=502, detail=line)
    payload = _payload(drafts.set_status(date, "sent", send_log=f"manual: {line}"))
    # Same PDF step the timer path runs (cli._pdf_after_send); in a thread so
    # the button returns at once. Failures alert the owner, never the reader.
    threading.Thread(target=_pdf_after_send, args=(row["json"],), daemon=True).start()
    return payload


def _pdf_after_send(draft: dict) -> None:
    try:
        import pdf
        pdf.publish_pdf(draft)
    except Exception as e:  # noqa: BLE001
        logger.error(f"pdf generation failed after manual send: {e}")
        sender.send_alert("PDF generation failed", str(e))


@app.post("/api/draft/{date}/reset")
def reset_draft(request: Request, date: str):
    _require(request)
    row = drafts.get(date)
    if row and row["status"] == "sent":
        raise HTTPException(status_code=400, detail="already sent")
    new = ingest.ingest(date, replace=True)
    if new is None:
        raise HTTPException(status_code=404, detail="no stored brief to rebuild from")
    return _payload(new)


# ── image upload ───────────────────────────────────────────────────────

def _convert_to_png(data: bytes) -> bytes | None:
    """Any image Pillow can decode (HEIC from an iPhone via pillow-heif, WebP, GIF,
    TIFF, BMP) re-encoded as PNG; None when it is not an image. Added 2026-09-08 after
    the owner's first upload from a phone was refused as 'only PNG or JPEG'."""
    try:
        import io
        from PIL import Image
        try:
            import pillow_heif
            pillow_heif.register_heif_opener()
        except Exception:
            pass
        im = Image.open(io.BytesIO(data))
        im.load()
        if im.mode not in ("RGB", "RGBA"):
            im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
        out = io.BytesIO()
        im.save(out, format="PNG", optimize=True)
        return out.getvalue()
    except Exception as e:  # noqa: BLE001
        logger.info(f"upload is not a decodable image: {e}")
        return None


def _image_kind(data: bytes) -> str | None:
    """'png' or 'jpg' from the file's magic bytes; None for anything else."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    return None


def _image_size(data: bytes, kind: str) -> tuple[int, int]:
    """(width, height) — Pillow when available, else read from the header."""
    try:
        import io
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            return int(im.width), int(im.height)
    except Exception:  # noqa: BLE001  (no Pillow, or an odd file)
        pass
    if kind == "png" and len(data) >= 24:
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h)
    if kind == "jpg":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            seg_len = struct.unpack(">H", data[i + 2:i + 4])[0]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return int(w), int(h)
            i += 2 + seg_len
    return 0, 0


@app.post("/api/upload")
async def upload_image(request: Request, file: UploadFile = File(...)):
    """Store one PNG or JPEG for use as ![caption](url) in a summary."""
    _require(request)
    data = await file.read(IMAGE_MAX_BYTES + 1)
    if len(data) > IMAGE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="image is over 8 MB")
    kind = _image_kind(data)
    if not kind:
        converted = _convert_to_png(data)
        if converted is None:
            raise HTTPException(status_code=400, detail="that file is not an image this editor can read (PNG, JPEG, HEIC, WebP, GIF, TIFF)")
        if len(converted) > IMAGE_MAX_BYTES:
            raise HTTPException(status_code=413, detail="image is over 8 MB after conversion")
        data, kind = converted, "png"
    width, height = _image_size(data, kind)
    now = datetime.now(timezone.utc)
    rel = f"{now:%Y}/{now:%m}/{hashlib.sha1(data).hexdigest()[:12]}.{kind}"
    dest = IMAGES_DIR / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not dest.exists():
        dest.write_bytes(data)
    logger.info(f"image stored: {rel} ({len(data):,} bytes, {width}x{height})")
    return {"url": f"{paths.BASE_URL}/images/{rel}", "width": width, "height": height, "bytes": len(data)}


# One render at a time: the page load, the Re-render button and the noon send's render all
# write the same files.
_CARDS_LOCK = threading.Lock()
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _cards_date(date: str) -> dict:
    if not _DATE_RE.match(date):
        raise HTTPException(status_code=404, detail="no such draft")
    row = drafts.get(date)
    if row is None:
        raise HTTPException(status_code=404, detail="no such draft")
    return row


def _render_cards(row: dict) -> None:
    import cards
    with _CARDS_LOCK:
        cards.publish_cards(row["json"])


def _cards_payload(date: str) -> dict:
    """The card panel's data: the last render's manifest plus the stored overrides."""
    import json as _json
    import cards
    mf = cards.manifest_path(date)
    if not mf.exists():
        raise HTTPException(status_code=409, detail="cards not rendered yet")
    m = _json.loads(mf.read_text())
    ovs = drafts.card_overrides(date)

    def img(n: int) -> str:
        f = cards.CARDS_DIR / f"Housing at Noon {date} card{n}.png"
        v = f.stat().st_mtime_ns if f.exists() else 0
        return f"/cards/{date}/{n}?v={v}"

    out = []
    for c in m["cards"]:
        ov = ovs.get(c["pos"])
        out.append({
            "pos": c["pos"], "n": c["n"], "num": c["num"],
            # the panel shows the owner's full text when there is one (the image may have cut it)
            "title": (ov["title"] if ov and ov["title"].strip() else c["title"]),
            "body": (ov["body"] if ov and ov["body"].strip() else c["full_body"]),
            "budget": c["budget"], "has_override": ov is not None,
            "gen_title": c["gen_title"], "title_px": c["title_px"], "title_wrap": c["title_wrap"],
            "shown_chars": c["chars"], "cut": c["cut"], "missing": c["missing"], "how": c["how"],
            "image": img(c["n"]), "updated_at": ov["updated_at"] if ov else None,
        })
    pdf = cards.CARDS_DIR / f"Housing at Noon {date} carousel.pdf"
    cta = m["cta"]
    return {"date": date, "date_label": render.date_label(date), "rendered_at": m["rendered_at"],
            "cards": out,
            "cta": {"pos": 0, "n": cta["n"], "desc": cta["desc"], "default_desc": cta["default_desc"],
                    "has_override": 0 in ovs, "image": img(cta["n"])},
            "pdf": f"/cards/{date}/carousel.pdf?v={pdf.stat().st_mtime_ns if pdf.exists() else 0}",
            "title_limits": {"max_px": 54, "min_px": 40, "width_px": 920, "tracking_em": -0.03}}


@app.get("/cards/{date}", response_class=HTMLResponse)
def draft_cards(request: Request, date: str):
    """Owner: render this draft's social cards and the carousel PDF now, and show them
    for saving, each with a text panel for editing it. Owner's rules (28-29 Sep 2026): no
    posting step, he posts them himself; no intro card; every free theme on ONE card at a
    constant 36 px body, condensed by Claude when it is too long (no continuation cards),
    then a closing sign-up card; for Instagram and X carousels and a LinkedIn document PDF.
    "I want a way to edit the text, some kind of editor, like the main one": the panel's
    text is stored as an override (drafts.card_overrides) and used by every later render.
    The first render of a date calls Claude (a few cents); later renders use
    ~/work/noon/cards_cache.json, and edited cards never call it.

    Uses publish_cards, so they land in the normal cards folder and mirror to Dropbox
    immediately; the send's own render later overwrites both copies (with the overrides)."""
    _require(request)
    row = _cards_date(date)
    _render_cards(row)
    return FileResponse(STATIC / "cards.html", headers={"Cache-Control": "no-store"})


@app.get("/api/cards/{date}")
def api_cards(request: Request, date: str):
    _require(request)
    row = _cards_date(date)
    import cards
    if not cards.manifest_path(date).exists():
        _render_cards(row)
    return _cards_payload(date)


@app.put("/api/cards/{date}/{pos}")
def api_card_put(request: Request, date: str, pos: int, body: dict[str, Any] = Body(...)):
    """Store the owner's text for one card. No render and no Claude call here."""
    _require(request)
    _cards_date(date)
    title, text = body.get("title", ""), body.get("body", "")
    if not isinstance(title, str) or not isinstance(text, str):
        raise HTTPException(status_code=400, detail="need {title: string, body: string}")
    if len(title) > 300 or len(text) > 6000:
        raise HTTPException(status_code=400, detail="text too long")
    if pos < 0 or pos > 12:
        raise HTTPException(status_code=404, detail="no such card")
    if pos == 0:
        title = ""
    if not title.strip() and not text.strip():
        drafts.delete_card_override(date, pos)
        return {"ok": True, "has_override": False}
    r = drafts.set_card_override(date, pos, " ".join(title.split()), text.replace("\r", "").strip())
    return {"ok": True, "has_override": True, "updated_at": r["updated_at"]}


@app.delete("/api/cards/{date}/{pos}")
def api_card_delete(request: Request, date: str, pos: int):
    _require(request)
    _cards_date(date)
    return {"ok": True, "removed": drafts.delete_card_override(date, pos)}


@app.post("/api/scan/draft")
def api_scan_draft(request: Request, body: dict = Body(...)):
    """Draft one theme's scannable summary (owner, 18 Dec 2026): What happened / Why it matters / My take, the free
    edition's verdict, the highlighted phrases and a short title, from the theme's CURRENT title and text as sent by the
    editor. Nothing is saved here; the editor puts the result on the entry and saves it with the draft."""
    _require(request)
    import scan
    title, summary = str(body.get("title") or ""), str(body.get("summary") or "")
    if not summary.strip():
        raise HTTPException(status_code=400, detail="the theme has no text to summarise")
    try:
        return scan.draft_theme(title, summary)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"scan draft failed: {e}")
        raise HTTPException(status_code=502, detail="Drafting the summary failed; try again in a moment.")


@app.post("/api/cards/{date}/render")
def api_cards_render(request: Request, date: str):
    _require(request)
    row = _cards_date(date)
    _render_cards(row)
    return _cards_payload(date)


@app.get("/cards-font/medium.otf")
def cards_font(request: Request):
    """The card title font (ABC Oracle Edu Medium), owner only, so the card panel can
    measure whether a typed title fits on one line."""
    _require(request)
    f = Path(os.environ.get("NOON_CARDS_FONT", str(Path.home() / ".local/share/fonts/ABCOracle-Medium.otf")))
    if not f.exists():
        raise HTTPException(status_code=404, detail="font not found")
    return FileResponse(str(f), media_type="font/otf", headers={"Cache-Control": "private, max-age=86400"})


@app.get("/cards/{date}/carousel.pdf")
def draft_cards_pdf(request: Request, date: str):
    _require(request)
    import cards
    f = cards.CARDS_DIR / f"Housing at Noon {date} carousel.pdf"
    if "/" in date or not f.exists():
        raise HTTPException(status_code=404, detail="carousel not rendered")
    return FileResponse(str(f), media_type="application/pdf",
                        headers={"Cache-Control": "no-store",
                                 "Content-Disposition": f'attachment; filename="Housing at Noon {date} carousel.pdf"'})


@app.get("/cards/{date}/{n}")
def draft_card_png(request: Request, date: str, n: int):
    _require(request)
    import cards
    f = cards.CARDS_DIR / f"Housing at Noon {date} card{int(n)}.png"
    if not f.exists():
        raise HTTPException(status_code=404, detail="card not rendered")
    return FileResponse(str(f), media_type="image/png",
                        headers={"Cache-Control": "no-store",
                                 "Content-Disposition": f'inline; filename="Housing at Noon {date} card{int(n)}.png"'})


@app.get("/api/drafts")
def list_drafts(request: Request):
    _require(request)
    return drafts.list_recent()


@app.get("/preview/{date}", response_class=HTMLResponse)
def preview(request: Request, date: str, tier: str = "free"):
    _require(request)
    row = drafts.get(date)
    if row is None:
        raise HTTPException(status_code=404, detail="no such draft")
    tier = "premium" if tier == "premium" else "free"
    return HTMLResponse(render.preview(row["json"], tier))


# ── LinkedIn sources ────────────────────────────────────────────────────

@app.get("/sources", response_class=HTMLResponse)
def sources_page(request: Request):
    if not _authed(request):
        return RedirectResponse("/login", status_code=302)
    return FileResponse(STATIC / "sources.html", headers={"Cache-Control": "no-store"})


@app.get("/api/sources")
def sources_list(request: Request):
    _require(request)
    return sources.overview()


@app.post("/api/sources/include")
def sources_include(request: Request, body: dict[str, Any] = Body(...)):
    _require(request)
    try:
        return sources.set_included(str(body.get("key") or ""), bool(body.get("include")))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/sources/fetch")
def sources_fetch(request: Request, body: dict[str, Any] = Body(...)):
    _require(request)
    try:
        return sources.fetch_previews([str(k) for k in body.get("keys") or []])
    except Exception as e:  # noqa: BLE001
        logger.exception("sources fetch failed")
        raise HTTPException(status_code=502, detail=f"Apify fetch failed: {e}")


@app.post("/api/sources/publish")
def sources_publish(request: Request):
    _require(request)
    try:
        return sources.publish()
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))


# ── Resend webhook (owner, 21 Oct 2026: click tracking for premium marketing) ─────────
# Public endpoint; authenticity comes from the Svix signature, not the editor cookie.
@app.post("/hooks/resend", include_in_schema=False)
async def resend_hook(request: Request):
    body = await request.body()
    if not clicks.verify(body, request.headers):
        raise HTTPException(status_code=401, detail="bad signature")
    # Owner, 9 Nov 2026: queue and answer at once; clicks.py writes the queue in batches (see its background writer).
    try:
        clicks.enqueue(body, request.headers.get("svix-id", ""), on_fresh=_resend_event_fresh)
    except ValueError:
        raise HTTPException(status_code=400, detail="bad json")
    return {"ok": True, "queued": True}


def _resend_event_fresh(body: bytes) -> None:
    """Runs in the clicks writer thread for each newly stored event."""
    # Owner, 25 Oct 2026: a spam complaint unsubscribes the reader at once (complaints.py); in its own thread so
    # the writer keeps going while Clerk and Telegram are called.
    if b"email.complained" not in body:
        return
    import complaints
    threading.Thread(target=complaints.handle_webhook_event, args=(body,), daemon=True).start()


# ── audio edition (owner, 17 Dec 2026): he records the edition, readers get a Listen button ─────────
# audio.py holds the files, the ffmpeg step and the audience switch (NOON_AUDIO_AUDIENCE: all | paid).
import audio  # noqa: E402


def _audio_date(date: str) -> str:
    date = drafts.today_et() if date == "today" else date
    if not audio.DATE_RE.match(date):
        raise HTTPException(status_code=404, detail="no such date")
    return date


def _audio_version(request: Request, date: str, k: str | None, which: str | None = None) -> str | None:
    """"full", "free" or None. The signed-in owner can ask for either file before approving (?which=); a reader gets
    the full take with the premium key (or when the audience is "all"), the free cut otherwise (audio.version_for)."""
    if _authed(request) and which in ("full", "free"):
        return audio.version_for(date, True, which)
    if _authed(request) and not audio.available(date):
        return audio.version_for(date, True, "full")
    return audio.version_for(date, auth.web_token_ok(k))


@app.get("/record", response_class=HTMLResponse)
def record_page(request: Request):
    if not _authed(request):
        return RedirectResponse("/login", status_code=303)
    return HTMLResponse((STATIC / "record.html").read_text(), headers={"Cache-Control": "no-store"})


@app.get("/api/audio/{date}")
def audio_status(request: Request, date: str):
    _require(request)
    date = _audio_date(date)
    return dict(audio.status(date), date=date, label=render.date_label(date), audience=audio.audience(),
                listen_url=f"{paths.BASE_URL}/listen/{date}")


@app.post("/api/audio/{date}")
async def audio_upload(request: Request, date: str, file: UploadFile = File(...)):
    """One raw recording (from the Record page or any audio file). Stored, then processed in a thread."""
    _require(request)
    date = _audio_date(date)
    ext = (file.filename or "").rsplit(".", 1)[-1] if "." in (file.filename or "") else "webm"

    def chunks():
        while True:
            c = file.file.read(1024 * 1024)
            if not c:
                return
            yield c
    try:
        raw = audio.save_raw(date, ext, chunks())
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    audio.process_async(date, raw)
    return dict(audio.status(date), date=date)


@app.post("/api/audio/{date}/approve")
def audio_approve(request: Request, date: str, body: dict = Body(default={})):
    _require(request)
    date = _audio_date(date)
    try:
        on = bool(body.get("on", True))
        if on:   # the draft's free/premium split may have changed since the recording was cut
            audio.refresh_free(date)
        return dict(audio.approve(date, on), date=date)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/audio/{date}/recut")
def audio_recut(request: Request, date: str):
    """Cut the free version again from the same take, against the draft as it is now."""
    _require(request)
    date = _audio_date(date)
    return dict(audio.refresh_free(date), date=date)


@app.delete("/api/audio/{date}")
def audio_delete(request: Request, date: str):
    _require(request)
    return audio.remove(_audio_date(date))


@app.get("/audio/{name}")
def audio_file(request: Request, name: str, k: str | None = None, which: str | None = None):
    m = re.match(r"^(\d{4}-\d{2}-\d{2})\.mp3$", name)
    ver = _audio_version(request, m.group(1), k, which) if m else None
    if not ver:
        raise HTTPException(status_code=404, detail="no audio for that date")
    return FileResponse(audio.free_path(m.group(1)) if ver == "free" else audio.mp3_path(m.group(1)), media_type="audio/mpeg",
                        headers={"Cache-Control": "no-store" if _authed(request) else "private, max-age=3600"})


@app.post("/api/listen-event", include_in_schema=False)
async def listen_event(request: Request):
    """Public: the listening page reports play / quarter marks / end / leave (web.log_listen). Always answers 204."""
    try:
        raw = await request.body()
        if len(raw) <= 400:
            import json as _json
            import web
            b = _json.loads(raw)
            if audio.DATE_RE.match(str(b.get("d", ""))):
                web.log_listen(str(b["d"]), str(b.get("v", "")), str(b.get("sid", "")), str(b.get("ev", "")), int(b.get("pos") or 0), int(b.get("dur") or 0),
                               request.headers.get("user-agent"))
    except Exception:  # noqa: BLE001
        pass
    return Response(status_code=204)


@app.get("/listen/{date}", response_class=HTMLResponse)
def listen(request: Request, date: str, k: str | None = None, src: str | None = None):
    ver = audio.version_for(date, auth.web_token_ok(k)) if audio.DATE_RE.match(date) else None
    if not ver:
        raise HTTPException(status_code=404, detail="no audio for that date")
    if not _authed(request):
        import web
        web.log_view("listen", date, None, src, None, ver == "full", request.headers.get("user-agent"))
    return HTMLResponse(audio.listen_page(date, k if auth.web_token_ok(k) else None, version=ver), headers={"Cache-Control": "no-store"})


# Saving while recording (audio.py, "saving while recording"): the editor posts the recording in pieces as he reads.
@app.post("/api/audio/{date}/part")
async def audio_part(request: Request, date: str, seg: str = Query(...), ext: str = Query("webm"), offset: int = Query(...), secs: float = Query(0)):
    _require(request)
    date = _audio_date(date)
    data = await request.body()
    try:
        return audio.seg_append(date, seg, ext, offset, data, secs)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/audio/{date}/segments")
def audio_segments(request: Request, date: str):
    _require(request)
    return audio.segments(_audio_date(date))


@app.delete("/api/audio/{date}/segments")
def audio_segments_discard(request: Request, date: str, seg: str | None = None):
    _require(request)
    return audio.seg_discard(_audio_date(date), seg)


@app.post("/api/audio/{date}/finish")
def audio_finish(request: Request, date: str):
    """Join what was saved while recording and process it."""
    _require(request)
    date = _audio_date(date)
    try:
        raw = audio.seg_finish(date)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    audio.process_async(date, raw)
    return dict(audio.status(date), date=date)
