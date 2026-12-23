#!/usr/bin/env python3
"""Kindle Annotator: menu-bar app that reads Kindle for Mac pages with Claude
and saves annotations to a Markdown file.

Loop: screenshot Kindle window -> (every N pages) ask Claude -> append notes -> turn page.
Needs Screen Recording + Accessibility permission for the app you launch it from.
"""
import sys

sys.dont_write_bytecode = True  # never write .pyc into the signed app bundle

import base64
import difflib
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from datetime import datetime

import logging

import certifi

os.environ["SSL_CERT_FILE"] = certifi.where()
os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()

import rumps
import anthropic

LOG_PATH = os.path.expanduser("~/Library/Logs/KindleAnnotator.log")
logging.basicConfig(filename=LOG_PATH, level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("kindle")

CONFIG_PATH = os.path.expanduser("~/.kindle_annotator.json")
DEFAULTS = {
    "every_n_pages": 3,          # annotate every Nth page
    "focus": "key arguments, definitions of important terms, and memorable quotes",
    "style": "short note (1-2 sentences) per highlight",
    "max_pages": 50,             # safety cap per run
    "page_delay": 1.5,           # (old setting, no longer used: page turns now wait for the page to actually change)
    "page_settle": 0.4,          # seconds the page must sit still before it's read
    "turn_timeout": 20.0,        # how long to wait (without pressing anything again) for a page turn to show up
    "max_per_page": 5,           # most annotations Claude may make on one page
    "model": "claude-sonnet-5-5",
    "output_file": os.path.expanduser("~/Documents/kindle-annotations.md"),
    "highlight_color": "yellow",
    "highlight_in_kindle": False,  # experimental: drag-select quotes and click Highlight
}


def load_config():
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg.update(json.load(f))
        except Exception:
            pass
    return cfg


def save_config(cfg):
    """Write atomically so a crash can never leave a half-written settings file."""
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CONFIG_PATH)


STOP = threading.Event()
_expected = {"pos": None}   # where our own synthetic mouse events last left the pointer


class Stopped(Exception):
    pass


class FocusLost(RuntimeError):
    """Kindle stopped being the front app mid-run (treated as a normal stop condition)."""


class FatalRun(Exception):
    """Something that makes continuing pointless (bad API key, Claude unreachable)."""


def nap(seconds):
    """Sleep that wakes immediately when the user stops the run."""
    if STOP.wait(seconds):
        raise Stopped()


def _now():
    return time.time()


def check_stop():
    if STOP.is_set():
        raise Stopped()


def mouse_pos():
    import Quartz
    p = Quartz.CGEventGetLocation(Quartz.CGEventCreate(None))
    return p.x, p.y


def mouse_watch():
    """Stop the run if the user moves the mouse away from where we left it."""
    strikes = 0
    while not STOP.is_set():
        time.sleep(0.15)
        exp = _expected["pos"]
        if exp is None:
            continue
        x, y = mouse_pos()
        if abs(x - exp[0]) + abs(y - exp[1]) > 25:
            strikes += 1
            if strikes >= 2:
                log.info("mouse moved by user, stopping")
                STOP.set()
                return
        else:
            strikes = 0


KEYCHAIN_SERVICE = "KindleAnnotator-AnthropicKey"


_KEY = {"loaded": False, "value": None}


def get_api_key(refresh=False):
    """Read the key from the Keychain (cached, so the UI never shells out repeatedly)."""
    if _KEY["loaded"] and not refresh:
        return _KEY["value"]
    value = None
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-w"],
                           capture_output=True, text=True, timeout=15)
        if r.returncode == 0 and r.stdout.strip():
            value = r.stdout.strip()
    except Exception:
        log.exception("keychain read failed")
    value = value or os.environ.get("ANTHROPIC_API_KEY")
    _KEY.update(loaded=True, value=value)
    return value


def set_api_key(key):
    subprocess.run(["security", "add-generic-password", "-U", "-a", "kindle-annotator",
                    "-s", KEYCHAIN_SERVICE, "-w", key], check=True, timeout=15)
    _KEY.update(loaded=True, value=key)


def osa(script):
    return subprocess.run(["osascript", "-e", script], capture_output=True, text=True).stdout.strip()


def _kindle_app():
    from AppKit import NSWorkspace
    for a in NSWorkspace.sharedWorkspace().runningApplications():
        if a.localizedName() == "Kindle":
            return a
    return None


def activate_kindle():
    """Bring Kindle to the front. macOS 14+ often ignores the old activate call, so fall back to `open -a`."""
    a = _kindle_app()
    if a is None:
        raise RuntimeError("Kindle isn't running. Open it and a book first.")
    for attempt in range(2):
        if attempt == 0:
            try:
                a.activateWithOptions_(2)  # NSApplicationActivateIgnoringOtherApps
            except Exception:
                pass
        else:
            try:
                subprocess.run(["open", "-a", "Kindle"], timeout=10)
            except Exception:
                log.exception("open -a Kindle failed")
        for _ in range(10):
            if kindle_frontmost():
                return
            time.sleep(0.25)
    raise RuntimeError("Couldn't bring Kindle to the front. Click on the Kindle window, then try again.")


def kindle_frontmost():
    from AppKit import NSWorkspace
    f = NSWorkspace.sharedWorkspace().frontmostApplication()
    return f is not None and f.localizedName() == "Kindle"


def accessibility_ok():
    try:
        from ApplicationServices import AXIsProcessTrusted
        return bool(AXIsProcessTrusted())
    except Exception:
        return True


def screen_recording_ok():
    """True if Screen Recording looks granted. Never prompts; unknown counts as OK."""
    try:
        import Quartz
        return bool(Quartz.CGPreflightScreenCaptureAccess())
    except Exception:
        return True


def kindle_running():
    return _kindle_app() is not None


SETTINGS_URLS = {
    "accessibility": "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    "screen": "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
}


def open_settings(which):
    subprocess.run(["open", SETTINGS_URLS[which]])


def resource_path(name):
    base = os.environ.get("RESOURCEPATH") or os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base, name)


def kindle_window_rect():
    import Quartz
    wins = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements, 0)
    best = None
    for w in wins:
        if w.get("kCGWindowOwnerName") == "Kindle" and w.get("kCGWindowLayer") == 0:
            b = w["kCGWindowBounds"]
            area = b["Width"] * b["Height"]
            if area > 200 * 200 and (best is None or area > best[0]):
                best = (area, b)
    if best is None:
        raise RuntimeError("Can't see a Kindle window on screen. Open a book (not minimized, same desktop).")
    b = best[1]
    return int(b["X"]), int(b["Y"]), int(b["Width"]), int(b["Height"])


def kindle_book_title():
    """The title in Kindle's window title bar (needs Screen Recording). Empty if unknown."""
    try:
        import Quartz
        wins = Quartz.CGWindowListCopyWindowInfo(
            Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements, 0)
        for w in wins:
            if w.get("kCGWindowOwnerName") == "Kindle" and w.get("kCGWindowLayer") == 0:
                name = str(w.get("kCGWindowName") or "").strip()
                if name and name.lower() != "kindle":
                    return name[:120]
    except Exception:
        log.exception("could not read book title")
    return ""


def _cgimage(png):
    import Quartz
    from Foundation import NSData
    src = Quartz.CGImageSourceCreateWithData(NSData.dataWithBytes_length_(png, len(png)), None)
    return Quartz.CGImageSourceCreateImageAtIndex(src, 0, None), src


SIG_W, SIG_H = 128, 96


def page_signature(png):
    """Tiny grayscale fingerprint of a screenshot, for noticing when the page changed."""
    try:
        import Quartz
        img, _ = _cgimage(png)
        buf = bytearray(SIG_W * SIG_H)
        ctx = Quartz.CGBitmapContextCreate(buf, SIG_W, SIG_H, 8, SIG_W,
                                           Quartz.CGColorSpaceCreateDeviceGray(), Quartz.kCGImageAlphaNone)
        Quartz.CGContextSetInterpolationQuality(ctx, Quartz.kCGInterpolationMedium)
        Quartz.CGContextDrawImage(ctx, ((0, 0), (SIG_W, SIG_H)), img)
        return bytes(buf)
    except Exception:
        log.exception("page_signature fell back to a hash")
        return hashlib.md5(png).hexdigest()


def same_page(a, b):
    """True if two fingerprints are the same page (tolerates tiny rendering noise, notices real changes)."""
    if a is None or b is None:
        return False
    if isinstance(a, str) or isinstance(b, str) or len(a) != len(b):
        return a == b
    return sum(1 for x, y in zip(a, b) if abs(x - y) > 6) == 0


def prepare_for_claude(png, max_px=1568):
    """Shrink + JPEG a retina screenshot (Claude downsizes beyond ~1568px anyway). Returns (bytes, media_type)."""
    try:
        import Quartz
        from Foundation import NSData, NSMutableData
        src = Quartz.CGImageSourceCreateWithData(NSData.dataWithBytes_length_(png, len(png)), None)
        opts = {Quartz.kCGImageSourceCreateThumbnailFromImageAlways: True,
                Quartz.kCGImageSourceThumbnailMaxPixelSize: max_px,
                Quartz.kCGImageSourceCreateThumbnailWithTransform: True}
        img = Quartz.CGImageSourceCreateThumbnailAtIndex(src, 0, opts)
        out = NSMutableData.data()
        dest = Quartz.CGImageDestinationCreateWithData(out, "public.jpeg", 1, None)
        Quartz.CGImageDestinationAddImage(dest, img, {Quartz.kCGImageDestinationLossyCompressionQuality: 0.85})
        if not Quartz.CGImageDestinationFinalize(dest):
            raise RuntimeError("jpeg encode failed")
        data = bytes(out)
        if 0 < len(data) < len(png):
            return data, "image/jpeg"
    except Exception:
        log.exception("prepare_for_claude fell back to the raw PNG")
    return png, "image/png"


def press_key(code):
    import Quartz
    for down in (True, False):
        ev = Quartz.CGEventCreateKeyboardEvent(None, code, down)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(0.03)


def capture_page():
    x, y, w, h = kindle_window_rect()
    return capture_rect(x, y, w, h)


def turn_page():
    press_key(124)  # right arrow


def crop_png(png, fx0, fy0, fx1, fy1):
    """A PNG of part of a screenshot (fractions of width/height, top-left origin)."""
    import Quartz
    from Foundation import NSMutableData
    img, _ = _cgimage(png)
    W, H = Quartz.CGImageGetWidth(img), Quartz.CGImageGetHeight(img)
    sub = Quartz.CGImageCreateWithImageInRect(img, ((fx0 * W, fy0 * H), ((fx1 - fx0) * W, (fy1 - fy0) * H)))
    out = NSMutableData.data()
    dest = Quartz.CGImageDestinationCreateWithData(out, "public.png", 1, None)
    Quartz.CGImageDestinationAddImage(dest, sub, None)
    if not Quartz.CGImageDestinationFinalize(dest):
        raise RuntimeError("png encode failed")
    return bytes(out)


