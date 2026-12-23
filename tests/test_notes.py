"""Offline tests for marking quotes in Kindle: select -> highlight -> note, with every step verified.
A simulated Kindle replaces the screen; nothing here touches a real mouse, keyboard or screen."""
import os, sys, types, time
import tempfile
os.environ["HOME"] = tempfile.mkdtemp(); os.makedirs(os.environ["HOME"] + "/Library/Logs")
for m in ("certifi", "rumps", "anthropic"):
    mod = types.ModuleType(m); sys.modules[m] = mod
sys.modules["certifi"].where = lambda: "/dev/null"
src = open("../kindle_annotator.py", encoding="utf-8").read().split("\nimport objc\n", 1)[0]
g = {"__name__": "ka"}
exec(compile(src, "head.py", "exec"), g)
time.sleep = lambda *_: None
g["time"].sleep = lambda *_: None

BTN = {"Highlight": (500, 200), "Look Up": (560, 200), "Note": (620, 200), "Copy": (680, 200), "Pin": (740, 200)}
LOC = {"win": (0, 0, 1000, 800), "start": (100, 300), "end": (400, 300), "rects": [(100, 290, 400, 310)]}


class Kindle:
    """Simulated Kindle for Mac. `modes` switch on the ways the real one misbehaves."""
    def __init__(self, *modes):
        self.m = set(modes)
        self.sel = self.hl = self.marker = self.colors = False
        self.popup, self.editor = {}, None
        self.ev, self.drags, self.front = [], [], True
        self.note_clicked_while_highlighted = []
        self.typed, self.type_calls, self.typed_outside = [], 0, 0

    # --- what the screen shows right now
    def shot(self):
        return {"selection": self.sel, "highlighted": self.hl, "popup": dict(self.popup), "marker": self.marker}

    # --- the user's inputs
    def drag(self, x1, y1, x2, y2):
        self.drags.append((x1, y1, x2, y2)); self.ev.append(("drag",))
        if "drag_fail" in self.m or ("drag_fail_first" in self.m and len(self.drags) == 1):
            return
        self.sel = True
        self.popup = dict(BTN)
        if "no_highlight_button" in self.m and not self.hl:
            self.popup.pop("Highlight")

    def click(self, x, y):
        self.ev.append(("click", round(x), round(y)))
        for lab, pos in list(self.popup.items()):
            if (round(x), round(y)) == (round(pos[0]), round(pos[1])):
                return self._button(lab)
        if self.colors:                                # the colour row: any click on it picks yellow
            self.colors, self.hl, self.sel = False, True, False
            return
        if self.editor and (round(x), round(y)) == self.editor["close"] and "x_noop" not in self.m:
            self.editor = None; return
        if self.hl and not self.popup and not self.editor and "no_reopen_click" not in self.m:
            self.popup = {k: v for k, v in BTN.items() if k != "Highlight"}    # click on a highlight -> its popup

    def _button(self, lab):
        if lab == "Highlight":
            if "hl_noop" in self.m:
                return
            self.popup = {}
            if "colors_row" in self.m:
                self.colors = True
            else:
                self.hl, self.sel = True, False
        elif lab == "Note":
            self.note_clicked_while_highlighted.append(self.hl)
            self.popup, self.sel = {}, False
            if "editor_never" not in self.m:
                self.editor = {"text": "", "saved": False, "close": (900, 700)}

    def press(self, code):
        self.ev.append(("key", code))
        self.sel, self.popup, self.colors = False, {}, False
        if "esc_closes" in self.m and self.editor:
            self.editor = None

    def type(self, t):
        self.type_calls += 1
        if self.editor is None:
            self.typed_outside += 1; return
        if "type_lost" in self.m or ("type_lost_once" in self.m and self.type_calls == 1):
            return
        self.editor["text"] += t; self.typed.append(t)
        if "no_marker" not in self.m:
            self.marker = True
        self.editor["saved"] = "no_saved" not in self.m

    def read_editor(self, png, crop):
        if self.editor is None:
            return None
        return {"title": (500, 600), "panel": (0, 586, 1000, 800), "close": self.editor["close"],
                "text": self.editor["text"], "saved": self.editor["saved"]}


