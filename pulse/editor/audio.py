"""Audio edition (17 Dec 2026): the owner records himself reading the day's edition; readers get a
Listen button at the top of the email that opens /listen/<date>.

Owner's decisions (17 Dec 2026): no attachment and no public podcast; he records one raw take and all
editing happens here; for the first weeks the audio is for ALL readers, and it goes behind the paywall
in January 2027. That switch is NOON_AUDIO_AUDIENCE in ~/.noon_env: "all" (default) or "paid". In
"paid" mode the page and the file need the premium web key (?k=, the same key as "Read on the web"),
so only the premium email carries a working button.

Files (NOON_AUDIO_DIR, default ~/work/noon/audio):
  raw/<date>-<utc stamp>.<ext>   every upload, as recorded (kept, so an edit can be redone)
  <date>.mp3                     the processed file (mono, -16 LUFS, silence cut at both ends)
  <date>.json                    {state: processing|ready|error, approved, duration, bytes, error, updated}
Nothing here touches the drafts DB. A reader sees audio only when state is ready AND approved is true;
the email gets the button only then, so a send never waits for audio and never links to a missing file.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path

import paths

logger = logging.getLogger("noon.audio")

AUDIO_DIR = Path(os.environ.get("NOON_AUDIO_DIR", str(Path.home() / "work" / "noon" / "audio")))
RAW_DIR = AUDIO_DIR / "raw"
MAX_BYTES = 300 * 1024 * 1024          # a 30-minute uncompressed WAV is about 160 MB
MIN_FREE_BYTES = 2 * 1024 ** 3          # the server disk runs close to full; refuse rather than fill it
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
EXTS = {"webm", "mp4", "m4a", "mp3", "wav", "ogg", "aac", "flac", "aif", "aiff", "caf", "mov"}
_LOCK = threading.Lock()

# Cut rumble below the voice and bring the loudness to the level podcast apps expect. Silence at the two ends is cut
# separately (_sound_span): ffmpeg's silenceremove filter hung on a take with no leading silence (17 Dec 2026).
FILTER = "highpass=f=70,loudnorm=I=-16:TP=-1.5:LRA=11"
# Cleaning before the loudness step: cut rumble, then a mild FFT noise reduction for room hiss (owner, 17 Dec 2026: shared
# office, sensitive microphone; "without degrading the tone"). nr = decibels of reduction; tn=1 tracks the noise floor.
CLEAN = os.environ.get("NOON_AUDIO_CLEAN", "highpass=f=70,afftdn=nr=10:nf=-50:tn=1")
DENOISE_DB = float(os.environ.get("NOON_AUDIO_DENOISE_DB", "12"))   # reduction applied with the sampled noise profile


def _noise_graph(src: list[str]) -> str | None:
    """A filter graph (with a {norm} slot, output [o]) that learns the noise from the take's longest pause, or None.
    `src` is the ffmpeg command up to the input, so times here are relative to the cut take."""
    try:
        e = subprocess.run([*src, "-af", "volumedetect", "-f", "null", "-"], capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL).stderr
        mean = float(re.findall(r"mean_volume: (-?[\d.]+)", e)[-1])
        e = subprocess.run([*src, "-af", f"silencedetect=noise={mean - 12:.1f}dB:d=0.45", "-f", "null", "-"], capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL).stderr
        st = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", e)]
        du = [float(x) for x in re.findall(r"silence_duration: ([\d.]+)", e)]
        pauses = sorted(((d, t) for t, d in zip(st, du) if t > 1.0 and d >= 0.45), reverse=True)
        if not pauses:
            return None
        d, t = pauses[0]
        a0, a1 = t + 0.10, t + min(d, 2.0) - 0.10          # the middle of the pause
        n = a1 - a0
        if n < 0.25:
            return None
        return (f"[0:a]atrim=start={a0:.2f}:end={a1:.2f},asetpts=PTS-STARTPTS[nz];[nz][0:a]concat=n=2:v=0:a=1,highpass=f=70,"
                f"asendcmd=c='0.02 afftdn sn start; {n - 0.02:.2f} afftdn sn stop',afftdn=nr={DENOISE_DB:g}:nf=-40,"
                f"atrim=start={n:.2f},asetpts=PTS-STARTPTS,{{norm}}[o]")
    except Exception:  # noqa: BLE001
        return None


def _sound_span(raw: Path) -> tuple[float, float | None]:
    """(start, length) of the part between the first and the last sound, with a short margin; (0, None) = keep all."""
    try:
        err = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-i", str(raw), "-vn", "-af", "silencedetect=noise=-45dB:d=0.4",
                              "-f", "null", "-"], capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL).stderr
        total = _duration(raw)
        if not total:  # a browser's webm has no duration in its header
            t = re.findall(r"time=(\d+):(\d+):([\d.]+)", err)
            total = int(t[-1][0]) * 3600 + int(t[-1][1]) * 60 + float(t[-1][2]) if t else 0.0
        starts = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", err)]
        ends = [float(x) for x in re.findall(r"silence_end: (-?[\d.]+)", err)]
        begin = ends[0] if starts and starts[0] <= 0.05 and ends else 0.0
        finish = starts[-1] if starts and len(starts) > len(ends) else (starts[-1] if starts and ends and total and ends[-1] >= total - 0.05 else total)
        begin = max(0.0, begin - 0.25)
        finish = min(total, finish + 0.5) if total else finish
        if not total or finish - begin < 5:
            return 0.0, None
        return round(begin, 2), round(finish - begin, 2)
    except Exception:  # noqa: BLE001
        return 0.0, None


def audience() -> str:
    """split (default since 17 Dec 2026): free readers get the free cut, premium readers the full take.
    all: everyone gets the full take. paid: premium readers only."""
    v = os.environ.get("NOON_AUDIO_AUDIENCE", "split").strip().lower()
    return v if v in ("all", "paid", "split") else "split"


def _meta_path(date: str) -> Path:
    return AUDIO_DIR / f"{date}.json"


def voice_path(date: str) -> Path:
    """The cleaned take, voice only: what is transcribed and what both versions are rendered from."""
    return AUDIO_DIR / f"{date}.voice.mp3"


def mp3_path(date: str) -> Path:
    return AUDIO_DIR / f"{date}.mp3"


def status(date: str) -> dict:
    """What the record page shows. {state: none} when nothing has been uploaded for that date."""
    if not DATE_RE.match(date):
        return {"state": "none"}
    try:
        m = json.loads(_meta_path(date).read_text())
    except (OSError, ValueError):
        return {"state": "none"}
    m.setdefault("approved", False)
    return m


def _write_meta(date: str, **kw) -> dict:
    with _LOCK:
        m = status(date)
        m.update(kw)
        m["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        tmp = _meta_path(date).with_suffix(".tmp")
        tmp.write_text(json.dumps(m))
        tmp.replace(_meta_path(date))
        return m


def available(date: str) -> bool:
    """True when readers may hear this date's audio."""
    m = status(date)
    return m.get("state") == "ready" and bool(m.get("approved")) and mp3_path(date).exists()