def parse_position(text):
    """Kindle's footer ("Page 163 of 440", "Location 1234", "37%") -> {page, total, loc, pct, text}."""
    m = re.search(r"Page\s+(\d+)\s+of\s+(\d+)", text, re.I)
    loc = re.search(r"Location\s+(\d+)", text, re.I)
    pct = re.search(r"(\d{1,3})\s*%", text)
    return {"page": int(m.group(1)) if m else None, "total": int(m.group(2)) if m else None,
            "loc": int(loc.group(1)) if loc else None, "pct": int(pct.group(1)) if pct else None,
            "text": text.strip()[:60]}


def reading_position(png):
    """Where Kindle says we are, read from the footer strip (best effort; {} if it can't be read)."""
    try:
        strip = crop_png(png, 0.0, 0.9, 1.0, 1.0)
        return parse_position(" | ".join(s for s, _ in ocr_lines(strip)))
    except Exception:
        log.exception("could not read the page footer")
        return {}


def pos_str(p):
    return (p or {}).get("text") or "(footer not readable)"


def sig_id(sig):
    return hashlib.md5(sig if isinstance(sig, (bytes, bytearray)) else str(sig).encode()).hexdigest()[:6]


def other_page(a, b):
    """True if two page fingerprints look like different pages (tolerates a toolbar fading in or a cursor)."""
    if a is None or b is None:
        return True
    if isinstance(a, str) or isinstance(b, str) or len(a) != len(b):
        return a != b
    return sum(1 for x, y in zip(a, b) if abs(x - y) > 40) > 0.08 * len(a)


def reply_json(msg, default):
    """Pull the JSON object out of a Claude reply, tolerating non-text blocks / empty replies."""
    text = "".join(getattr(b, "text", "") or "" for b in (msg.content or []))
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        log.warning("no JSON in reply (stop_reason=%s): %r", getattr(msg, "stop_reason", None), text[:200])
        return default
    try:
        return json.loads(m.group(0))
    except Exception:
        log.warning("bad JSON in reply: %r", text[:200])
        return default


SYSTEM_PROMPT = (
    "You are an attentive, thoughtful reader annotating a book while someone reads it in the Kindle app. "
    "You are shown a screenshot of one page. Choose the few passages a good reader would really highlight, "
    "and write a note only when it adds something. Be accurate: never invent text that is not on the page."
)


def build_prompt(cfg, page_no, title="", recent=None):
    n = int(cfg.get("max_per_page", 5))
    lines = []
    if title:
        lines.append(f"Book: {title}")
    lines.append(f"This is page {page_no} of the current reading session.")
    lines.append("")
    lines.append(f"What the reader wants highlighted: {cfg['focus']}")
    lines.append(f"How the reader wants notes written: {cfg['style']}")
    lines.append("")
    lines += [
        "How to choose:",
        f"- Pick at most {n} passages, and fewer is better. Return an empty list for blank, image-only, "
        "contents, copyright, index, or filler pages.",
        "- Prefer text that carries the argument or the story: key claims, definitions, turning points, vivid or "
        "memorable lines. Skip headings, page numbers, headers/footers, captions, and anything cut off at the edge.",
        "- Each quote must be ONE continuous passage copied exactly from this page (same words, spelling and "
        "punctuation; no ellipses, no paraphrasing), normally 6 to 30 words, starting and ending cleanly at a "
        "sentence or clause boundary. Quotes must not run across a page break or an image.",
        "- The note is optional. Write one only when it adds something (why it matters, a link to another idea, a "
        "plain-words definition) and follow the reader's note style above, including how often to write one. "
        "A note is plain text, one or two short sentences, under 200 characters, about its own quote. Use an "
        'empty string "" when the highlight speaks for itself.',
        '- Set "already_highlighted" to true if that text already has a colored highlight background on the page.',
    ]
    if recent:
        lines.append("")
        lines.append("Already annotated on earlier pages (do not repeat these ideas):")
        lines += [f"- {r}" for r in recent[-8:]]
    lines.append("")
    lines.append('Reply with ONLY JSON: {"chapter": "<chapter title if visible, else empty>", '
                 '"annotations": [{"quote": "...", "note": "...", "already_highlighted": false}]}')
    return "\n".join(lines)


def ask_claude(client, cfg, img, page_no, title="", recent=None):
    """img is (bytes, media_type) from prepare_for_claude."""
    data, media = img
    msg = client.messages.create(
        model=cfg["model"],
        max_tokens=1500,
        system=SYSTEM_PROMPT,
        messages=[{
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": media,
                                              "data": base64.b64encode(data).decode()}},
                {"type": "text", "text": build_prompt(cfg, page_no, title, recent)},
            ],
        }],
    )
    return reply_json(msg, {"chapter": "", "annotations": []})


def _norm(s):
    return "".join(ch.lower() for ch in str(s or "") if ch.isalnum())


def normalize_result(result, seen, cfg):
    """Clean Claude's answer: drop junk and repeats, cap the count, tidy the text. Updates `seen`."""
    out = []
    anns = result.get("annotations") if isinstance(result, dict) else None
    for a in anns if isinstance(anns, list) else []:
        if not isinstance(a, dict):
            continue
        quote = " ".join(str(a.get("quote") or "").split())
        key = _norm(quote)[:70]
        if len(_norm(quote)) < 8 or key in seen:
            continue
        seen.add(key)
        out.append({"quote": quote, "note": clean_note(a.get("note")),
                    "already_highlighted": bool(a.get("already_highlighted"))})
        if len(out) >= max(1, int(cfg.get("max_per_page", 5))):
            break
    chapter = str(result.get("chapter") or "").strip() if isinstance(result, dict) else ""
    return {"chapter": chapter, "annotations": out}


def ocr_lines(png):
    """Apple Vision OCR. Returns [(text, candidate)] per recognized line, in reading order.
    In a two-page spread the left page is read top to bottom, then the right page, so a quote that runs over
    several lines stays in one piece (sorting by height alone would weave the two pages together)."""
    import Vision
    from Foundation import NSData
    data = NSData.dataWithBytes_length_(png, len(png))
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data, None)
    req = Vision.VNRecognizeTextRequest.alloc().init()
    req.setRecognitionLevel_(Vision.VNRequestTextRecognitionLevelAccurate)
    req.setUsesLanguageCorrection_(True)
    handler.performRequests_error_([req], None)
    obs = list(req.results() or [])
    boxes = [o.boundingBox() for o in obs]
    left = sum(1 for b in boxes if b.origin.x + b.size.width <= 0.52)
    right = sum(1 for b in boxes if b.origin.x >= 0.48)
    two_pages = left >= 4 and right >= 4

    def key(i):
        b = boxes[i]
        col = 1 if two_pages and (b.origin.x + b.size.width / 2) >= 0.5 else 0
        return (col, -b.origin.y)
    lines = []
    for i in sorted(range(len(obs)), key=key):
        cands = obs[i].topCandidates_(1)
        if cands:
            lines.append((str(cands[0].string()), cands[0]))
    return lines


def find_quote(lines, quote):
    """Locate a quote in the OCR'd lines (ignoring punctuation/case).
    Returns ((line, char) of first char, (line, char) of last char) or None."""
    chars = [(ch.lower(), li, ci) for li, (s, _) in enumerate(lines)
             for ci, ch in enumerate(s) if ch.isalnum()]
    hay = "".join(c[0] for c in chars)
    needle = "".join(ch.lower() for ch in quote if ch.isalnum())
    if len(needle) < 8:
        return None
    i = hay.find(needle)
    if i >= 0:
        return chars[i][1:], chars[i + len(needle) - 1][1:]
    # OCR sometimes garbles a word mid-quote: anchor on the start and the end instead.
    if len(needle) >= 40:
        k = 18
        a, b = hay.find(needle[:k]), hay.rfind(needle[-k:])
        if a >= 0 and b >= 0:
            end = b + k - 1
            span = end - a + 1
            if end > a and 0.75 * len(needle) <= span <= 1.3 * len(needle):
                return chars[a][1:], chars[end][1:]
    return None


def char_box(lines, li, ci):
    cand = lines[li][1]
    res = cand.boundingBoxForRange_error_((ci, 1), None)
    return res[0].boundingBox()  # normalized, origin bottom-left


def _mouse(kind, x, y):
    import Quartz
    check_stop()
    ev = Quartz.CGEventCreateMouseEvent(None, kind, (x, y), Quartz.kCGMouseButtonLeft)
    Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
    _expected["pos"] = (x, y)


def drag_select(x1, y1, x2, y2):
    import Quartz
    _mouse(Quartz.kCGEventMouseMoved, x1, y1)
    time.sleep(0.1)
    _mouse(Quartz.kCGEventLeftMouseDown, x1, y1)
    steps = 24
    for i in range(1, steps + 1):
        _mouse(Quartz.kCGEventLeftMouseDragged,
               x1 + (x2 - x1) * i / steps, y1 + (y2 - y1) * i / steps)
        time.sleep(0.03)
    time.sleep(0.15)
    _mouse(Quartz.kCGEventLeftMouseUp, x2, y2)


def click(x, y):
    import Quartz
    _mouse(Quartz.kCGEventMouseMoved, x, y)
    time.sleep(0.15)
    _mouse(Quartz.kCGEventLeftMouseDown, x, y)
    time.sleep(0.06)
    _mouse(Quartz.kCGEventLeftMouseUp, x, y)


def capture_rect(x, y, w, h):
    fd, path = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        subprocess.run(["screencapture", "-x", "-R", f"{x},{y},{w},{h}", path], check=True, timeout=20)
        with open(path, "rb") as f:
            return f.read()
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def popup_state(client, cfg, png):
    """Ask Claude which step of Kindle's highlight popup is on screen."""
    color = cfg.get("highlight_color", "yellow")
    prompt = (
        "This is a crop of the Kindle app for Mac, around some text the user just selected. "
        "Classify what is on screen and reply ONLY with JSON:\n"
        '{"state": "options" | "colors" | "existing" | "none", "x": <0-1 fraction of image width>, '
        '"y": <0-1 fraction of image height>, "what": "<max 6 words>"}\n'
        '- "options": a small popup/toolbar with actions such as Highlight, Note, Copy, Dictionary, Search. '
        "Return the center of the Highlight action (the highlighter/marker or yellow circle labelled Highlight).\n"
        f'- "colors": a row of highlight color swatches (small colored circles). Return the center of the {color} swatch.\n'
        '- "existing": the selected text is ALREADY highlighted: the popup offers to remove/delete/clear the highlight, '
        "or a color swatch already shows as selected (checkmark/ring). Do not return a position.\n"
        '- "none": neither is visible (no popup, or the text is already highlighted).\n'
        "NEVER choose a back arrow, left/right arrow, close, note, share, copy, dictionary or search button."
    )
    msg = client.messages.create(
        model=cfg["model"], max_tokens=600,
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                          "data": base64.b64encode(png).decode()}},
            {"type": "text", "text": prompt}]}])
    res = reply_json(msg, {"state": "none"})
    log.info("popup state: %s", res)
    return res


# ---------------------------------------------------------------------------
# Writing the short notes into Kindle itself (experimental)
# ---------------------------------------------------------------------------
NOTE_MAX_CHARS = 240