def install(k, loc=LOC):
    g.update(
        locate_quote=lambda quote: None if "gone" in k.m else dict(loc),
        capture_rect=lambda *a: k.shot(), _window_png=lambda: (k.shot(), (0, 0, 1000, 800)),
        selection_present=lambda png, base, crop, rects: png["selection"],
        highlight_present=lambda png, base, crop, rects, color="yellow": png["highlighted"],
        marker_present=lambda png, crop, rects: png["marker"],
        read_popup=lambda png, crop: dict(png["popup"]), read_editor=k.read_editor,
        popup_state=lambda client, cfg, png: ({"state": "colors", "x": .5, "y": .5} if k.colors else {"state": "none"}),
        drag_select=k.drag, click=k.click, type_text=k.type, press_key=k.press, safe_escape=lambda: k.press(53),
        kindle_frontmost=lambda: k.front, check_stop=lambda: None)
    del g["_RECENT_NOTES"][:]
    return k


def mark(*modes, note="A short sample note here.", already=False):
    k = install(Kindle(*modes))
    r = g["mark_quote"](None, {"model": "x"}, "The lighthouse keeper counted the ships each evening.", note, already)
    return r, k


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name); assert cond, name


def clicks(k):
    return [e for e in k.ev if e[0] == "click"]


# ---- 1. the happy path, in the right order
r, k = mark()
check("happy: highlight + note both confirmed", r["highlight"] and r["note"] and r["reason"] == "")
check("happy: Note clicked only AFTER the text was highlighted", k.note_clicked_while_highlighted == [True])
check("happy: highlight is still there at the end", k.hl)
check("happy: typed exactly this quote's note, once", k.typed == ["A short sample note here."])
check("happy: editor closed again", k.editor is None)

# ---- 2. failed selection (the 0:31 bug): nothing is clicked, nothing typed, nothing reported as done
r, k = mark("drag_fail")
check("failed selection: not reported as success", not r["highlight"] and not r["note"] and "selected" in r["reason"])
check("failed selection: tried twice, no blind clicks at all", len(k.drags) == 2 and clicks(k) == [])
check("failed selection: nothing typed anywhere", k.type_calls == 0)
r, k = mark("drag_fail", note="")
check("failed selection (highlight only): no clicks, not counted", not r["highlight"] and clicks(k) == [])

# ---- 3. first drag fails, retry with adjusted coordinates works
r, k = mark("drag_fail_first")
check("retry after a failed selection succeeds", r["highlight"] and r["note"] and len(k.drags) == 2)
check("retry nudges the drag coordinates", k.drags[0][0] != k.drags[1][0] and k.drags[1][0] == k.drags[0][0] - 3)

# ---- 4. quote moved off the page
r, k = mark("gone")
check("quote gone: reason says so, no input at all", r["reason"].startswith("quote no longer") and k.ev == [])

# ---- 5. Note-without-highlight (the 0:04 bug)
r, k = mark("hl_noop")
check("highlight click that does nothing -> no Note click, no typing, failed", not r["highlight"] and not r["note"]
      and k.note_clicked_while_highlighted == [] and k.type_calls == 0 and "highlight" in r["reason"])
r, k = mark("no_highlight_button")
check("popup without a Highlight button -> no Note click on plain text", not r["highlight"] and k.note_clicked_while_highlighted == [] and k.type_calls == 0)

# ---- 6. Kindle's colour row after Highlight
r, k = mark("colors_row")
check("colour-row flow still ends highlighted then noted", r["highlight"] and r["note"] and k.note_clicked_while_highlighted == [True])

# ---- 7. getting the popup back on the highlighted text
r, k = mark("no_reopen_click")
check("if clicking the highlight shows no popup, re-selecting it does", r["highlight"] and r["note"] and len(k.drags) == 2)
k = install(Kindle("no_reopen_click"))
orig = k.drag
def drag_once(*a):
    orig(*a)
    if len(k.drags) >= 2:
        k.sel, k.popup = False, {}