def free_space_ok() -> bool:
    try:
        return shutil.disk_usage(AUDIO_DIR).free >= MIN_FREE_BYTES
    except OSError:
        return False


def save_raw(date: str, ext: str, chunks) -> Path:
    """Write the upload to raw/. `chunks` yields bytes. Raises ValueError with a plain message."""
    if not DATE_RE.match(date):
        raise ValueError("bad date")
    ext = ext.lower().lstrip(".")
    if ext not in EXTS:
        ext = "webm"
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    if not free_space_ok():
        raise ValueError("the server disk is nearly full, so the recording was not saved")
    dest = RAW_DIR / f"{date}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.{ext}"
    n = 0
    try:
        with open(dest, "wb") as f:
            for c in chunks:
                n += len(c)
                if n > MAX_BYTES:
                    raise ValueError("the recording is over 300 MB")
                f.write(c)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    if n < 2000:
        dest.unlink(missing_ok=True)
        raise ValueError("the recording is empty")
    return dest


def _duration(path: Path) -> float:
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL).stdout.strip()
        return round(float(out), 1)
    except Exception:  # noqa: BLE001
        return 0.0


def process(date: str, raw: Path) -> dict:
    """raw -> <date>.mp3. Blocking (a few seconds per minute of audio); call it from a thread."""
    _write_meta(date, state="processing", approved=False, error=None, raw=raw.name, free=None)
    tmp = AUDIO_DIR / f"{date}.tmp.mp3"
    try:
        begin, length = _sound_span(raw)
        cut = ["-ss", str(begin)] + (["-t", str(length)] if length else [])
        src = ["ffmpeg", "-nostdin", "-hide_banner", "-y", *cut, "-i", str(raw), "-vn"]
        # pass 1 measures the loudness of the cut take; pass 2 applies one fixed gain (falls back to one pass)
        norm = "loudnorm=I=-16:TP=-1.5:LRA=11"
        graph = _noise_graph(src)
        fx = (lambda nm: ["-filter_complex", graph.format(norm=nm), "-map", "[o]"]) if graph else (lambda nm: ["-af", f"{CLEAN},{nm}"])
        try:
            m1 = subprocess.run([*src, *fx(norm + ":print_format=json"), "-f", "null", "-"],
                                capture_output=True, text=True, timeout=900, stdin=subprocess.DEVNULL).stderr
            j = json.loads(m1[m1.rindex("{"):m1.rindex("}") + 1])
            float(j["input_i"])
            norm += (f":measured_I={j['input_i']}:measured_TP={j['input_tp']}:measured_LRA={j['input_lra']}"
                     f":measured_thresh={j['input_thresh']}:offset={j['target_offset']}:linear=true")
        except Exception:  # noqa: BLE001
            pass
        r = subprocess.run([*src, "-loglevel", "error", *fx(norm),
                            "-ac", "1", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "96k", str(tmp)],
                           capture_output=True, text=True, timeout=900, stdin=subprocess.DEVNULL)
        if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 2000:
            raise RuntimeError((r.stderr or "ffmpeg produced no audio").strip()[-300:])
        dur = _duration(tmp)
        if dur < 5:
            raise RuntimeError("the recording has less than five seconds of sound")
        tmp.replace(voice_path(date))
        shutil.copyfile(voice_path(date), mp3_path(date))      # plain take until the produced version replaces it
        m = _write_meta(date, state="ready", approved=False, duration=dur, bytes=mp3_path(date).stat().st_size, error=None,
                        free={"state": "processing"})
        logger.info(f"audio ready: {date} {dur}s {m['bytes']:,} bytes from {raw.name}")
        try:                                                      # long pauses out before the versions are cut
            t = {"pauses": 0, "removed": 0.0}
            for _ in range(3):
                one = tighten_pauses(date)
                t = {"pauses": t["pauses"] + one["pauses"], "removed": round(t["removed"] + one["removed"], 1)}
                if not one["pauses"]:
                    break
            _write_meta(date, tightened=t, duration=_duration(voice_path(date)))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"pauses not tightened for {date}: {e}")
        return refresh_free(date)
    except Exception as e:  # noqa: BLE001
        tmp.unlink(missing_ok=True)
        logger.warning(f"audio processing failed for {date}: {e}")
        return _write_meta(date, state="error", approved=False, error=str(e)[:300])


def process_async(date: str, raw: Path) -> None:
    _write_meta(date, state="processing", approved=False, error=None, raw=raw.name)
    threading.Thread(target=process, args=(date, raw), daemon=True).start()


def approve(date: str, on: bool = True) -> dict:
    m = status(date)
    if m.get("state") != "ready":
        raise ValueError("there is no finished recording for that date")
    return _write_meta(date, approved=bool(on))


def remove(date: str) -> dict:
    """Take the audio down (the raw uploads stay in raw/)."""
    for p in (mp3_path(date), voice_path(date), free_path(date), _words_path(date), _meta_path(date)):
        p.unlink(missing_ok=True)
    return {"state": "none"}


def listen_urls(date: str) -> dict:
    """{tier: url} for the email's Listen button; {} when there is no approved audio. In "paid" mode only
    the premium email gets a link, and it carries the premium web key."""
    if not date or not available(date):
        return {}
    # Owner, 18 Dec 2026: "until I say otherwise, let's not include the audio edition". While this file exists no
    # email, web page, LinkedIn or X article carries a Listen link (recordings are kept). Delete the file to resume.
    if (Path.home() / "work" / "noon" / "audio_paused").exists():
        return {}
    base = f"{paths.BASE_URL}/listen/{date}"
    mode = audience()
    if mode == "all":
        return {"premium": base, "free": base}
    import auth
    urls = {"premium": f"{base}?k={auth.web_token()}"}
    if mode == "split" and free_available(date):
        urls["free"] = base
    return urls


def listen_labels(date: str) -> dict:
    """{tier: "12 min"} to print beside the email's Listen link."""
    m = status(date)
    full = minutes_label(m.get("duration") or 0)
    if audience() == "split":
        return {"premium": full, "free": minutes_label((m.get("free") or {}).get("duration") or 0)}
    return {"premium": full, "free": full}