def clean_note(text):
    """One line of plain text, short enough for a Kindle note."""
    t = " ".join(str(text or "").split())
    if len(t) > NOTE_MAX_CHARS:
        cut = t[:NOTE_MAX_CHARS - 1]
        t = (cut.rsplit(" ", 1)[0] if " " in cut else cut).rstrip(",;:") + "\u2026"
    return t


def type_text(s):
    """Type text into whatever has keyboard focus, checking stop + Kindle focus as it goes."""
    import Quartz
    for i, ch in enumerate(s):
        check_stop()
        if i % 6 == 0 and not kindle_frontmost():
            raise FocusLost("Kindle lost focus while typing a note")
        n = len(ch.encode("utf-16-le")) // 2
        for down in (True, False):
            ev = Quartz.CGEventCreateKeyboardEvent(None, 0, down)
            Quartz.CGEventKeyboardSetUnicodeString(ev, n, ch)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, ev)
        time.sleep(0.02)


def safe_escape():
    """Escape only if Kindle is still in front, so we never poke another app."""
    try:
        if kindle_frontmost():
            press_key(53)
    except Exception:
        log.exception("escape failed")


# ---------------------------------------------------------------------------
# Marking quotes in Kindle: select -> highlight -> note.  Every step is gated on
# what is REALLY on screen (pixels + OCR of Kindle's own button labels), never on a guess.
# ---------------------------------------------------------------------------
POPUP_LABELS = ("Highlight", "Look Up", "Note", "Copy", "Pin", "Share", "Search", "Flashcard",
                "Translate", "Wikipedia", "Dictionary", "Delete")
SEL_FRAC, HL_FRAC, MARKER_PX = 0.25, 0.22, 6
_RECENT_NOTES = []              # notes already typed this run, so one is never typed for two quotes


def _px_is_select(r, g, b):
    return b >= 215 and b - r >= 30 and b - g >= 12 and r <= 225


def _px_is_yellow(r, g, b):
    return r >= 215 and g >= 175 and b <= 185 and r - b >= 60 and r - g <= 60


def _px_is_marker(r, g, b):     # the small saturated-blue "note" icon Kindle draws after a note
    return b >= 150 and r <= 120 and b - r >= 70


def region_pixels(png, crop, box, scale=1):
    """(w, h, RGBA bytes) of box=(x0,y0,x1,y1) in points relative to the crop, at `scale` px per point."""
    import Quartz
    img, _ = _cgimage(png)
    W, H = Quartz.CGImageGetWidth(img), Quartz.CGImageGetHeight(img)
    cw, ch = crop[2], crop[3]
    sx, sy = W / float(cw), H / float(ch)
    x0, y0 = max(0.0, box[0]), max(0.0, box[1])
    x1, y1 = min(float(cw), box[2]), min(float(ch), box[3])
    if x1 - x0 < 1 or y1 - y0 < 1:
        return 0, 0, b""
    sub = Quartz.CGImageCreateWithImageInRect(img, ((x0 * sx, y0 * sy), ((x1 - x0) * sx, (y1 - y0) * sy)))
    ow, oh = max(1, int(round((x1 - x0) * scale))), max(1, int(round((y1 - y0) * scale)))
    buf = bytearray(ow * oh * 4)
    ctx = Quartz.CGBitmapContextCreate(buf, ow, oh, 8, ow * 4, Quartz.CGColorSpaceCreateDeviceRGB(),
                                       Quartz.kCGImageAlphaPremultipliedLast)
    Quartz.CGContextSetInterpolationQuality(ctx, Quartz.kCGInterpolationHigh)
    Quartz.CGContextDrawImage(ctx, ((0, 0), (ow, oh)), sub)
    return ow, oh, bytes(buf)


def pixel_fraction(png, crop, rects, pred, scale=1):
    """Share of pixels inside the rects that satisfy pred(r,g,b), and the count."""
    hit = tot = 0
    for box in rects:
        _, _, d = region_pixels(png, crop, box, scale)
        for i in range(0, len(d), 4):
            tot += 1
            if pred(d[i], d[i + 1], d[i + 2]):
                hit += 1
    return (hit / tot if tot else 0.0), hit


def changed_fraction(png_a, png_b, crop, rects):
    hit = tot = 0
    for box in rects:
        _, _, a = region_pixels(png_a, crop, box)
        _, _, b = region_pixels(png_b, crop, box)
        if len(a) != len(b):
            return 0.0
        for i in range(0, len(a), 4):
            tot += 1
            if max(abs(a[i] - b[i]), abs(a[i + 1] - b[i + 1]), abs(a[i + 2] - b[i + 2])) > 40:
                hit += 1
    return hit / tot if tot else 0.0


def selection_present(png, base, crop, rects):
    """True only if the quote's own lines really show a text selection."""
    if pixel_fraction(png, crop, rects, _px_is_select)[0] >= SEL_FRAC:
        return True
    return changed_fraction(base, png, crop, rects) >= 0.4 and \
        pixel_fraction(png, crop, rects, _px_is_yellow)[0] < HL_FRAC


def highlight_present(png, base, crop, rects, color="yellow"):
    """True only if the quote's own lines really show a highlight background."""
    if pixel_fraction(png, crop, rects, _px_is_yellow)[0] >= HL_FRAC:
        return True
    if str(color).lower() == "yellow":
        return False
    return changed_fraction(base, png, crop, rects) >= 0.3 and \
        pixel_fraction(png, crop, rects, _px_is_select)[0] < 0.1


def marker_present(png, crop, rects):
    """True if the small blue note icon shows just after the end of the quote."""
    x0, y0, x1, y1 = rects[-1]
    return pixel_fraction(png, crop, [(x1 - 40, y0 - 14, x1 + 40, y1 + 3)], _px_is_marker, scale=2)[1] >= MARKER_PX


def find_yellow_blob(png, crop, rects):
    """A compact yellow circle outside the quote's own lines (a swatch in Kindle's colour row), as screen
    (x, y), or None. Wide yellow bands (other highlights on the page) are ignored by the size/shape test."""
    w, h, d = region_pixels(png, crop, (0, 0, crop[2], crop[3]))
    ex = [(r[0] - 3, r[1] - 3, r[2] + 3, r[3] + 3) for r in rects]
    pts = set()
    for y in range(h):
        for x in range(w):
            i = (y * w + x) * 4
            if _px_is_yellow(d[i], d[i + 1], d[i + 2]) and not any(a <= x <= c and b <= y <= e for a, b, c, e in ex):
                pts.add((x, y))
    best, seen = None, set()
    for p in sorted(pts):
        if p in seen:
            continue
        comp, stack = [], [p]
        seen.add(p)
        while stack:
            q = stack.pop()
            comp.append(q)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    n = (q[0] + dx, q[1] + dy)
                    if n in pts and n not in seen:
                        seen.add(n)
                        stack.append(n)
        xs, ys = [c[0] for c in comp], [c[1] for c in comp]
        bw, bh = max(xs) - min(xs) + 1, max(ys) - min(ys) + 1
        if len(comp) >= 40 and 10 <= bw <= 70 and 10 <= bh <= 70 and len(comp) >= 0.55 * bw * bh:
            cand = (crop[0] + sum(xs) / len(xs), crop[1] + sum(ys) / len(ys))
            if best is None or len(comp) > best[0]:
                best = (len(comp), cand)
    return best[1] if best else None


def _label_hits(lines, cw, ch):
    """Every popup-button label the OCR sees: [(label, x, y)] in points relative to the capture."""
    hits = []
    for s, cand in lines:
        for label in POPUP_LABELS:
            for m in re.finditer(r"(?<![A-Za-z])" + re.escape(label) + r"(?![A-Za-z])", s, re.I):
                try:
                    bb = cand.boundingBoxForRange_error_((m.start(), len(label)), None)[0].boundingBox()
                except Exception:
                    continue
                hits.append((label, (bb.origin.x + bb.size.width / 2) * cw,
                             (1 - (bb.origin.y + bb.size.height / 2)) * ch))
    return hits


def read_popup(png, crop):
    """Kindle's selection popup, found by its own button labels (3+ of Highlight/Look Up/Note/Copy/... lined up
    in a row or a column). Returns {label: (screen_x, screen_y)} of where to click, or {} if no popup."""
    cx, cy, cw, ch = crop
    hits = _label_hits(ocr_lines(png), cw, ch)
    best = {}
    for axis, tol in ((1, 10), (0, 30)):          # a row shares y, a column shares x
        for anchor in hits:
            grp = {}
            for lab, x, y in hits:
                if abs((x, y)[axis] - (anchor[1], anchor[2])[axis]) <= tol:
                    grp.setdefault(lab, (x, y))
            if len(grp) >= 3 and len(grp) > len(best):
                best = {lab: ((cx + x), (cy + y - (26 if axis == 1 else 0))) for lab, (x, y) in grp.items()}   # row: icon sits above its label
    return best