k.drag = drag_once; g["drag_select"] = k.drag
r = g["mark_quote"](None, {"model": "x"}, "The lighthouse keeper counted the ships each evening.", "A note.", False)
check("popup never returns -> highlight kept, note failed, nothing typed", r["highlight"] and not r["note"] and k.type_calls == 0 and "Note button" in r["reason"])

# ---- 8. editor problems
r, k = mark("editor_never")
check("Note click opens no editor -> nothing typed, note failed", r["highlight"] and not r["note"] and k.type_calls == 0)
r, k = mark("type_lost_once")
check("typing that doesn't land is retried once and then verified", r["note"] and k.type_calls == 2)
r, k = mark("type_lost")
check("typing that never shows -> not success", not r["note"] and "typed text" in r["reason"] and k.editor is None)
r, k = mark("no_saved")
check("no 'Saved' flash but the note icon appeared -> success", r["note"])
r, k = mark("no_saved", "no_marker")
check("neither Saved nor note icon -> NOT reported as added", not r["note"] and "confirm" in r["reason"] and r["highlight"])
r, k = mark("x_noop", "esc_closes")
check("x button ignored -> Escape closes it, still success", r["note"] and k.editor is None and ("key", 53) in k.ev)
k = install(Kindle("x_noop"))
r = g["mark_quote"](None, {"model": "x"}, "The lighthouse keeper counted the ships each evening.", "A note.", False)
check("editor that can't be closed is fatal", r["fatal"] and not r["note"] and k.editor is not None)

# ---- 9. no note wanted / already highlighted
r, k = mark(note="")
check("highlight only: no Note click, no typing", r["highlight"] and not r["note"] and k.note_clicked_while_highlighted == [] and k.type_calls == 0)

# ---- 10. each quote gets its own note, never a stale one
k = install(Kindle())
seen_notes = []
real_type = k.type
def spy(t):
    seen_notes.append((g["_QUOTE"][0], t)); real_type(t)
g["_QUOTE"] = [""]
g["type_text"] = spy
orig_mark = g["mark_quote"]
def tracking(client, cfg, quote, note, already=False):
    g["_QUOTE"][0] = quote
    k.hl = k.sel = k.marker = False; k.popup, k.editor = {}, None      # a fresh, plain page for each quote
    return orig_mark(client, cfg, quote, note, already)
g["mark_quote"] = tracking
res = {"annotations": [{"quote": "Quote number one here", "note": "First note."},
                       {"quote": "Quote number two here", "note": "Second note, different."},
                       {"quote": "Quote number three here", "note": "Second note, different."},
                       {"quote": "Quote number four here", "note": ""}]}
ks = {"hl_fail": 0, "note_fail": 0}
out = g["mark_quotes"](None, {"model": "x"}, res, ks)
check("each quote typed its own note", seen_notes == [("Quote number one here", "First note."), ("Quote number two here", "Second note, different.")])
check("an identical repeated note is not typed twice; its quote is still highlighted", out["highlights"] == 4 and out["notes"] == 2 and out["failed"] == 0)
g["mark_quote"] = orig_mark

# ---- 11. mark_quotes policies
def with_results(seq, annotations, notes_ok=True, ks=None):
    it = iter(seq); calls = []
    g["mark_quote"] = lambda c, cf, quote, note, already=False: (calls.append((quote, note)), dict(next(it)))[1]
    ks = ks or {"hl_fail": 0, "note_fail": 0}
    return g["mark_quotes"](None, {}, {"annotations": annotations}, ks, notes_ok), calls, ks