def version_for(date: str, key_ok: bool, owner_which: str | None = None) -> str | None:
    """Which file a request gets: "full", "free" or None (nothing). owner_which is set only for the signed-in owner."""
    if owner_which in ("full", "free"):
        return owner_which if (owner_which == "full" and mp3_path(date).exists() and status(date).get("state") == "ready") or \
            (owner_which == "free" and free_path(date).exists()) else None
    if not available(date):
        return None
    mode = audience()
    if mode == "all" or key_ok:
        return "full"
    return "free" if mode == "split" and free_available(date) else None


def refresh_free(date: str) -> dict:
    """(Re)cut the free version against the current draft. Never raises; the result is in status(date)["free"]."""
    try:
        import drafts
        row = drafts.get(date)
        if row is None:
            return _write_meta(date, free={"state": "error", "error": "there is no draft for that date yet, so the free version cannot be cut"})
        return build_free(date, row["json"])
    except Exception as e:  # noqa: BLE001
        return _write_meta(date, free={"state": "error", "error": str(e)[:300]})


def minutes_label(seconds: float) -> str:
    m = max(1, int(round((seconds or 0) / 60)))
    return f"{m} min"


# ── the public page ─────────────────────────────────────────────────────

def listen_page(date: str, key: str | None, src: str = "", version: str = "full") -> str:
    """One big play button, speed buttons, lock-screen controls (Media Session), a link to the text."""
    import html as h
    import render
    m = status(date)
    fr = m.get("free") or {}
    secs = (fr.get("duration") if version == "free" else m.get("duration")) or 0
    upsell = ""
    if version == "free" and audience() == "split":
        from delivery.variants import UPGRADE_WALL_URL
        n = int(fr.get("premium_themes") or 0)
        more = (f"The premium edition has {n} more {'theme' if n == 1 else 'themes'} today, in a {minutes_label(m.get('duration') or 0)} recording."
                if n else "Premium subscribers get the full recording every day.")
        upsell = (f'<p class="u">This is the free edition. {more} '
                  f'<a href="{h.escape(UPGRADE_WALL_URL.replace("src=email", "src=listen"), quote=True)}">Upgrade to premium</a></p>')
    label = render.date_label(date)
    q = f"?k={h.escape(key, quote=True)}" if key else ""
    read = f"{paths.BASE_URL}/e/{date}{q}"
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Listen: Housing at Noon, {h.escape(label)}</title>
<meta name="robots" content="noindex"><link rel="icon" href="/favicon.ico">
<style>
@font-face {{ font-family:"ABC Oracle Edu"; src:url("/images/fonts/ABCOracle-Regular-latin-v1.woff2") format("woff2"); font-weight:400; font-display:swap; }}
@font-face {{ font-family:"ABC Oracle Edu"; src:url("/images/fonts/ABCOracle-Medium-latin-v1.woff2") format("woff2"); font-weight:500 600; font-display:swap; }}
@font-face {{ font-family:"ABC Oracle Edu"; src:url("/images/fonts/ABCOracle-Bold-latin-v1.woff2") format("woff2"); font-weight:700; font-display:swap; }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:#fff; color:#3D3733; font-family:"ABC Oracle Edu",-apple-system,BlinkMacSystemFont,"Helvetica Neue",Helvetica,Arial,sans-serif; font-size:16px; line-height:1.5; }}
.w {{ max-width:560px; margin:0 auto; padding:0 20px 72px; }}
.top {{ font-weight:400; font-size:15px; letter-spacing:-0.01em; padding:18px 0 16px; border-bottom:1px solid #3D3733; }}
h1 {{ font-size:34px; line-height:1.12; font-weight:700; letter-spacing:-0.02em; margin:44px 0 10px; }}
.d {{ font-size:15px; font-weight:400; color:#6f6a66; margin:0 0 40px; }}
button {{ font:inherit; color:inherit; background:none; border:0; border-radius:0; padding:0; cursor:pointer; -webkit-tap-highlight-color:transparent; }}
#play {{ display:block; width:100%; height:60px; background:#3D3733; color:#fff; font-size:18px; font-weight:700; letter-spacing:-0.01em; text-align:left; padding:0 20px; }}
#play.on {{ background:#0BB4FF; }}
#bar {{ -webkit-appearance:none; appearance:none; display:block; width:100%; height:24px; margin:28px 0 0; background:transparent; cursor:pointer; }}
#bar::-webkit-slider-runnable-track {{ height:2px; background:#3D3733; }}
#bar::-moz-range-track {{ height:2px; background:#3D3733; }}
#bar::-webkit-slider-thumb {{ -webkit-appearance:none; width:16px; height:16px; margin-top:-7px; background:#0BB4FF; border:0; border-radius:50%; }}
#bar::-moz-range-thumb {{ width:16px; height:16px; background:#0BB4FF; border:0; border-radius:50%; }}
.t {{ display:flex; justify-content:space-between; font-size:14px; color:#6f6a66; font-variant-numeric:tabular-nums; margin-top:2px; }}
.row {{ display:flex; margin:34px 0 0; border-top:1px solid #dfe3e6; border-bottom:1px solid #dfe3e6; }}
.row + .row {{ margin-top:0; border-top:0; }}
.row button {{ flex:1 1 0; padding:15px 0; font-size:16px; font-weight:500; text-align:left; font-variant-numeric:tabular-nums; }}
.row button.on {{ color:#0BB4FF; font-weight:700; }}
.row .k {{ flex:0 0 96px; padding:15px 0; font-size:14px; color:#6f6a66; }}
.l {{ margin:40px 0 0; font-size:16px; }}
.l a, .u a {{ color:#3D3733; font-weight:700; text-decoration:none; border-bottom:2px solid #0BB4FF; }}
.u {{ margin:28px 0 0; padding:20px 0 0; border-top:1px solid #3D3733; font-size:16px; line-height:1.5; max-width:46ch; }}
</style></head><body><div class="w">
<div class="top">Housing at Noon</div>
<h1>{h.escape(label)}</h1><p class="d">Read by Aziz Sunderji &middot; {minutes_label(secs)}{" &middot; free edition" if upsell else ""}</p>
<button id="play">Play</button>
<input id="bar" type="range" min="0" max="1000" value="0" aria-label="Position">
<div class="t"><span id="cur">0:00</span><span id="dur">0:00</span></div>
<div class="row"><span class="k">Skip</span><button id="back">&minus;15 s</button><button id="fwd">+30 s</button><button disabled></button><button disabled></button></div>
<div class="row" id="speeds"><span class="k">Speed</span><button data-r="1" class="on">1&times;</button><button data-r="1.25">1.25&times;</button><button data-r="1.5">1.5&times;</button><button data-r="2">2&times;</button></div>
<p class="l"><a href="{read}">Read this edition</a></p>{upsell}
<audio id="a" preload="metadata" src="/audio/{date}.mp3{q}"></audio>
</div><script>
(function () {{
  var a = document.getElementById('a'), p = document.getElementById('play'), bar = document.getElementById('bar');
  var KEY = 'noon-audio-{date}', fmt = function (s) {{ s = Math.max(0, Math.floor(s || 0)); return Math.floor(s / 60) + ':' + ('0' + (s % 60)).slice(-2); }};
  function paint() {{ p.textContent = a.paused ? (a.currentTime > 1 ? 'Resume' : 'Play') : 'Pause'; p.classList.toggle('on', !a.paused); }}
  p.addEventListener('click', function () {{ if (a.paused) a.play(); else a.pause(); }});
  a.addEventListener('play', paint); a.addEventListener('pause', paint); a.addEventListener('ended', function () {{ try {{ localStorage.removeItem(KEY); }} catch (e) {{}} paint(); }});
  a.addEventListener('loadedmetadata', function () {{
    document.getElementById('dur').textContent = fmt(a.duration);
    try {{ var t = parseFloat(localStorage.getItem(KEY)); if (t > 5 && t < a.duration - 10) a.currentTime = t; }} catch (e) {{}}
    paint();
  }});
  a.addEventListener('timeupdate', function () {{
    document.getElementById('cur').textContent = fmt(a.currentTime);
    if (a.duration && !bar.matches(':active')) bar.value = Math.round(1000 * a.currentTime / a.duration);
    try {{ localStorage.setItem(KEY, String(a.currentTime)); }} catch (e) {{}}
  }});
  bar.addEventListener('input', function () {{ if (a.duration) a.currentTime = a.duration * bar.value / 1000; }});
  document.getElementById('back').addEventListener('click', function () {{ a.currentTime = Math.max(0, a.currentTime - 15); }});
  document.getElementById('fwd').addEventListener('click', function () {{ a.currentTime = Math.min(a.duration || 1e9, a.currentTime + 30); }});
  var rate = 1; try {{ rate = parseFloat(localStorage.getItem('noon-audio-rate')) || 1; }} catch (e) {{}}
  function setRate(r) {{ rate = r; a.playbackRate = r; [].forEach.call(document.querySelectorAll('#speeds button'), function (b) {{ b.classList.toggle('on', parseFloat(b.dataset.r) === r); }});
    try {{ localStorage.setItem('noon-audio-rate', String(r)); }} catch (e) {{}} }}
  document.getElementById('speeds').addEventListener('click', function (ev) {{ var r = parseFloat(ev.target.dataset && ev.target.dataset.r); if (r) setRate(r); }});
  a.addEventListener('play', function () {{ a.playbackRate = rate; }}); setRate(rate);
  // listening statistics (17 Dec 2026): play, quarter marks, end, and the position on leaving; one random id per visit
  var sid = Math.random().toString(36).slice(2) + Date.now().toString(36), sent = {{}}, maxPos = 0;
  function ev(name) {{ if (sent[name] && name !== 'leave') return; sent[name] = 1;
    var body = JSON.stringify({{ d: '{date}', v: '{version}', sid: sid, ev: name, pos: Math.round(maxPos), dur: Math.round(a.duration || 0) }});
    try {{ if (navigator.sendBeacon) navigator.sendBeacon('/api/listen-event', new Blob([body], {{ type: 'application/json' }})); else fetch('/api/listen-event', {{ method: 'POST', headers: {{ 'Content-Type': 'application/json' }}, body: body, keepalive: true }}); }} catch (e) {{}} }}
  a.addEventListener('play', function () {{ ev('play'); }});
  a.addEventListener('timeupdate', function () {{ if (a.currentTime > maxPos) maxPos = a.currentTime; if (!a.duration) return; var f = a.currentTime / a.duration;
    if (f >= 0.25) ev('q25'); if (f >= 0.5) ev('q50'); if (f >= 0.75) ev('q75'); }});
  a.addEventListener('ended', function () {{ ev('end'); }});
  addEventListener('pagehide', function () {{ if (sent.play) ev('leave'); }});
  if ('mediaSession' in navigator) {{
    navigator.mediaSession.metadata = new MediaMetadata({{ title: 'Housing at Noon, {h.escape(label)}', artist: 'Aziz Sunderji', album: 'Housing at Noon' }});
    navigator.mediaSession.setActionHandler('seekbackward', function () {{ a.currentTime = Math.max(0, a.currentTime - 15); }});
    navigator.mediaSession.setActionHandler('seekforward', function () {{ a.currentTime = Math.min(a.duration || 1e9, a.currentTime + 30); }});
  }}
}})();
</script></body></html>"""


# ── two versions (owner, 17 Dec 2026): "two versions free and paid ... each type of sub gets their respective
# feed and I can use that to upsell ... I want you to cut the 2 versions though I'll just read it all the way through" ──
# He reads the whole edition once. The full take is the premium version. The free version is the same take with the
# premium themes cut out: a word-level transcript (OpenAI whisper-1, about a cent a minute) locates where each theme
# starts, by matching the theme's title and opening words, and the cuts fall in the pause before each theme.
# Files: <date>.words.json (the transcript), <date>.free.mp3, and "free": {...} in <date>.json.
# If any theme cannot be located the free version is NOT made (state error, with the theme's name), and the free
# email simply gets no Listen link; the premium version is unaffected.

def free_path(date: str) -> Path:
    return AUDIO_DIR / f"{date}.free.mp3"


def _words_path(date: str) -> Path:
    return AUDIO_DIR / f"{date}.words.json"


def free_available(date: str) -> bool:
    return available(date) and (status(date).get("free") or {}).get("state") == "ready" and free_path(date).exists()


def _openai_key() -> str:
    k = os.environ.get("OPENAI_API_KEY", "")
    if not k:
        try:
            for line in (Path.home() / ".secrets" / "openai.env").read_text().splitlines():
                if "OPENAI_API_KEY" in line and "=" in line:
                    k = line.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            pass
    return k


def transcribe(date: str) -> list[dict]:
    """[{w, s, e}] for the cleaned take; cached per processed file."""
    mp3 = voice_path(date) if voice_path(date).exists() else mp3_path(date)
    try:
        c = json.loads(_words_path(date).read_text())
        if c.get("bytes") == mp3.stat().st_size:
            return c["words"]
    except (OSError, ValueError, KeyError):
        pass
    import httpx
    key = _openai_key()
    if not key:
        raise RuntimeError("no OpenAI key for the transcript")
    send = mp3
    if mp3.stat().st_size > 20 * 1024 * 1024:            # the endpoint's limit is 25 MB: send a smaller copy of long takes
        send = AUDIO_DIR / f"{date}.asr.tmp.mp3"
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(mp3), "-ac", "1", "-ar", "16000", "-b:a", "48k", str(send)],
                       capture_output=True, timeout=600, stdin=subprocess.DEVNULL)
    with open(send, "rb") as f:
        r = httpx.post("https://api.openai.com/v1/audio/transcriptions", headers={"Authorization": f"Bearer {key}"},
                       data={"model": "whisper-1", "response_format": "verbose_json", "timestamp_granularities[]": "word", "language": "en"},
                       files={"file": (f"{date}.mp3", f, "audio/mpeg")}, timeout=900)
    if send != mp3:
        send.unlink(missing_ok=True)
    if r.status_code != 200:
        raise RuntimeError(f"transcript request failed ({r.status_code})")
    words = [{"w": w["word"], "s": float(w["start"]), "e": float(w["end"])} for w in r.json().get("words") or []]
    if len(words) < 20:
        raise RuntimeError("the transcript came back nearly empty")
    _words_path(date).write_text(json.dumps({"bytes": mp3.stat().st_size, "words": words}))
    return words


def _tokens(text: str) -> list[str]:
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text or "")          # images
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text).replace("’", "")   # links -> their words
    return re.findall(r"[a-z]+", _fold(text))   # numbers are read out in many ways: skip them


def _fold(text: str) -> str:
    import unicodedata
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower().replace("'", "")


def _locate(anchor: list[str], spoken: list[str], lo: int) -> tuple[int, float]:
    """Index in `spoken` (>= lo) where `anchor` begins, and the share of the anchor's words found there in order."""
    import difflib
    n = len(anchor)
    best, best_i = 0.0, -1
    first = {}
    for i in range(lo, max(lo, len(spoken) - 3)):
        win = spoken[i:i + n + 6]
        sm = difflib.SequenceMatcher(None, anchor, win, autojunk=False)
        blocks = [b for b in sm.get_matching_blocks() if b.size]
        score = sum(b.size for b in blocks) / n
        if score > best + 1e-9:
            best, best_i = score, i + (blocks[0].b if blocks else 0) - (blocks[0].a if blocks and blocks[0].a <= 2 else 0)
            first[best_i] = score
    return max(lo, best_i), best


MAX_PAUSE, PAUSE_AFTER, PAUSE_BEFORE = 1.5, 0.45, 0.45   # a silence over 1.5 s keeps 0.45 s of itself at each end


def tighten_pauses(date: str) -> dict:
    """Shorten every pause over MAX_PAUSE seconds in the cleaned take to PAUSE_AFTER + PAUSE_BEFORE. Returns
    {"pauses": n, "removed": seconds}. The cached transcript is shifted to the new timing."""
    v = voice_path(date)
    words = transcribe(date)
    # measured silences, not transcript times (a word's end in the transcript can be half a second early)
    e = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-i", str(v), "-af", f"silencedetect=noise=-35dB:d={MAX_PAUSE}", "-f", "null", "-"],
                       capture_output=True, text=True, timeout=900, stdin=subprocess.DEVNULL).stderr
    st = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", e)]
    en = [float(x) for x in re.findall(r"silence_end: (-?[\d.]+)", e)]
    cuts = [(round(a0 + PAUSE_AFTER, 3), round(a1 - PAUSE_BEFORE, 3)) for a0, a1 in zip(st, en) if a0 > 0.5 and a1 - a0 > PAUSE_AFTER + PAUSE_BEFORE + 0.3]
    if not cuts:
        return {"pauses": 0, "removed": 0.0}
    keep, cur = [], 0.0
    for c0, c1 in cuts:
        keep.append((cur, c0))
        cur = c1
    keep.append((cur, None))
    g = "".join(f"[0:a]atrim=start={x}" + (f":end={y}" if y is not None else "") + ",asetpts=PTS-STARTPTS,afade=t=in:d=0.015"
                + (f",afade=t=out:st={y - x - 0.015:.3f}:d=0.015" if y is not None else "") + f"[k{i}];" for i, (x, y) in enumerate(keep))
    g += "".join(f"[k{i}]" for i in range(len(keep))) + f"concat=n={len(keep)}:v=0:a=1[o]"
    tmp = AUDIO_DIR / f"{date}.voice.tight.mp3"
    r = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", str(v), "-filter_complex", g, "-map", "[o]",
                        "-ac", "1", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "96k", str(tmp)], capture_output=True, text=True, timeout=1200, stdin=subprocess.DEVNULL)
    if r.returncode != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        raise RuntimeError((r.stderr or "could not tighten pauses").strip()[-300:])
    def shift(t: float) -> float:
        return round(t - sum(min(t, c1) - c0 for c0, c1 in cuts if t > c0), 3)
    new = [{"w": w["w"], "s": shift(w["s"]), "e": shift(w["e"])} for w in words]
    tmp.replace(v)
    _words_path(date).write_text(json.dumps({"bytes": v.stat().st_size, "words": new}))
    return {"pauses": len(cuts), "removed": round(sum(c1 - c0 for c0, c1 in cuts), 1)}


def plan_free(date: str, draft: dict, words: list[dict]) -> dict:
    """Where each theme starts in the take, and which stretches the free version keeps."""
    from delivery import email_lunch as el
    entries = [e for e in (draft.get("entries") or []) if isinstance(e, dict)]
    shown, _withheld = el._split_entries(entries, "free")
    shown_ids = {id(e) for e in shown}
    marks = [{"title": e.get("title") or "", "free": id(e) in shown_ids,
              "anchor": (_tokens(e.get("title") or "") + _tokens(e.get("summary") or "")[:14])} for e in entries]
    paper = draft.get("paper_of_the_day") or None
    if isinstance(paper, dict) and paper.get("title"):
        marks.append({"title": "Paper: " + paper["title"], "free": True, "anchor": _tokens(paper["title"]) + _tokens(paper.get("summary") or "")[:10]})
    spoken = [re.sub(r"[^a-z]", "", _fold(w["w"].replace("’", ""))) for w in words]
    idx = [i for i, t in enumerate(spoken) if t]                      # transcript words that are words
    seq = [spoken[i] for i in idx]
    lo, total = 0, words[-1]["e"]
    # his spoken signposts: "Theme number three ..." and "Paper of the day"
    ORD = {w: n + 1 for n, w in enumerate("one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty".split())}
    said, paper_said = {}, []
    for i in range(len(words) - 2):
        if spoken[i] == "theme":
            has_number = spoken[i + 1] == "number"
            raw3 = re.sub(r"[^a-z0-9]", "", _fold(words[i + (2 if has_number else 1)]["w"]))
            num = ORD.get(raw3) or (int(raw3) if raw3.isdigit() and 0 < int(raw3) <= 30 else None)
            # "Theme three ..." without "number" counts only when it opens a sentence
            opens = words[i]["w"].strip()[:1].isupper() or (i > 0 and words[i]["s"] - words[i - 1]["e"] >= 0.35)
            if num and (has_number or opens):
                said.setdefault(num, []).append(i)
        if spoken[i] == "paper" and spoken[i + 1] == "of" and i + 3 < len(words) and spoken[i + 3] == "day":
            paper_said.append(i)
    last_wi = -1
    for n_theme, m in enumerate(marks, 1):
        if len(m["anchor"]) < 3:
            raise RuntimeError(f"the theme “{m['title']}” has too little text to find in the recording")
        j, score = _locate(m["anchor"], seq, lo)
        is_paper = m["title"].startswith("Paper: ")
        cands = paper_said if is_paper else said.get(n_theme, [])
        after = [p for p in cands if p > last_wi]
        upto = [p for p in after if score >= 0.5 and p <= idx[j] and words[idx[j]]["s"] - words[p]["s"] <= 30]
        spoken_at = upto[0] if upto else (after[0] if (after and score < 0.5) else None)
        if score < 0.5 and spoken_at is None:
            raise RuntimeError(f"could not find where “{m['title']}” starts in the recording (best match {score:.0%})")
        wi = idx[j]
        if spoken_at is not None and (score < 0.5 or spoken_at <= wi):
            wi = spoken_at                                         # start where he announces it
            for _ in range(8):                                     # ... including lead-in words said in the same breath ("And finally, today's ...")
                if wi <= 0 or words[wi]["s"] - words[wi - 1]["e"] >= 0.45 or words[wi]["w"].strip()[:1].isupper():
                    break                                          # a pause, or the capital that opens his sentence
                wi -= 1
            else:
                wi = spoken_at                                     # no pause within eight words: leave it at the announcement
            j = next((q for q, v in enumerate(idx) if v >= wi), j)
            score = max(score, 0.5)
            m["start"] = round((words[wi - 1]["e"] + words[wi]["s"]) / 2, 2) if wi > 0 else 0.0
            m["score"] = round(score, 2)
            m["said"] = True
            last_wi = wi
            lo = j + 3
            continue
        near = [k for k in range(max(1, wi - 2), min(len(words), wi + 3))]
        gap = lambda k: words[k]["s"] - words[k - 1]["e"]
        if near:
            k = max(near, key=gap)
            if gap(k) >= 0.25 and gap(k) > (gap(wi) if wi > 0 else 0) + 0.1:
                wi = k
        if m["title"].startswith("Paper: "):   # he may say "Paper of the day" first: keep those words with the paper
            back = [k for k in range(max(0, wi - 6), wi) if spoken[k] == "paper"]
            if back:
                wi = back[-1]
        else:                                   # he says "Theme number one today is ..." before the title: keep it with the theme
            back = [k for k in range(max(0, wi - 8), wi) if spoken[k] == "theme"]
            if back:
                wi = back[-1]
        # cut in the middle of the pause before the theme's first word
        m["start"] = round((words[wi - 1]["e"] + words[wi]["s"]) / 2, 2) if wi > 0 else 0.0
        m["score"] = round(score, 2)
        last_wi = wi
        lo = j + 3
    keep, cur = [], 0.0                                              # the opening before the first theme is always kept
    bounds = [m["start"] for m in marks] + [total + 1.0]
    if marks and marks[0]["start"] > 0.3:
        keep.append([0.0, marks[0]["start"]])
    for k, m in enumerate(marks):
        if m["free"]:
            if keep and abs(keep[-1][1] - bounds[k]) < 0.01:
                keep[-1][1] = bounds[k + 1]
            else:
                keep.append([bounds[k], bounds[k + 1]])
    return {"marks": [{k: m[k] for k in ("title", "free", "start", "score")} for m in marks], "keep": keep}


# ── production (owner, 17 Dec 2026): "music in the background as I'm reading the standfirst ... from our audio system,
# that sort of BBC jingle", and a sound "to separate themes" (he chose Pixabay 338894, "soft transition", by
# Aviana_Phoenix). Both live in AUDIO_DIR/assets: jingle.mp3 (copied from ~/listenqueue) and separator.mp3. Missing
# files simply mean no music / no separator. The opening follows listenqueue/tts.py: music alone, ducked to 15% under
# the voice, a short swell, then a fade before theme 1.
ASSETS = AUDIO_DIR / "assets"
MUSIC_LEAD = 6.5        # seconds of music before the voice
MUSIC_FADE = 7.0        # the music is gone this many seconds after he starts speaking
OPEN_UNDER = 9.0        # seconds of the jingle's end under the last words of the standfirst
OPEN_AFTER = 9.0        # seconds it plays on before theme 1 (no separator sound after it)
OUTRO_UNDER = 8.0       # seconds of the jingle (from its beginning) under his last words
OUTRO_AFTER = 15.0      # seconds it runs on after he stops; it ends on the jingle's own last note, no fade (owner, 17 Dec)
MUSIC_GAIN = 0.5
SEP_GAIN = 0.6          # the separator sits about 10 dB under the voice


def _music_end(path: Path, length: float) -> float:
    """Where the jingle's last note ends (the file has silence after it), plus a short ring-out."""
    try:
        e = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-i", str(path), "-af", "silencedetect=noise=-45dB:d=0.5", "-f", "null", "-"],
                           capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL).stderr
        st = [float(x) for x in re.findall(r"silence_start: (-?[\d.]+)", e)]
        en = [float(x) for x in re.findall(r"silence_end: (-?[\d.]+)", e)]
        if st and (len(st) > len(en) or en[-1] >= length - 0.1):      # silence runs to the end of the file
            return min(length, st[-1] + 0.45)
    except Exception:  # noqa: BLE001
        pass
    return length


def _render(date: str, opening: tuple[float, float] | None, themes: list[tuple[float, float]], out: Path, upsell: bool = False) -> None:
    """One mp3 from the cleaned take. Owner's layout (17 Dec 2026): the jingle alone, fading out over his first seconds
    (never under the whole standfirst); the separator sound between the standfirst and theme 1 and before
    every later theme; the end of the jingle fading in under his last seconds and playing out. Missing asset files
    simply drop that element."""
    jingle, sep = ASSETS / "jingle.mp3", ASSETS / "separator.mp3"
    mono = "aresample=44100,aformat=channel_layouts=mono"
    inputs, n_in = ["-i", str(voice_path(date))], 1
    chains, labels = [], []
    has_open = bool(opening and opening[1] - opening[0] >= 1.0)
    music_back = False
    if jingle.exists():
        j_idx, n_in = n_in, n_in + 1
        inputs += ["-i", str(jingle)]
        jd = _duration(jingle) or 60.0
        jend = _music_end(jingle, jd)
    if has_open and jingle.exists():
        L = opening[1] - opening[0]
        vs = MUSIC_LEAD
        f0, f1 = vs - 1.0, vs + MUSIC_FADE                         # music starts to drop a second before he speaks, gone MUSIC_FADE s in
        vol = f"if(lt(t,{f0}),1,if(lt(t,{f1}),pow(1-(t-{f0})/{f1 - f0:.2f},2),0))"
        back = L > MUSIC_FADE + OPEN_UNDER + 3                  # room for the music to leave and come back
        total = vs + L + (OPEN_AFTER if back else 0)
        chains.append(f"[{j_idx}:a]{mono},atrim=0:{f1:.2f},asetpts=PTS-STARTPTS,volume='{vol}':eval=frame,volume={MUSIC_GAIN},apad=whole_dur={total:.2f}[mus]")
        chains.append(f"[0:a]atrim=start={opening[0]}:end={opening[1]},asetpts=PTS-STARTPTS,adelay={int(vs * 1000)},apad=whole_dur={total:.2f}[ov]")
        mix = "[mus][ov]"
        if back:
            music_back = True
            # the end of the jingle returns: quiet under his last OPEN_UNDER seconds, up when he stops, plays to its close
            rl = OPEN_UNDER + OPEN_AFTER
            rvol = f"if(lt(t,{OPEN_UNDER}),0.22*min(1,t/4),0.22+0.78*min(1,(t-{OPEN_UNDER})/1.2))"
            chains.append(f"[{j_idx}:a]{mono},atrim=start={max(0.0, jend - rl):.2f}:end={jend:.2f},asetpts=PTS-STARTPTS,volume='{rvol}':eval=frame,volume={MUSIC_GAIN},"
                          f"adelay={int((vs + L - OPEN_UNDER) * 1000)},apad=whole_dur={total:.2f}[ret]")
            mix += "[ret]"
        chains.append(f"{mix}amix=inputs={3 if back else 2}:duration=longest:dropout_transition=0:normalize=0,atrim=0:{total:.2f}[open]")
        labels.append("[open]")
    elif has_open:
        chains.append(f"[0:a]atrim=start={opening[0]}:end={opening[1]},asetpts=PTS-STARTPTS[open]")
        labels.append("[open]")
    elif jingle.exists():                                          # no spoken opening: a short burst of the music
        chains.append(f"[{j_idx}:a]{mono},atrim=0:5,afade=t=out:st=3:d=2,volume={MUSIC_GAIN}[open]")
        labels.append("[open]")
    first_sep = 1 if (has_open and not music_back) else 0          # the returning jingle does this job when it plays
    n_sep = max(0, len(themes) - 1 + first_sep) if sep.exists() else 0
    if n_sep:
        inputs += ["-i", str(sep)]
        chains.append(f"[{n_in}:a]{mono},volume={SEP_GAIN},adelay=450,apad=pad_dur=0.35,asplit={n_sep}" + "".join(f"[p{k}]" for k in range(n_sep)))
        n_in += 1
    end = _duration(voice_path(date)) or 0.0
    for k, (a, b) in enumerate(themes):
        if n_sep and (k or first_sep):
            labels.append(f"[p{k - 1 + first_sep}]")
        last = k == len(themes) - 1
        b_eff = min(b, end) if end else b
        if last and jingle.exists() and b_eff - a > OUTRO_UNDER + 2:
            # the end of the jingle: fades in quietly under his last OUTRO_UNDER seconds, rises when he stops, ends on its own last note
            cut = b_eff - OUTRO_UNDER
            chains.append(f"[0:a]atrim=start={a}:end={cut:.2f},asetpts=PTS-STARTPTS,afade=t=in:d=0.04[t{k}]")
            labels.append(f"[t{k}]")
            ol = min(OUTRO_UNDER + OUTRO_AFTER, jend)
            ovol = f"if(lt(t,{OUTRO_UNDER}),0.22*min(1,t/4),0.22+0.78*min(1,(t-{OUTRO_UNDER})/1.5))"
            inputs += ["-i", str(jingle)]                              # its own read of the file (sharing the first one left this part silent)
            o_idx, n_in = n_in, n_in + 1
            chains.append(f"[{o_idx}:a]{mono},atrim=start={jend - ol:.2f}:end={jend:.2f},asetpts=PTS-STARTPTS,volume='{ovol}':eval=frame,volume={MUSIC_GAIN}[om]")
            chains.append(f"[0:a]atrim=start={cut:.2f}:end={b_eff:.2f},asetpts=PTS-STARTPTS,apad=whole_dur={ol:.2f}[tail]")
            chains.append(f"[om][tail]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0,atrim=0:{ol:.2f}[outro]")
            labels.append("[outro]")
        else:
            chains.append(f"[0:a]atrim=start={a}:end={b},asetpts=PTS-STARTPTS,afade=t=in:d=0.04[t{k}]")
            labels.append(f"[t{k}]")
    up = AUDIO_DIR / "upsell.mp3"                                  # optional: one line the owner records once, played at the end
    if upsell and up.exists():
        inputs += ["-i", str(up)]
        chains.append(f"[{n_in}:a]{mono}[u]")
        labels.append("[u]")
    tmp = out.with_suffix(".tmp.mp3")
    r = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *inputs, "-filter_complex",
                        ";".join(chains) + ";" + "".join(labels) + f"concat=n={len(labels)}:v=0:a=1[o]", "-map", "[o]",
                        "-ac", "1", "-ar", "44100", "-c:a", "libmp3lame", "-b:a", "96k", str(tmp)],
                       capture_output=True, text=True, timeout=1200, stdin=subprocess.DEVNULL)
    if r.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 2000:
        tmp.unlink(missing_ok=True)
        raise RuntimeError((r.stderr or "ffmpeg produced no audio").strip()[-300:])
    tmp.replace(out)


def build_free(date: str, draft: dict) -> dict:
    """Render BOTH versions from the cleaned take and the CURRENT draft: premium (every theme) and free (free themes
    only), each with the opening music and the separators. Call again if tiers change. Blocking.
    If the themes cannot be located, premium stays the plain take and no free version is made."""
    if status(date).get("state") != "ready" or not voice_path(date).exists():
        raise ValueError("there is no finished recording for that date")
    produced = {"music": False, "separators": 0}
    try:
        entries = [e for e in (draft.get("entries") or []) if isinstance(e, dict)]
        n_prem = sum(1 for e in entries if e.get("tier") == "premium")
        plan = plan_free(date, draft, transcribe(date))
        marks = plan["marks"]
        end = (_duration(voice_path(date)) or 1e6) + 1.0
        bounds = [m["start"] for m in marks] + [end]
        opening = (0.0, marks[0]["start"]) if marks and marks[0]["start"] > 0.3 else None
        every = [(bounds[k], bounds[k + 1]) for k in range(len(marks))]
        kept = [(bounds[k], bounds[k + 1]) for k, m in enumerate(marks) if m["free"]]
        _render(date, opening, every, mp3_path(date))
        produced = {"music": (ASSETS / "jingle.mp3").exists(), "separators": (len(every) - 1) if (ASSETS / "separator.mp3").exists() else 0}
        _write_meta(date, duration=_duration(mp3_path(date)), bytes=mp3_path(date).stat().st_size, produced=produced)
        if not kept:
            raise RuntimeError("no free themes in this edition")
        _render(date, opening, kept, free_path(date), upsell=True)
        free = {"state": "ready", "duration": _duration(free_path(date)), "bytes": free_path(date).stat().st_size, "error": None,
                "kept": [m["title"] for m in marks if m["free"]], "cut": [m["title"] for m in marks if not m["free"]],
                "marks": marks, "premium_themes": n_prem, "upsell": (AUDIO_DIR / "upsell.mp3").exists()}
    except Exception as e:  # noqa: BLE001
        free_path(date).unlink(missing_ok=True)
        logger.warning(f"free audio not made for {date}: {e}")
        free = {"state": "error", "error": str(e)[:300]}
    return _write_meta(date, free=free, produced=produced)


# ── saving while recording (owner, 17 Dec 2026): a reading takes 20-30 minutes; "I'd want to be able to pause and continue,
# and also to be sure that any work that I've done is saved ... like how my Zoom recordings are recorded in the cloud ...
# even if I lose my connection or my computer blows up" ──
# The editor sends the recording to the server every few seconds while he reads. Each run of the recorder is a
# "segment" file in raw/: <date>.seg-<id>.<ext> plus <date>.seg-<id>.json ({secs}). If the browser dies, the segment is
# already here; he can continue (a new segment) or finish with what was saved. Finishing joins the segments in order
# into one raw file and processes it as usual.
SEG_RE = re.compile(r"^\d{10,16}$")
PART_MAX = 16 * 1024 * 1024


def _seg_files(date: str) -> list[Path]:
    return sorted(p for p in RAW_DIR.glob(f"{date}.seg-*") if p.suffix != ".json")


def seg_append(date: str, seg: str, ext: str, offset: int, data: bytes, secs: float) -> dict:
    """Append one piece. `offset` must equal the bytes already stored for this segment (so a repeat or a gap is caught)."""
    if not DATE_RE.match(date) or not SEG_RE.match(seg):
        raise ValueError("bad segment")
    ext = ext.lower().lstrip(".")
    ext = ext if ext in EXTS else "webm"
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    path = RAW_DIR / f"{date}.seg-{seg}.{ext}"
    with _LOCK:
        size = path.stat().st_size if path.exists() else 0
        if offset != size:
            return {"ok": False, "size": size}
        if not data or len(data) > PART_MAX:
            raise ValueError("bad piece size")
        if size + len(data) > MAX_BYTES or not free_space_ok():
            raise ValueError("the server cannot store more of this recording (size limit or disk nearly full)")
        with open(path, "ab") as f:
            f.write(data)
        path.with_suffix(".json").write_text(json.dumps({"secs": round(float(secs or 0), 1), "updated": datetime.now(timezone.utc).isoformat(timespec="seconds")}))
        return {"ok": True, "size": size + len(data)}


def segments(date: str) -> dict:
    """Unfinished recording saved on the server for this date: segments in order, total seconds and bytes."""
    out = []
    for p in _seg_files(date) if DATE_RE.match(date) else []:
        try:
            meta = json.loads(p.with_suffix(".json").read_text())
        except (OSError, ValueError):
            meta = {}
        out.append({"seg": p.stem.split(".seg-")[-1], "ext": p.suffix.lstrip("."), "bytes": p.stat().st_size, "secs": meta.get("secs") or 0, "updated": meta.get("updated")})
    return {"segments": out, "secs": round(sum(s["secs"] for s in out), 1), "bytes": sum(s["bytes"] for s in out)}


def seg_discard(date: str, seg: str | None = None) -> dict:
    for p in _seg_files(date) if DATE_RE.match(date) else []:
        if seg is None or p.stem.endswith(f".seg-{seg}"):
            p.unlink(missing_ok=True)
            p.with_suffix(".json").unlink(missing_ok=True)
    return segments(date)


def seg_finish(date: str) -> Path:
    """Join the saved segments into one raw file (a single segment is just renamed). Raises ValueError if there are none."""
    files = [p for p in _seg_files(date) if p.stat().st_size > 2000]
    if not files:
        raise ValueError("nothing has been saved for that date")
    stamp = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}"
    if len(files) == 1:
        dest = RAW_DIR / f"{date}-{stamp}{files[0].suffix}"
        files[0].replace(dest)
    else:
        dest = RAW_DIR / f"{date}-{stamp}.flac"
        ins = [x for p in files for x in ("-i", str(p))]
        graph = "".join(f"[{i}:a]aresample=48000,aformat=channel_layouts=mono[a{i}];" for i in range(len(files))) + \
            "".join(f"[a{i}]" for i in range(len(files))) + f"concat=n={len(files)}:v=0:a=1[o]"
        r = subprocess.run(["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", *ins, "-filter_complex", graph, "-map", "[o]", str(dest)],
                           capture_output=True, text=True, timeout=900, stdin=subprocess.DEVNULL)
        if r.returncode != 0 or not dest.exists():
            dest.unlink(missing_ok=True)
            raise ValueError("the saved parts could not be joined: " + (r.stderr or "").strip()[-200:])
    seg_discard(date)
    cutoff = datetime.now(timezone.utc).timestamp() - 14 * 86400       # raw takes are kept two weeks (the disk is small)
    for p in RAW_DIR.glob("*"):
        try:
            if p.is_file() and p != dest and p.stat().st_mtime < cutoff:
                p.unlink()
        except OSError:
            pass
    return dest