def read_editor(png, crop):
    """Kindle's note editor (a dark NOTE panel): None, or {title, panel, close, text, saved} in points relative
    to the capture (close is screen coordinates). Dark-panel check keeps the word NOTE on a page from fooling it."""
    cx, cy, cw, ch = crop
    lines = ocr_lines(png)
    for s, cand in lines:
        m = re.search(r"(?<![A-Za-z])NOTE(?![A-Za-z])", s)
        if not m:
            continue
        try:
            bb = cand.boundingBoxForRange_error_((m.start(), 4), None)[0].boundingBox()
        except Exception:
            continue
        tx, ty = (bb.origin.x + bb.size.width / 2) * cw, (1 - (bb.origin.y + bb.size.height / 2)) * ch
        _, _, d = region_pixels(png, crop, (tx - 10, ty + 14, tx + 220, ty + 70))
        lum = [(d[i] + d[i + 1] + d[i + 2]) / 3.0 for i in range(0, len(d), 4)]
        if not lum or sum(lum) / len(lum) > 70:
            continue
        left, right = tx - 10, tx + 220                      # widen to the panel's real edges along a blank row
        rw, _, row = region_pixels(png, crop, (0, ty + 20, cw, ty + 26))
        if rw:
            dark = [all((row[(r * rw + x) * 4] + row[(r * rw + x) * 4 + 1] + row[(r * rw + x) * 4 + 2]) / 3.0 < 90
                        for r in range(len(row) // 4 // rw)) for x in range(rw)]
            x = int(tx)
            while x > 0 and any(dark[max(0, x - 6):x]):
                x -= 1
            left = x
            x = int(tx)
            while x < rw - 1 and any(dark[x:x + 6]):
                x += 1
            right = x
        bottom = ch                                          # panel's lower edge: scan down a blank column
        cw2, ch2, col = region_pixels(png, crop, (right - 60, ty, right - 54, ch))
        if ch2:
            for yy in range(ch2):
                px = col[(yy * cw2) * 4: (yy * cw2) * 4 + 3]
                if (px[0] + px[1] + px[2]) / 3.0 >= 90 and yy > 20:
                    bottom = ty + yy
                    break
        text, saved = [], False
        for s2, c2 in lines:
            try:
                b2 = c2.boundingBoxForRange_error_((0, len(s2)), None)[0].boundingBox()
            except Exception:
                continue
            mx, my = (b2.origin.x + b2.size.width / 2) * cw, (1 - (b2.origin.y + b2.size.height / 2)) * ch
            if left - 4 <= mx <= right + 4 and ty - 10 <= my <= bottom:
                if abs(my - ty) <= 10:
                    saved = saved or bool(re.search(r"saved", s2, re.I))
                elif my > ty + 10:
                    text.append(s2)
        return {"title": (cx + tx, cy + ty), "panel": (left, ty - 14, right, bottom),
                "close": (cx + right - 19, cy + ty), "text": " ".join(text), "saved": saved}
    return None


def note_text_matches(shown, note):
    """True if (most of) the note shows in the editor's OCR text."""
    a, b = _norm(note), _norm(shown)
    if not a or not b:
        return False
    m = difflib.SequenceMatcher(None, a, b, autojunk=False).find_longest_match(0, len(a), 0, len(b))
    return m.size >= 0.8 * len(a)


def quote_rects(lines, hit, w, h):
    """The screen area of each line of the quote, in points relative to the window (top-left origin)."""
    (l1, c1), (l2, c2) = hit
    out = []
    for li in range(l1, l2 + 1):
        s = lines[li][0]
        a = c1 if li == l1 else next((i for i, ch in enumerate(s) if ch.isalnum()), 0)
        b = c2 if li == l2 else max((i for i, ch in enumerate(s) if ch.isalnum()), default=len(s) - 1)
        ba, bb = char_box(lines, li, a), char_box(lines, li, b)
        top = 1 - max(ba.origin.y + ba.size.height, bb.origin.y + bb.size.height)
        bot = 1 - min(ba.origin.y, bb.origin.y)
        pad = (bot - top) * 0.1
        out.append((ba.origin.x * w, (top + pad) * h, (bb.origin.x + bb.size.width) * w, (bot - pad) * h))
    return out


def locate_quote(quote):
    """A FRESH screenshot + OCR of the Kindle window. Returns where the quote is right now, or None."""
    x, y, w, h = kindle_window_rect()
    png = capture_rect(x, y, w, h)
    lines = ocr_lines(png)
    hit = find_quote(lines, quote)
    if not hit:
        return None
    (l1, c1), (l2, c2) = hit
    b1, b2 = char_box(lines, l1, c1), char_box(lines, l2, c2)
    return {"win": (x, y, w, h),
            "start": (x + (b1.origin.x + 0.002) * w, y + (1 - (b1.origin.y + b1.size.height / 2)) * h),
            "end": (x + (b2.origin.x + b2.size.width - 0.002) * w, y + (1 - (b2.origin.y + b2.size.height / 2)) * h),
            "rects": quote_rects(lines, hit, w, h)}


def crop_for(loc):
    """Capture area around the quote (room above for the popup), plus the quote's rects relative to it."""
    x, y, w, h = loc["win"]
    ymin = min(r[1] for r in loc["rects"]) + y
    ymax = max(r[3] for r in loc["rects"]) + y
    xmid = (loc["start"][0] + loc["end"][0]) / 2
    cw = min(800, w)
    cx = int(max(x, min(x + w - cw, xmid - cw / 2)))
    cy = int(max(y, ymin - 170))
    ch = int(min(y + h, ymax + 170) - cy)
    rects = [(r[0] + x - cx, r[1] + y - cy, r[2] + x - cx, r[3] + y - cy) for r in loc["rects"]]
    return (cx, cy, cw, ch), rects


def _focus_check():
    check_stop()
    if not kindle_frontmost():
        raise FocusLost("Kindle lost focus while marking a quote")


def select_quote(quote, attempt, need_pixels=True):
    """Drag-select the quote and PROVE it: selection colour over its lines AND Kindle's popup visible.
    Returns (info, reason). Attempt 2 re-locates the text and nudges the drag."""
    loc = locate_quote(quote)
    if not loc:
        return None, "quote no longer found on screen"
    crop, rects = crop_for(loc)
    (sx1, sy1), (sx2, sy2) = loc["start"], loc["end"]
    if attempt > 1:
        sx1, sx2 = sx1 - 3, sx2 + 3
    _focus_check()
    base = capture_rect(*crop)
    drag_select(sx1, sy1, sx2, sy2)
    saw_sel = False
    for _ in range(4):
        time.sleep(0.6)
        _focus_check()
        png = capture_rect(*crop)
        if need_pixels and not selection_present(png, base, crop, rects):
            continue
        saw_sel = True
        popup = read_popup(png, crop)
        if popup:
            return {"loc": loc, "crop": crop, "rects": rects, "base": base, "popup": popup}, ""
    safe_escape()
    time.sleep(0.4)
    return None, ("selected but no Kindle popup appeared" if saw_sel else "the text didn't get selected")


def select_with_retry(quote, need_pixels=True):
    reason = ""
    for attempt in (1, 2):
        info, reason = select_quote(quote, attempt, need_pixels)
        if info:
            return info, ""
        log.info("selection attempt %d failed: %s | %r", attempt, reason, quote[:50])
        if reason.startswith("quote no longer"):
            break
    return None, reason


def _reopen_popup_for_note(loc_quote, info):
    """After highlighting: get a popup that offers Note. Click the highlighted text; else select it again."""
    crop, rects = info["crop"], info["rects"]
    cx, cy = crop[0], crop[1]
    r0 = rects[0]
    px, py = cx + r0[0] + (r0[2] - r0[0]) * 0.3, cy + (r0[1] + r0[3]) / 2
    for how in ("click", "select"):
        if how == "click":
            _focus_check()
            click(px, py)
            time.sleep(0.4)
            found = None
            for _ in range(3):
                time.sleep(0.6)
                _focus_check()
                p = read_popup(capture_rect(*crop), crop)
                if p:
                    found = p
                    break
            if found and "Note" in found:
                return found, crop
            safe_escape()
            time.sleep(0.5)
        else:
            sel, reason = select_with_retry(loc_quote, need_pixels=False)   # on a highlight the popup alone is the proof
            if sel and "Note" in sel["popup"]:
                return sel["popup"], sel["crop"]
            if sel:
                safe_escape()
    return None, crop


def _window_png():
    x, y, w, h = kindle_window_rect()
    crop = (x, y, w, h)
    return capture_rect(*crop), crop


def mark_quote(client, cfg, quote, note, already=False):
    """Select -> highlight -> (note) one quote, verifying every step on screen.
    Returns {highlight, note, reason, fatal}. A quote is only counted when its result was SEEN."""
    res = {"highlight": False, "note": False, "reason": "", "fatal": False}
    color = cfg.get("highlight_color", "yellow")
    info, reason = select_with_retry(quote)
    if not info:
        res["reason"] = reason
        return res
    crop, rects, popup = info["crop"], info["rects"], info["popup"]

    # --- 1. highlight (always first: a note alone leaves the text plain)
    if already:
        res["highlight"] = True            # Claude saw it already highlighted; note only if asked, below
    else:
        if "Highlight" not in popup:
            res["reason"] = "Kindle's popup had no Highlight button (passage may already have one)"
            safe_escape()
            return res
        _focus_check()
        click(*popup["Highlight"])
        ok, retried, colors_clicked = False, False, False
        for i in range(5):
            time.sleep(0.7)
            _focus_check()
            png = capture_rect(*crop)
            if highlight_present(png, info["base"], crop, rects, color):
                ok = True
                break
            if i >= 1 and not colors_clicked:   # still no highlight: popup unchanged, or Kindle's colour row
                again = read_popup(png, crop)
                if "Highlight" in again and not retried:   # the popup is still there: the click didn't take
                    retried = True
                    _focus_check()
                    click(*again["Highlight"])
                    continue
                pt = None
                st = popup_state(client, cfg, png)
                if st.get("state") == "colors":
                    try:
                        fx, fy = float(st["x"]), float(st["y"])
                        if 0 <= fx <= 1 and 0 <= fy <= 1:
                            pt = (crop[0] + fx * crop[2], crop[1] + fy * crop[3])
                    except (KeyError, TypeError, ValueError):
                        pass
                if pt is None and "Highlight" not in again:   # Kindle's colour row: the yellow circle itself
                    pt = find_yellow_blob(png, crop, rects)
                if pt:
                    _focus_check()
                    click(*pt)
                    colors_clicked = True
        if not ok:
            res["reason"] = "the highlight never showed up on the page"
            safe_escape()
            return res
        res["highlight"] = True
    if not note:
        safe_escape()
        time.sleep(0.4)
        return res

    # --- 2. note, on the highlighted passage
    safe_escape()
    time.sleep(0.5)
    popup2, crop2 = _reopen_popup_for_note(quote, info)
    if not popup2:
        res["reason"] = "couldn't get Kindle's Note button back on the highlighted text"
        safe_escape()
        return res
    _focus_check()
    click(*popup2["Note"])
    ed, wcrop = None, None
    for _ in range(5):
        time.sleep(0.8)
        _focus_check()
        wpng, wcrop = _window_png()
        ed = read_editor(wpng, wcrop)
        if ed:
            break
    if not ed:
        res["reason"] = "the Note button didn't open an editor"
        safe_escape()
        return res

    typed = False
    for attempt in (1, 2):
        if attempt == 2:                   # first try didn't land: click into the text area once, retry
            l, t, r, b = ed["panel"]
            _focus_check()
            click(wcrop[0] + (l + r) / 2, ed["title"][1] + 48)
            time.sleep(0.4)
        type_text(note)
        time.sleep(0.8)
        _focus_check()
        wpng, wcrop = _window_png()
        ed2 = read_editor(wpng, wcrop)
        if ed2 and note_text_matches(ed2["text"], note):
            typed, ed = True, ed2
            break
        if not ed2:
            res["reason"] = "the note editor closed while typing"
            safe_escape()
            return res
        ed = ed2
    saved = bool(ed.get("saved"))
    if not typed:
        res["reason"] = "typed text never showed in the note editor"
        _close_editor(ed, wcrop)
        return res
    for _ in range(3):                     # Kindle flashes "Saved" for a moment after autosave
        if saved:
            break
        time.sleep(0.4)
        wpng, wcrop = _window_png()
        e3 = read_editor(wpng, wcrop)
        if not e3:
            break
        saved = bool(e3.get("saved"))
        ed = e3
    closed = _close_editor(ed, wcrop)
    if not closed:
        res["reason"], res["fatal"] = "couldn't close Kindle's note editor", True
        return res
    time.sleep(0.6)
    png = capture_rect(*crop)
    marker = marker_present(png, crop, rects)
    still_hl = highlight_present(png, info["base"], crop, rects, color)
    log.info("note check: saved_flag=%s marker=%s highlight=%s", saved, marker, still_hl)
    if not still_hl:
        res["highlight"] = False
    if saved or marker:
        res["note"] = True
        _RECENT_NOTES.append(_norm(note))
    else:
        res["reason"] = "couldn't confirm Kindle saved the note"
    return res


def _close_editor(ed, wcrop):
    """Close the note editor (its x button, then Escape) and check it's really gone."""
    for how in ("x", "esc"):
        _focus_check()
        if how == "x":
            click(*ed["close"])
        else:
            press_key(53)
        for _ in range(2):
            time.sleep(0.7)
            wpng, wcrop = _window_png()
            if not read_editor(wpng, wcrop):
                return True
    return False


def mark_quotes(client, cfg, result, kstate, notes_ok=True):
    """Highlight each annotated quote in Kindle and add its note. Returns
    {highlights, notes, failed, hl_problem, note_problem}. Failures skip the quote and are logged."""
    out = {"highlights": 0, "notes": 0, "failed": 0, "hl_problem": "", "note_problem": ""}
    for n in result.get("annotations", []):
        check_stop()
        quote = n.get("quote", "")
        note = clean_note(n.get("note")) if notes_ok else ""
        if note and _norm(note) in _RECENT_NOTES[-6:]:
            log.info("same note text as one already typed, not repeating it: %r", note[:60])
            note = ""
        if n.get("already_highlighted"):
            log.info("skipping, already highlighted: %r", quote[:50])
            continue
        try:
            r = mark_quote(client, cfg, quote, note, False)
        except BaseException:
            safe_escape()
            raise
        log.info("kindle mark: highlight=%s note=%s reason=%r | note=%r quote=%r",
                 r["highlight"], r["note"], r["reason"], note[:60], quote[:50])
        out["highlights"] += int(r["highlight"])
        out["notes"] += int(r["note"])
        if r["reason"].startswith("quote no longer"):
            continue                         # page moved on: not a Kindle problem, just skip it
        if r["highlight"] and (r["note"] or not note):
            kstate["hl_fail"] = kstate["note_fail"] = 0
            continue
        out["failed"] += 1
        if r["fatal"]:
            out["hl_problem"] = r["reason"]
            break
        if r["highlight"]:                   # highlighted fine, only the note failed
            kstate["note_fail"] += 1
            if kstate["note_fail"] >= 2:
                out["note_problem"] = r["reason"]
                notes_ok = False
        else:
            kstate["hl_fail"] += 1
            if kstate["hl_fail"] >= 3:
                out["hl_problem"] = r["reason"]
                break
    return out


_SESSION = {"written": False}   # one "Session" heading per run in the notes file


def append_notes(cfg, book, page_no, result):
    notes = result.get("annotations", [])
    if not notes:
        return 0
    path = cfg["output_file"]
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    new = not os.path.exists(path)
    with open(path, "a", encoding="utf-8") as f:
        if new:
            f.write(f"# Kindle annotations\n\n_{datetime.now():%Y-%m-%d}_\n\n")
        if not _SESSION["written"]:
            f.write(f"---\n\n### Session {datetime.now():%Y-%m-%d %H:%M}" + (f" \u2014 {book}" if book else "") + "\n\n")
            _SESSION["written"] = True
        ch = f" ({result['chapter']})" if result.get("chapter") else ""
        f.write(f"## Page {page_no} of this session{ch}\n\n")
        for n in notes:
            quote = n.get("quote", "").strip()
            note = (n.get("note") or "").strip()
            f.write(f"> {quote}\n\n" + (f"- {note}\n\n" if note else ""))
    return len(notes)


# ---------------------------------------------------------------------------
# The reading run: page turns, end-of-book detection, error recovery
# ---------------------------------------------------------------------------
def start_caffeinate():
    """Keep the Mac (and screen) awake while a run is going."""
    try:
        return subprocess.Popen(["caffeinate", "-dis"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        log.exception("caffeinate unavailable")
        return None


def _short(e, n=160):
    return " ".join(str(e).split())[:n] or e.__class__.__name__


def _fmt_elapsed(sec):
    sec = int(sec)
    return f"{sec // 60}m {sec % 60:02d}s" if sec >= 60 else f"{sec}s"


class Runner:
    """One annotation run. `report(kind, status, detail, page=None, latest=None)` updates the UI."""

    def __init__(self, cfg, report):
        self.cfg, self.report = cfg, report
        self.s = {"pages": 0, "notes": 0, "highlights": 0, "kindle_notes": 0, "kindle_failed": 0, "turns": 0, "jumps": 0}
        self.steps = []             # footer page numbers moved per turn, to spot a jump
        self.pos = None             # footer reading of the page being worked on
        self.kstate = {"hl_fail": 0, "note_fail": 0}
        del _RECENT_NOTES[:]
        self.kn_ok = True          # writing notes into Kindle still allowed this run
        self.hl_ok = True          # Kindle highlighting still allowed this run
        self.warn = ""
        self.fails = 0             # consecutive pages where Claude didn't answer
        self.seen, self.recent = set(), []
        self.latest = ""
        self.auth_failed = False
        self.report_page = None
        self.t0 = 0.0

    # --- text for the UI
    def summary(self):
        s, cfg = self.s, self.cfg
        t = f"{s['notes']} notes saved"
        if cfg.get("highlight_in_kindle"):
            t += f" · {s['highlights']} highlights ({s['kindle_notes']} with Kindle notes)"
            if s["kindle_failed"]:
                t += f" · {s['kindle_failed']} skipped"
        return t

    def live(self):
        return f"{self.summary()} · {_fmt_elapsed(_now() - self.t0)}" + (f"\n{self.warn}" if self.warn else "")

    def final(self):
        return f"{self.summary()} in {_fmt_elapsed(_now() - self.t0)}." + (f" {self.warn}" if self.warn else "")

    def say(self, status, page=None, kind="running"):
        self.report(kind, status, self.live(), page, self.latest)

    # --- one page turn
    def advance(self, sig, pos=None):
        """Turn ONE page and wait (as long as it takes) for it to show up. Returns (ok, png, sig, pos); ok False = stuck.

        The key is pressed once. If the page hasn't changed we keep LOOKING, we do not press again: Kindle may just be
        slow (syncing, rendering), and every extra press is queued and turns another page later. Only after a long,
        fully quiet wait (turn_timeout, default 20 s) do we press once more, in case the key really was lost."""
        cfg = self.cfg
        patience = float(cfg.get("turn_timeout", 20.0))
        for attempt in (1, 2):
            if not kindle_frontmost():
                raise FocusLost("Kindle lost focus")
            self.s["turns"] += 1
            turn_page()
            t0 = _now()
            log.info("turn %d: pressed Right (press %d of this step) | before: %s sig=%s", self.s["turns"], attempt,
                     pos_str(pos), sig_id(sig))
            png = s2 = None
            looks = 0
            while _now() - t0 < patience:
                nap(0.4)
                looks += 1
                if looks % 5 == 0 and not kindle_frontmost():
                    raise FocusLost("Kindle lost focus")
                p = capture_page()
                sg = page_signature(p)
                if not same_page(sig, sg):
                    png, s2 = p, sg
                    break
            if png is None:
                log.warning("turn %d: page unchanged after %.0fs of watching (press %d)", self.s["turns"], _now() - t0, attempt)
                continue
            stable = False
            for _ in range(8):                       # wait out the page-turn animation: two identical looks in a row
                nap(float(cfg.get("page_settle", 0.4)) + 0.1)
                p3 = capture_page()
                s3 = page_signature(p3)
                if same_page(s2, s3):
                    stable = True
                    break
                png, s2 = p3, s3
            pos2 = reading_position(png)
            log.info("turn %d: changed after %.1fs%s | after: %s sig=%s", self.s["turns"], _now() - t0,
                     "" if stable else " (never fully settled)", pos_str(pos2), sig_id(s2))
            return True, png, s2, pos2
        return False, None, None, None

    def check_jump(self, before, after):
        """Log (and tell the user about) a turn that moved the book by much more than the usual step."""
        a, b = (before or {}).get("page"), (after or {}).get("page")
        if a is None or b is None:
            return
        d = b - a
        self.steps.append(d)
        usual = sorted(self.steps[:-1])[len(self.steps[:-1]) // 2] if len(self.steps) > 2 else None
        if d > 0 and usual is not None and usual > 0 and d >= 2 * usual and d - usual >= 2:
            self.s["jumps"] += 1
            log.warning("JUMP: one page turn moved %d -> %d (%+d; usual step %d)", a, b, d, usual)
            self.warn = f"Kindle jumped from page {a} to {b} in one turn (usually {usual}). Check the log."
        elif d <= 0:
            log.warning("turn moved the footer %d -> %d (%+d)", a, b, d)

    # --- Claude + notes for one page
    def ask(self, client, png, page, title):
        self.say(f"Page {page}: reading with Claude…", page)
        try:
            result = ask_claude(client, self.cfg, prepare_for_claude(png), page, title, self.recent)
            self.fails = 0
            return result
        except (Stopped, FocusLost):
            raise
        except Exception as e:
            auth = getattr(anthropic, "AuthenticationError", None)
            if auth is not None and isinstance(e, auth):
                self.auth_failed = True
                raise FatalRun("Claude rejected your API key. Click Change under Settings and paste a new one.")
            self.fails += 1
            log.exception("Claude call failed (%d in a row)", self.fails)
            if self.fails >= 3:
                raise FatalRun(f"Claude isn't answering ({_short(e)}). Check your internet connection and API key, then try again.")
            self.report("warn", f"Page {page}: Claude didn't answer, skipping this page", _short(e), page, self.latest)
            nap(2.0 * self.fails)
            return None

    def kindle_step(self, client, png, result):
        """Highlight + write notes into Kindle, checking every step on screen. True if the screen was touched."""
        cfg = self.cfg
        anns = result.get("annotations", [])
        if not (cfg.get("highlight_in_kindle") and self.hl_ok and anns):
            return False
        try:
            now = capture_page()
            if other_page(page_signature(png), page_signature(now)):
                log.warning("the page changed while Claude was reading it (was %s, now %s): not marking this one",
                            pos_str(self.pos), pos_str(reading_position(now)))
                self.pos = reading_position(now)
                return True                          # (so the run re-baselines on what is really showing)
            self.say("Highlighting in Kindle\u2026", self.report_page)
            out = mark_quotes(client, cfg, result, self.kstate, notes_ok=self.kn_ok)
            self.s["highlights"] += out["highlights"]
            self.s["kindle_notes"] += out["notes"]
            self.s["kindle_failed"] += out["failed"]
            if out["hl_problem"]:
                self.hl_ok = self.kn_ok = False
                self.warn = (f"Highlighting in Kindle was turned off for the rest of this run ({out['hl_problem']}). "
                             "Your Markdown notes continue.")
                log.warning("kindle highlighting disabled for this run: %s", out["hl_problem"])
            elif out["note_problem"]:
                self.kn_ok = False
                self.warn = (f"Writing notes into Kindle was turned off for the rest of this run ({out['note_problem']}). "
                             "Highlights and your Markdown notes continue.")
                log.warning("kindle notes disabled for this run: %s", out["note_problem"])
            return True
        except (Stopped, FocusLost):
            raise
        except Exception as e:
            log.exception("kindle highlighting failed")
            self.hl_ok = self.kn_ok = False
            self.warn = f"Highlighting in Kindle was turned off for the rest of this run ({_short(e, 100)}). Your Markdown notes continue."
            safe_escape()
            return True

    def annotate(self, client, png, page, title):
        result = self.ask(client, png, page, title)
        if result is None:
            return False
        result = normalize_result(result, self.seen, self.cfg)
        self.s["notes"] += append_notes(self.cfg, title, page, result)
        for a in result["annotations"]:
            self.recent.append(a["quote"][:90])
            self.latest = "Latest: \u201c" + (a["quote"][:80] + ("\u2026" if len(a["quote"]) > 80 else "")) + "\u201d"
        self.recent = self.recent[-12:]
        return self.kindle_step(client, png, result)

    # --- the run
    def run(self):
        cfg = self.cfg
        self.t0 = _now()
        caffeinate = None
        try:
            caffeinate = start_caffeinate()
            if not accessibility_ok():
                log.error("Accessibility not granted to Kindle Annotator")
                open_settings("accessibility")
                return self.report("error", "Needs Accessibility permission",
                                   "Turn on Kindle Annotator in System Settings > Privacy & Security > Accessibility.")
            client = anthropic.Anthropic(api_key=get_api_key(), max_retries=3, timeout=60.0)
            self.report("running", "Starting…", "Switching to Kindle.", 0, "")
            activate_kindle()
            nap(1.0)
            title = kindle_book_title()
            png = capture_page()
            sig = page_signature(png)
            self.pos = reading_position(png)
            every = max(1, int(cfg["every_n_pages"]))
            maxp = int(cfg["max_pages"])
            for page in range(1, maxp + 1):
                self.s["pages"] = page
                self.report_page = page
                if not kindle_frontmost():
                    raise FocusLost("Kindle lost focus")
                self.say(f"Reading page {page} of up to {maxp}", page)
                log.info("step %d: working on %s sig=%s", page, pos_str(self.pos), sig_id(sig))
                if (page - 1) % every == 0 and self.annotate(client, png, page, title):
                    png = capture_page()             # highlighting changed the screen: re-baseline
                    sig = page_signature(png)
                if page == maxp:
                    break                            # that was the last page we're allowed to read
                ok, p2, s2, pos2 = self.advance(sig, self.pos)
                if not ok:
                    return self.report("done", "Finished: end of book?",
                                       "The page stopped changing, even after waiting and pressing the key again. " + self.final(),
                                       page, self.latest)
                self.check_jump(self.pos, pos2)
                png, sig, self.pos = p2, s2, pos2
            self.report("done", "All done", f"Reached your {maxp}-page limit. {self.final()}", maxp, self.latest)
        except Stopped:
            self.report("warn", "Stopped", f"You moved the mouse or clicked Stop. {self.final()}", None, self.latest)
            log.info("stopped by user")
        except FocusLost:
            self.report("warn", "Stopped: Kindle lost focus", self.final(), None, self.latest)
        except FatalRun as e:
            log.error("run ended: %s", e)
            self.report("error", "Stopped", f"{e} {self.final()}", None, self.latest)
        except Exception as e:
            log.exception("run failed")
            self.report("error", "Something went wrong", f"{_short(e, 280)} ({self.final()})", None, self.latest)
        finally:
            if caffeinate is not None:
                try:
                    caffeinate.terminate()
                except Exception:
                    pass

import objc
from Foundation import NSObject
from AppKit import (NSWindow, NSView, NSTextField, NSSecureTextField, NSButton, NSMakeRect, NSApplication,
                    NSBackingStoreBuffered, NSWindowStyleMaskTitled, NSWindowStyleMaskClosable,
                    NSWindowStyleMaskMiniaturizable, NSButtonTypeSwitch, NSBezelStyleRounded,
                    NSFont, NSColor, NSImage, NSImageView, NSBezierPath, NSProgressIndicator,
                    NSVisualEffectView, NSFontWeightSemibold, NSFontWeightRegular, NSFontWeightBold)

_APP = {"app": None}
FULL_SIZE_CONTENT = 1 << 15


def _pretty_path(p):
    home = os.path.expanduser("~")
    return "~" + p[len(home):] if p.startswith(home) else p


class Handler(NSObject):
    def startStop_(self, sender):
        _APP["app"].on_toggle(None)

    def save_(self, sender):
        _APP["app"].win.save_clicked()

    def saveKey_(self, sender):
        _APP["app"].win.save_key()

    def openNotes_(self, sender):
        _APP["app"].open_notes(None)

    def openLog_(self, sender):
        subprocess.run(["open", LOG_PATH])

    def fixAccessibility_(self, sender):
        open_settings("accessibility")

    def fixScreen_(self, sender):
        open_settings("screen")

    def fixKey_(self, sender):
        _APP["app"].win.focus_key()

    def changeKey_(self, sender):
        _APP["app"].win.focus_key()

    def cancelKey_(self, sender):
        _APP["app"].win.cancel_key()

    def removeKey_(self, sender):
        _APP["app"].win.remove_key()

    def fixKindle_(self, sender):
        subprocess.run(["open", "-a", "Kindle"])

    def toggleHl_(self, sender):
        _APP["app"].win.apply_settings(quiet=True)

    def controlTextDidEndEditing_(self, note):
        _APP["app"].win.apply_settings(quiet=True)


class FlippedView(NSView):
    """A view whose origin is top-left, so layout below reads top to bottom."""
    def isFlipped(self):
        return True


class Card(FlippedView):
    """Soft rounded panel that adapts to light/dark mode."""
    def drawRect_(self, rect):
        path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            NSMakeRect(0.5, 0.5, self.bounds().size.width - 1, self.bounds().size.height - 1), 12, 12)
        NSColor.labelColor().colorWithAlphaComponent_(0.055).setFill()
        path.fill()
        NSColor.labelColor().colorWithAlphaComponent_(0.10).setStroke()
        path.setLineWidth_(1)
        path.stroke()


class Dot(NSView):
    color = None

    def drawRect_(self, rect):
        (self.color or NSColor.secondaryLabelColor()).setFill()
        NSBezierPath.bezierPathWithOvalInRect_(self.bounds()).fill()


def _symbol(name):
    try:
        return NSImage.imageWithSystemSymbolName_accessibilityDescription_(name, None)
    except Exception:
        return None


KIND_COLORS = {
    "idle": lambda: NSColor.tertiaryLabelColor(),
    "ready": lambda: NSColor.systemGreenColor(),
    "running": lambda: NSColor.controlAccentColor(),
    "done": lambda: NSColor.systemGreenColor(),
    "warn": lambda: NSColor.systemOrangeColor(),
    "error": lambda: NSColor.systemRedColor(),
}


class Panel:
    """The main window: status, Start/Stop, ready-check, and settings."""
    W, H = 620, 734
    TIP = "Tip: to stop at any time, just move your mouse. Don't use the mouse or keyboard while it runs."
    KO = 18           # vertical offset for rows below the "notes in Kindle" checkbox
    M = 24            # outer margin
    CW = 572          # content width

    def __init__(self, app):
        self.app = app
        self.editing_key = False
        self.handler = Handler.alloc().init()
        style = (NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable
                 | FULL_SIZE_CONTENT)
        self.win = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, self.W, self.H), style, NSBackingStoreBuffered, False)
        self.win.setTitle_("Kindle Annotator")
        self.win.setTitlebarAppearsTransparent_(True)
        self.win.setTitleVisibility_(1)  # hidden
        self.win.setMovableByWindowBackground_(True)
        self.win.setReleasedWhenClosed_(False)
        self.win.setFrameAutosaveName_("KindleAnnotatorMain")
        if not self.win.setFrameUsingName_("KindleAnnotatorMain"):
            self.win.center()
        fx = NSVisualEffectView.alloc().initWithFrame_(NSMakeRect(0, 0, self.W, self.H))
        fx.setMaterial_(21)       # under-window background
        fx.setBlendingMode_(0)    # behind window
        fx.setState_(1)           # always active
        self.win.setContentView_(fx)
        v = FlippedView.alloc().initWithFrame_(NSMakeRect(0, 0, self.W, self.H))
        v.setAutoresizingMask_(18)
        fx.addSubview_(v)
        self.root = v
        self._build()
        self.load_fields()

    # --- widgets ---
    def _label(self, v, text, x, y, w, h, size=13, weight=None, secondary=False, wrap=False, color=None):
        t = (NSTextField.wrappingLabelWithString_(text) if wrap else NSTextField.labelWithString_(text))
        t.setFrame_(NSMakeRect(x, y, w, h))
        t.setFont_(NSFont.systemFontOfSize_weight_(size, weight if weight is not None else NSFontWeightRegular))
        if color is not None:
            t.setTextColor_(color)
        elif secondary:
            t.setTextColor_(NSColor.secondaryLabelColor())
        v.addSubview_(t)
        return t

    def _field(self, v, x, y, w, secure=False, placeholder=""):
        cls = NSSecureTextField if secure else NSTextField
        f = cls.alloc().initWithFrame_(NSMakeRect(x, y, w, 24))
        f.setDelegate_(self.handler)
        if placeholder:
            f.setPlaceholderString_(placeholder)
        v.addSubview_(f)
        return f

    def _button(self, v, title, x, y, w, h, action, small=False, primary=False):
        b = NSButton.alloc().initWithFrame_(NSMakeRect(x, y, w, h))
        b.setTitle_(title)
        b.setBezelStyle_(NSBezelStyleRounded)
        if small:
            b.setControlSize_(1)
            b.setFont_(NSFont.systemFontOfSize_(11))
        if primary:
            b.setKeyEquivalent_("\r")
        b.setTarget_(self.handler)
        b.setAction_(objc.selector(None, selector=action.encode(), signature=b"v@:@"))
        v.addSubview_(b)
        return b

    def _card(self, y, h):
        c = Card.alloc().initWithFrame_(NSMakeRect(self.M, y, self.CW, h))
        self.root.addSubview_(c)
        return c

    def _build(self):
        v, M, CW = self.root, self.M, self.CW
        KO = self.KO

        # Header
        icon = NSImage.alloc().initWithContentsOfFile_(resource_path("KindleAnnotator.icns"))
        if icon is not None:
            iv = NSImageView.alloc().initWithFrame_(NSMakeRect(M, 34, 56, 56))
            iv.setImage_(icon)
            v.addSubview_(iv)
        self._label(v, "Kindle Annotator", 92, 38, 400, 28, size=22, weight=NSFontWeightBold)
        self._label(v, "Reads your Kindle pages with Claude and saves smart notes to a Markdown file.",
                    92, 66, 500, 18, size=12, secondary=True)

        # Status card
        y0 = 108
        c = self._card(y0, 122)
        self.dot = Dot.alloc().initWithFrame_(NSMakeRect(20, 22, 10, 10))
        c.addSubview_(self.dot)
        self.spinner = NSProgressIndicator.alloc().initWithFrame_(NSMakeRect(17, 18, 16, 16))
        self.spinner.setStyle_(1)  # spinning
        self.spinner.setControlSize_(1)
        self.spinner.setDisplayedWhenStopped_(False)
        c.addSubview_(self.spinner)
        self.status = self._label(c, "Idle", 44, 15, 340, 22, size=15, weight=NSFontWeightSemibold)
        self.detail = self._label(c, "", 44, 40, 340, 34, size=12, secondary=True, wrap=True)
        self.btn = self._button(c, "Start annotating", self.CW - 18 - 160, 13, 160, 32, "startStop:", primary=True)
        self.bar = NSProgressIndicator.alloc().initWithFrame_(NSMakeRect(18, 82, CW - 36, 8))
        self.bar.setStyle_(0)
        self.bar.setIndeterminate_(False)
        self.bar.setMinValue_(0)
        self.bar.setMaxValue_(100)
        self.bar.setHidden_(True)
        c.addSubview_(self.bar)
        self.tip = self._label(c, self.TIP,
                               18, 96, CW - 36, 16, size=11, secondary=True)

        # Ready check card
        y1 = y0 + 122 + 12
        c = self._card(y1, 142)
        self._label(c, "READY CHECK", 18, 12, 300, 14, size=10, weight=NSFontWeightSemibold, secondary=True)
        self.checks = {}
        rows = [("kindle", "Kindle is open", "Open Kindle", "fixKindle:"),
                ("ax", "Accessibility (turns the pages)", "Open Settings", "fixAccessibility:"),
                ("screen", "Screen Recording (reads the pages)", "Open Settings", "fixScreen:"),
                ("key", "Anthropic API key", "Add key", "fixKey:")]
        for i, (key, text, fix, action) in enumerate(rows):
            y = 34 + i * 25
            img = NSImageView.alloc().initWithFrame_(NSMakeRect(18, y + 1, 18, 18))
            c.addSubview_(img)
            lab = self._label(c, text, 44, y + 1, 330, 18, size=13)
            btn = self._button(c, fix, CW - 18 - 110, y - 1, 110, 22, action, small=True)
            self.checks[key] = (img, lab, btn, text)

        # Settings card
        y2 = y1 + 142 + 12
        c = self._card(y2, 288 + self.KO)
        self._label(c, "SETTINGS", 18, 12, 300, 14, size=10, weight=NSFontWeightSemibold, secondary=True)
        LX, FX, FW = 18, 214, CW - 214 - 18
        rows_y = [36, 70, 104, 138]
        self._label(c, "Annotate every N pages", LX, rows_y[0] + 3, 190, 18)
        self.every = self._field(c, FX, rows_y[0], 80)
        self._label(c, "Stop after this many pages", LX, rows_y[1] + 3, 190, 18)
        self.maxp = self._field(c, FX, rows_y[1], 80)
        self._label(c, "What to look for", LX, rows_y[2] + 3, 190, 18)
        self.focus = self._field(c, FX, rows_y[2], FW)
        self._label(c, "Annotation style", LX, rows_y[3] + 3, 190, 18)
        self.style = self._field(c, FX, rows_y[3], FW)
        self.hl = NSButton.alloc().initWithFrame_(NSMakeRect(LX, 174, CW - 36, 20))
        self.hl.setButtonType_(NSButtonTypeSwitch)
        self.hl.setTitle_("Highlight quotes in Kindle and add the short notes (experimental)")
        self.hl.setTarget_(self.handler)
        self.hl.setAction_(objc.selector(None, selector=b"toggleHl:", signature=b"v@:@"))
        c.addSubview_(self.hl)
        self.hl_hint = self._label(c, "Highlights every quote. If it has a short note, the note is written into Kindle too.",
                                   LX + 20, 196, CW - 56, 14, size=11, secondary=True)
        self._label(c, "Anthropic API key", LX, 207 + KO, 190, 18)
        # key entry (shown only when there is no key yet, or after clicking Change)
        self.key = self._field(c, FX, 204 + KO, FW - 100, secure=True, placeholder="Paste key (sk-ant-…)")
        self.btn_save_key = self._button(c, "Save key", CW - 18 - 92, 202 + KO, 92, 28, "saveKey:")
        self.keystate = self._label(c, "", FX, 230 + KO, FW - 70, 14, size=11, secondary=True)
        self.btn_cancel_key = self._button(c, "Cancel", CW - 18 - 60, 228 + KO, 60, 20, "cancelKey:", small=True)
        # compact row (shown once a key is saved)
        self.key_ok = self._label(c, "Saved in your Keychain ✓", FX, 207 + KO, 175, 18, color=NSColor.systemGreenColor())
        self.btn_change_key = self._button(c, "Change", FX + 180, 205 + KO, 70, 22, "changeKey:", small=True)
        self.btn_remove_key = self._button(c, "Remove", FX + 256, 205 + KO, 70, 22, "removeKey:", small=True)
        self.bottom = []
        self.bottom.append(self._button(c, "Save settings", LX, 250 + KO, 120, 28, "save:"))
        self.bottom.append(self._button(c, "Open notes file", LX + 128, 250 + KO, 130, 28, "openNotes:"))
        self.bottom.append(self._button(c, "Open log", LX + 266, 250 + KO, 90, 28, "openLog:"))
        self.saved = self._label(c, "", LX + 366, 256 + KO, 180, 16, size=11, secondary=True)
        self.bottom.append(self.saved)
        self._key_layout = None

    # --- state ---
    def _set_check(self, key, ok, bad_text=None):
        img, lab, btn, text = self.checks[key]
        name = "checkmark.circle.fill" if ok else "exclamationmark.triangle.fill"
        sym = _symbol(name)
        if sym is not None:
            img.setImage_(sym)
            img.setContentTintColor_(NSColor.systemGreenColor() if ok else NSColor.systemOrangeColor())
        lab.setStringValue_(text if ok or not bad_text else bad_text)
        btn.setHidden_(ok)

    def render(self, kind, status, detail, page, total, running, latest=""):
        self.status.setStringValue_(status)
        self.detail.setStringValue_(detail)
        ready = kindle_running() and accessibility_ok() and screen_recording_ok() and bool(get_api_key())
        if kind == "idle":
            kind = "ready" if ready else "warn"
        self.dot.color = KIND_COLORS.get(kind, KIND_COLORS["idle"])()
        self.dot.setHidden_(running)
        self.dot.setNeedsDisplay_(True)
        if running:
            self.spinner.startAnimation_(None)
        else:
            self.spinner.stopAnimation_(None)
        self.bar.setHidden_(not running)
        if running:
            self.bar.setDoubleValue_(100.0 * page / max(1, total))
        self.tip.setStringValue_(latest if (running and latest) else self.TIP)
        self.tip.setHidden_(False)
        self.btn.setTitle_("Stop" if running else "Start annotating")
        self._set_check("kindle", kindle_running(), "Kindle isn't open (open it to your book)")
        self._set_check("ax", accessibility_ok(), "Accessibility isn't granted yet")
        self._set_check("screen", screen_recording_ok(), "Screen Recording isn't granted yet")
        self._set_check("key", bool(get_api_key()), "No API key yet")
        self._layout_key()

    def _layout_key(self):
        """Show the key box only when there's no key (or Change was clicked); otherwise a compact row."""
        has_key = bool(get_api_key())
        editing = self.editing_key or not has_key
        mode = (editing, has_key)
        if mode != self._key_layout:
            self._key_layout = mode
            for w in (self.key, self.btn_save_key, self.keystate):
                w.setHidden_(not editing)
            self.btn_cancel_key.setHidden_(not (editing and has_key))
            for w in (self.key_ok, self.btn_change_key, self.btn_remove_key):
                w.setHidden_(editing)
            dy = 0 if editing else -14
            for w in self.bottom:
                f = w.frame()
                w.setFrameOrigin_((f.origin.x, (256 if w is self.saved else 250) + self.KO + dy))
            self.settings_card.setFrameSize_((self.CW, 288 + self.KO + dy))
            self.settings_card.setNeedsDisplay_(True)
        self.keystate.setStringValue_("Saved in your Keychain." if has_key else "Not set yet. Paste it above and click Save key.")

    # --- behavior ---
    def load_fields(self):
        c = self.app.cfg
        self.every.setStringValue_(str(c["every_n_pages"]))
        self.focus.setStringValue_(c["focus"])
        self.style.setStringValue_(c["style"])
        self.maxp.setStringValue_(str(c["max_pages"]))
        self.hl.setState_(1 if c.get("highlight_in_kindle") else 0)

    def apply_settings(self, quiet=False):
        c = self.app.cfg
        try:
            every = max(1, int(str(self.every.stringValue()).strip()))
            maxp = max(1, int(str(self.maxp.stringValue()).strip()))
        except ValueError:
            if not quiet:
                rumps.alert("The page-number fields must be whole numbers.")
            else:
                self.saved.setStringValue_("Page fields need whole numbers.")
                self.saved.setTextColor_(NSColor.systemRedColor())
            self.load_fields_numbers()
            return False
        c["every_n_pages"], c["max_pages"] = every, maxp
        self.every.setStringValue_(str(every))
        self.maxp.setStringValue_(str(maxp))
        c["focus"] = str(self.focus.stringValue()).strip() or DEFAULTS["focus"]
        c["style"] = str(self.style.stringValue()).strip() or DEFAULTS["style"]
        c["highlight_in_kindle"] = bool(self.hl.state())
        self.app.hl_item.state = int(c["highlight_in_kindle"])
        save_config(c)
        self.saved.setStringValue_("Saved ✓")
        self.saved.setTextColor_(NSColor.systemGreenColor())
        return True

    def load_fields_numbers(self):
        c = self.app.cfg
        self.every.setStringValue_(str(c["every_n_pages"]))
        self.maxp.setStringValue_(str(c["max_pages"]))

    def save_clicked(self):
        self.apply_settings(quiet=False)

    def save_key(self):
        k = str(self.key.stringValue()).strip()
        if k:
            try:
                set_api_key(k)
                self.key.setStringValue_("")
                self.editing_key = False     # hide the box again now that a key is saved
            except Exception as e:
                log.exception("saving key failed")
                rumps.alert("Couldn't save the key to your Keychain.", str(e)[:200])
        self.app.refresh_ui(None)

    def focus_key(self):
        """Reveal the key box (if hidden) and put the cursor in it."""
        self.editing_key = True
        self._layout_key()
        self.win.makeFirstResponder_(self.key)

    def cancel_key(self):
        self.key.setStringValue_("")
        self.editing_key = False
        self.win.makeFirstResponder_(None)
        self.app.refresh_ui(None)

    def remove_key(self):
        ok = rumps.alert("Remove your API key?", "It will be deleted from your Keychain. You can paste it again any time.",
                         ok="Remove", cancel="Cancel")
        if ok != 1:
            return
        try:
            subprocess.run(["security", "delete-generic-password", "-s", KEYCHAIN_SERVICE],
                           capture_output=True, timeout=15)
        except Exception:
            log.exception("removing key failed")
        _KEY.update(loaded=False, value=None)
        get_api_key(refresh=True)
        self.editing_key = False
        self.app.refresh_ui(None)

    def show(self):
        self.load_fields()
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        if self.win.isMiniaturized():
            self.win.deminiaturize_(None)
        self.win.makeKeyAndOrderFront_(None)


class App(rumps.App):
    def __init__(self):
        icon = resource_path("MenuBarTemplate.png")
        has_icon = os.path.exists(icon)
        super().__init__("Kindle Annotator", title=None if has_icon else "📖",
                         icon=icon if has_icon else None, template=True if has_icon else None,
                         quit_button="Quit")
        self.cfg = load_config()
        self.running = False
        self._kind, self._status, self._detail = "idle", "Ready", ""
        self._page, self._notes, self._latest, self._want_key = 0, 0, "", False
        self.stop_flag = STOP
        self.toggle = rumps.MenuItem("Start annotating", callback=self.on_toggle)
        self.status = rumps.MenuItem("Ready")
        self.menu = [
            self.toggle, self.status, None,
            rumps.MenuItem("Annotate every N pages…", callback=self.set_every),
            rumps.MenuItem("What to look for…", callback=self.set_focus),
            rumps.MenuItem("Annotation style…", callback=self.set_style),
            rumps.MenuItem("Max pages per run…", callback=self.set_max),
            rumps.MenuItem("Open notes file", callback=self.open_notes),
            rumps.MenuItem("Set API key…", callback=self.ask_api_key),
            None,
        ]
        self.hl_item = rumps.MenuItem("Highlight + notes in Kindle (experimental)", callback=self.toggle_highlight)
        self.hl_item.state = int(bool(self.cfg.get("highlight_in_kindle")))
        self.menu.insert_before("Open notes file", self.hl_item)
        self.menu.insert_before("Open notes file", rumps.MenuItem("Show window", callback=lambda _: self.win.show()))
        _APP["app"] = self
        self.win = Panel(self)
        self._was_running = False
        self.ui_timer = rumps.Timer(self.refresh_ui, 0.5)
        self.ui_timer.start()
        self._open_timer = rumps.Timer(self._first_show, 0.4)
        self._open_timer.start()
        self._install_reopen()
        self._notify_when_idle_hint()

    def _notify_when_idle_hint(self):
        n = self.cfg["output_file"]
        self._detail = (f"Notes go to {_pretty_path(n)}." if os.path.exists(n)
                        else f"No notes yet. They'll be saved to {_pretty_path(n)}.")

    def set_status(self, kind, status, detail=""):
        self._kind, self._status, self._detail = kind, status, detail

    # --- settings dialogs ---
    def _ask(self, title, msg, key, cast=str):
        w = rumps.Window(msg, title, default_text=str(self.cfg[key]), ok="Save", cancel="Cancel",
                         dimensions=(320, 80))
        r = w.run()
        if r.clicked:
            try:
                val = cast(r.text.strip())
                if cast is int and val < 1:
                    raise ValueError
                self.cfg[key] = val
                save_config(self.cfg)
                self.win.load_fields()
            except ValueError:
                rumps.alert("Please enter a valid value.")

    def set_every(self, _):
        self._ask("Frequency", "Annotate every N pages (1 = every page):", "every_n_pages", int)

    def set_focus(self, _):
        self._ask("Focus", "What should Claude look for?", "focus")

    def set_style(self, _):
        self._ask("Style", "How should annotations be written?", "style")

    def set_max(self, _):
        self._ask("Safety cap", "Stop after this many pages:", "max_pages", int)

    def _first_show(self, timer):
        timer.stop()
        self.win.show()

    def _install_reopen(self):
        """Clicking the Dock icon brings the window back."""
        try:
            @objc.typedSelector(b"Z@:@Z")
            def applicationShouldHandleReopen_hasVisibleWindows_(this, app, flag):
                _APP["app"].win.show()
                return True
            objc.classAddMethods(rumps.rumps.NSApp, [applicationShouldHandleReopen_hasVisibleWindows_])
        except Exception:
            log.exception("could not install dock-reopen handler")

    def refresh_ui(self, _):
        self.status.title = self._status
        self.toggle.title = "Stop" if self.running else "Start annotating"
        self.win.render(self._kind, self._status, self._detail, self._page,
                        self.cfg["max_pages"], self.running, self._latest)
        if self._want_key:
            self._want_key = False
            self.win.show()
            self.win.focus_key()
        if has_menu_icon(self):
            self.title = f" {self._page}/{self.cfg['max_pages']}" if self.running else None
        if self._was_running and not self.running:     # run just ended: bring the window back
            self.win.show()
            rumps.notification("Kindle Annotator", self._status, self._detail)
        self._was_running = self.running

    def toggle_highlight(self, item):
        self.cfg["highlight_in_kindle"] = not self.cfg.get("highlight_in_kindle")
        item.state = int(self.cfg["highlight_in_kindle"])
        save_config(self.cfg)
        self.win.load_fields()

    def ask_api_key(self, _):
        w = rumps.Window("Paste your Anthropic API key (stored in your macOS Keychain):",
                         "API key", default_text="", ok="Save", cancel="Cancel",
                         dimensions=(320, 24), secure=True)
        r = w.run()
        if r.clicked and r.text.strip():
            try:
                set_api_key(r.text.strip())
                rumps.notification("Kindle Annotator", "", "API key saved.")
            except Exception as e:
                log.exception("saving key failed")
                rumps.alert("Couldn't save the key to your Keychain.", str(e)[:200])

    def open_notes(self, _):
        path = self.cfg["output_file"]
        if os.path.exists(path):
            subprocess.run(["open", path])
        else:
            rumps.alert("No notes yet", "Run an annotation first. Notes will be saved to "
                        f"{_pretty_path(path)}.")

    # --- run control ---
    def on_toggle(self, _):
        if self.running:
            self.stop_flag.set()
            self.set_status("warn", "Stopping…", "Finishing the current step.")
            return
        if not self.win.apply_settings(quiet=False):
            return
        if not get_api_key():
            self.set_status("warn", "Add your API key first", "Paste it in Settings and click Save key.")
            self.win.show()
            self.win.focus_key()
            return
        if not kindle_running():
            self.set_status("warn", "Kindle isn't open",
                            "Open Kindle to the page where you want to start, then click Start.")
            self.win.show()
            return
        # The window stays open and visible. Kindle gets activated and sits in front of it, so it never
        # covers the page, and our window keeps showing live progress behind it.
        self.running = True
        self._begin_activity()
        self._page, self._notes, self._latest, self._want_key = 0, 0, "", False
        _SESSION["written"] = False
        STOP.clear()
        _expected["pos"] = mouse_pos()
        threading.Thread(target=mouse_watch, daemon=True).start()
        self.toggle.title = "Stop"
        self.set_status("running", "Starting…", "Switching to Kindle.")
        threading.Thread(target=self.run_loop, daemon=True).start()

    def _begin_activity(self):
        """Tell macOS this is user-initiated work, so App Nap doesn't throttle us while our window is behind Kindle."""
        try:
            from Foundation import NSProcessInfo
            self._activity = NSProcessInfo.processInfo().beginActivityWithOptions_reason_(
                0x00FFFFFF, "Kindle Annotator is reading a book")
        except Exception:
            log.exception("could not start App Nap activity")
            self._activity = None

    def _end_activity(self):
        act, self._activity = getattr(self, "_activity", None), None
        if act is not None:
            try:
                from Foundation import NSProcessInfo
                NSProcessInfo.processInfo().endActivity_(act)
            except Exception:
                log.exception("could not end App Nap activity")

    def _report(self, kind, status, detail="", page=None, latest=None):
        """Called from the run thread; the UI timer reads these on the main thread."""
        if page is not None:
            self._page = page
        if latest is not None:
            self._latest = latest
        self.set_status(kind, status, detail)

    def run_loop(self):
        runner = Runner(self.cfg, self._report)
        try:
            runner.run()
        finally:
            self.running = False
            self.stop_flag.set()
            self._end_activity()
            self._notes = runner.s["notes"]
            if runner.auth_failed:
                self._want_key = True           # main thread will open the key box

def has_menu_icon(app):
    return app.icon is not None


def snapshot(path, demo):
    """python kindle_annotator.py --snapshot out.png [idle|running|error|nokey|change]: render the window to a PNG."""
    from AppKit import NSBitmapImageRep
    app = App()
    if demo == "running":
        app.running = True
        app._page = 12
        app.set_status("running", "Page 12: reading with Claude…", "5 notes saved · 4 highlighted in Kindle (2 with notes) · 3m 05s")
        app._latest = "Latest: \u201cThe only way to do great work is to love what you do.\u201d"
    elif demo == "error":
        app.set_status("error", "Something went wrong", "Kindle isn't running. Open it and a book first. (0 notes saved.)")
    elif demo == "nokey":
        _KEY.update(loaded=True, value=None)
    elif demo == "change":
        app.win.focus_key()
    def shot(timer):
        timer.stop()
        app.win.win.makeKeyAndOrderFront_(None)
        app.refresh_ui(None)
        view = app.win.win.contentView()
        rep = view.bitmapImageRepForCachingDisplayInRect_(view.bounds())
        view.cacheDisplayInRect_toBitmapImageRep_(view.bounds(), rep)
        data = rep.representationUsingType_properties_(4, None)
        data.writeToFile_atomically_(path, True)
        print("snapshot written", path, "title=", repr(app.title), "icon=", app.icon, flush=True)
        os._exit(0)
    app._snap = rumps.Timer(shot, 1.5)
    app._snap.start()
    app.run()


def selftest():
    """python kindle_annotator.py --selftest : checks imports/client without GUI."""
    import Vision, Quartz  # noqa
    print("imports ok; SSL_CERT_FILE =", os.environ.get("SSL_CERT_FILE"),
          "exists:", os.path.exists(os.environ.get("SSL_CERT_FILE", "")))
    c = anthropic.Anthropic(api_key=get_api_key() or "x")
    print("client ok", type(c).__name__)
    print("accessibility:", accessibility_ok(), "| screen recording:", screen_recording_ok(),
          "| kindle frontmost:", kindle_frontmost())
    ev = Quartz.CGEventCreateKeyboardEvent(None, 0, True)     # built but never posted
    Quartz.CGEventKeyboardSetUnicodeString(ev, 1, "a")
    print("unicode typing event ok; clean_note:", repr(clean_note("  A  note\n here ")))
    try:
        png = capture_rect(0, 0, 500, 400)
        jpg, media = prepare_for_claude(png)
        s1, s2, s3 = page_signature(png), page_signature(capture_rect(0, 0, 500, 400)), page_signature(capture_rect(300, 300, 500, 400))
        print("image tools: png", len(png), "->", media, len(jpg), "| signature bytes:", len(s1),
              "| same screen -> same_page:", same_page(s1, s2), "| other region -> same_page:", same_page(s1, s3))
        print("book title:", repr(kindle_book_title()))
    except Exception as e:
        print("image tools check failed:", e)
    print("resources:", [os.path.exists(resource_path(n)) for n in ("KindleAnnotator.icns", "MenuBarTemplate.png")])
    try:
        print("kindle window:", kindle_window_rect())
    except Exception as e:
        print("window:", e)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    elif "--snapshot" in sys.argv:
        i = sys.argv.index("--snapshot")
        snapshot(sys.argv[i + 1], sys.argv[i + 2] if len(sys.argv) > i + 2 else "idle")
    else:
        App().run()