OK = {"highlight": True, "note": True, "reason": "", "fatal": False}
HLONLY = {"highlight": True, "note": False, "reason": "", "fatal": False}
NOSEL = {"highlight": False, "note": False, "reason": "the text didn't get selected", "fatal": False}
NONOTE = {"highlight": True, "note": False, "reason": "couldn't confirm Kindle saved the note", "fatal": False}
GONE = {"highlight": False, "note": False, "reason": "quote no longer found on screen", "fatal": False}
A = lambda n, note="n", **kw: dict(quote=f"quote {n} long enough", note=note, **kw)
out, calls, ks = with_results([OK, NOSEL, OK], [A(1), A(2), A(3, "m")])
check("a failed quote is skipped and counted; others continue", out["highlights"] == 2 and out["notes"] == 2 and out["failed"] == 1 and not out["hl_problem"])
out, calls, ks = with_results([NOSEL] * 5, [A(i) for i in range(5)])
check("3 failed selections in a row turn Kindle marking off", out["hl_problem"] and len(calls) == 3)
out, calls, ks = with_results([GONE] * 3, [A(i) for i in range(3)])
check("quotes that moved off the page aren't Kindle failures", out["failed"] == 0 and not out["hl_problem"] and len(calls) == 3)
out, calls, ks = with_results([NONOTE, NONOTE, OK], [A(1), A(2, "x2"), A(3, "x3")])
check("2 note failures turn off notes only; later quotes are highlight-only", out["note_problem"] and not out["hl_problem"] and calls[2][1] == "")
out, calls, ks = with_results([OK, OK], [A(1, "a", already_highlighted=True), A(2, "b")])
check("already-highlighted quotes are not touched", len(calls) == 1 and calls[0][0] == "quote 2 long enough")
out, calls, ks = with_results([HLONLY, HLONLY], [A(1, ""), A(2, "")], notes_ok=False)
check("notes_ok False -> empty note passed through", all(c[1] == "" for c in calls) and out["highlights"] == 2)
out, calls, ks = with_results([dict(NOSEL, fatal=True, reason="couldn't close Kindle's note editor")] + [OK] * 3, [A(i) for i in range(4)])
check("fatal problem stops at once", out["hl_problem"] == "couldn't close Kindle's note editor" and len(calls) == 1)

# ---- 12. focus loss / stop
k = install(Kindle()); k.front = False
try:
    g["mark_quote"] = orig_mark; g["mark_quote"](None, {}, "The lighthouse keeper counted the ships each evening.", "n", False); ok = False
except g["FocusLost"]:
    ok = True
check("Kindle losing focus stops marking before any input", ok and k.ev == [])
k = install(Kindle())
def stopper(*a): raise g["Stopped"]()
g["mark_quote"] = stopper; k.ev.clear()
try: g["mark_quotes"](None, {}, {"annotations": [A(1)]}, {"hl_fail": 0, "note_fail": 0}); ok = False
except g["Stopped"]: ok = True
check("Stop propagates and Escape tidies up", ok and ("key", 53) in k.ev)
g["mark_quote"] = orig_mark

# ---- 13. the pure checks
chk = lambda f, *c: f(*c)
check("selection colour from Kindle's real screen counts as selection", g["_px_is_select"](187, 201, 248) and not g["_px_is_select"](255, 255, 255) and not g["_px_is_select"](20, 20, 20))
check("Kindle yellow counts as highlight, plain page and selection don't", g["_px_is_yellow"](255, 236, 128) and not g["_px_is_yellow"](255, 255, 255) and not g["_px_is_yellow"](187, 201, 248))
check("note icon blue is a marker; selection blue and black text are not", g["_px_is_marker"](30, 110, 200) and not g["_px_is_marker"](187, 201, 248) and not g["_px_is_marker"](0, 0, 0))
check("note text matching tolerates OCR noise, rejects other text", g["note_text_matches"]("A short sample note here.", "A short sample note here.")
      and g["note_text_matches"]("NOTE Saved A short sample note here.", "A short sample note here.")
      and not g["note_text_matches"]("something else entirely", "A short sample note here.") and not g["note_text_matches"]("", "x"))
crop, rects = g["crop_for"](LOC)
check("crop covers the quote with room for the popup; rects are crop-relative",
      crop[1] <= 290 - 100 and crop[1] + crop[3] >= 310 and rects[0][0] == 100 - crop[0] and rects[0][1] == 290 - crop[1])
print("ALL OK")
