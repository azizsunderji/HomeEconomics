"""Scannable layout (owner, 18 Dec 2026, locked after ten prototype rounds; spec in the OVH memory
noon-scannable-design-locked and OVH/2026_12_18_NoonScannable): per-theme summary fields drafted by Claude from the
theme's own text, stored on the entry as entry["scan"]:
  short_title     one line (four to six words, 28 characters at most)
  what_happened   one or two sentences
  why_it_matters  one or two sentences
  my_take         the owner's view as stated in the theme (first person); if none is stated, what to watch
  highlights      {} (the soft-yellow highlight is marked inside each line as ==words==)
The owner edits them before the send. draft_theme() drafts one theme; draft_all() drafts every theme in parallel."""
from __future__ import annotations

import json
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

logger = logging.getLogger("noon.scan")
MODEL = os.environ.get("NOON_SCAN_MODEL", "claude-opus-5-5")
FIELDS = ("what_happened", "why_it_matters", "my_take")

SYSTEM = """You write the scannable summary for one theme of Housing at Noon, a daily US housing-market brief by Aziz
Sunderji. Use ONLY facts stated in the theme text; never add numbers, names or claims that are not in it.
Voice: plain English, complete sentences, no metaphors, no flourish, no hype words, never "isn't just X, it's Y", never
"we" and never "Sunderji". The author's own views are in first person ("I think", "I disagree"). Closed em dashes.
Return JSON only, with keys:
 short_title: the theme's headline in four to six words and at most 28 characters (count them), sentence case, no
   colon, no full stop, keeping the main fact or claim and not overstating it; drop articles and filler words before
   resorting to an abbreviation; if the given title already fits, return it unchanged
 what_happened: at most 30 words: the news
 why_it_matters: at most 30 words: why a housing reader should care, from the text
 my_take: at most 40 words, first person: the author's own view as written in the text (paragraphs in first person,
   often starting "I", "My take", "I disagree", "I'm skeptical"); keep his wording where possible. The FIRST SENTENCE
   must say where he comes down in at most 12 words, without the reasons (free readers see only that sentence on
   premium themes); the reasons follow in one or two more sentences. If the text holds no view of his, say what to
   watch next, still first person ("I'll be watching whether ...")
 highlights: an object with the same three keys (what_happened, why_it_matters, my_take); each value is the
   single most important phrase of that line, 3 to 9 words, copied EXACTLY character for character from that line,
   never the whole line, not starting or ending with punctuation"""


def _plain(md: str) -> str:
    t = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", md or "")
    t = re.sub(r"^\s*:::.*$", "", t, flags=re.M)
    t = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", t)
    return re.sub(r"\s+", " ", re.sub(r"[*_`]+", "", t)).strip()


def _client():
    import anthropic
    return anthropic.Anthropic()


def draft_theme(title: str, summary: str, client=None) -> dict:
    """Draft the scan fields for one theme. Raises on an unusable reply."""
    client = client or _client()
    msg = f"Theme title: {title}\n\nTheme text:\n{_plain(summary)}"
    last = None
    for _ in range(3):
        r = client.messages.create(model=MODEL, max_tokens=6000, system=SYSTEM,
                                   messages=[{"role": "user", "content": msg}])
        raw = "".join(b.text for b in r.content if getattr(b, "type", "") == "text")
        if "{" not in raw:
            last = f"no JSON ({r.stop_reason})"
            continue
        try:
            j = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
        except ValueError as e:
            last = str(e)
            continue
        if all(isinstance(j.get(k), str) and j[k].strip() for k in ("short_title",) + FIELDS):
            hl = j.get("highlights") or {}
            j["highlights"] = {k: hl[k] for k in FIELDS
                               if isinstance(hl.get(k), str) and hl[k] and hl[k] in j[k] and hl[k] != j[k]}
            for k, p in j["highlights"].items():      # owner, 18 Dec 2026: the highlight lives in the text as ==words==
                j[k] = j[k].replace(p, f"=={p}==", 1)
            j["highlights"] = {}
            j["generated_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            j["edited"] = False
            return {k: j[k] for k in ("short_title",) + FIELDS + ("highlights", "generated_at", "edited")}
        last = "missing fields"
    raise RuntimeError(f"scan draft failed for {title!r}: {last}")


def draft_all(obj: dict, only_missing: bool = True) -> list[str]:
    """Draft entry["scan"] for every theme (in place); returns the titles that failed."""
    client = _client()
    todo = [e for e in obj.get("entries", []) if not (only_missing and e.get("scan"))]
    failed = []

    def one(e):
        try:
            e["scan"] = draft_theme(e.get("title") or "", e.get("summary") or "", client)
        except Exception as ex:  # noqa: BLE001
            logger.warning(f"scan: {ex}")
            failed.append(e.get("title") or "")
    with ThreadPoolExecutor(max_workers=6) as ex:
        list(ex.map(one, todo))
    return failed
