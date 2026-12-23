"""Offline tests for the reading run (page turns, end of book, error recovery, Kindle steps) with a simulated book."""
import os, sys, types, tempfile
os.environ["HOME"] = tempfile.mkdtemp(); os.makedirs(os.environ["HOME"] + "/Library/Logs")
for m in ("certifi", "rumps", "anthropic"):
    sys.modules[m] = types.ModuleType(m)
sys.modules["certifi"].where = lambda: "/dev/null"
class AuthErr(Exception): pass
sys.modules["anthropic"].AuthenticationError = AuthErr
sys.modules["anthropic"].Anthropic = lambda **k: object()
here = os.path.dirname(os.path.abspath(__file__))
cand = [os.path.join(here, "..", "kindle_annotator.py"), os.path.join(here, "..", "..", "new", "kindle_annotator.py")]
src = open(next(p for p in cand if os.path.exists(p)), encoding="utf-8").read().split("\nimport objc\n", 1)[0]
g = {"__name__": "ka"}
exec(compile(src, "ka", "exec"), g)

class Clock: t = 1000.0
def fake_nap(s):
    if g["STOP"].is_set(): raise g["Stopped"]()
    Clock.t += s
g["nap"] = fake_nap; g["_now"] = lambda: Clock.t

class Book:
    def __init__(self, n, drop=None, anim=False, stuck_at=None):
        self.page, self.n, self.drop, self.dropped, self.anim, self.anim_left, self.stuck_at = 1, n, drop, False, anim, 0, stuck_at
        self.visited, self.turns = [1], 0
    def capture(self):
        if self.anim_left > 0:
            self.anim_left -= 1; return b"animating-%d" % self.anim_left
        return b"page-%d" % self.page
    def turn(self):
        self.turns += 1
        if self.page >= self.n or self.page == self.stuck_at: return
        if self.drop == self.page and not self.dropped: self.dropped = True; return
        self.page += 1; self.visited.append(self.page)
        if self.anim: self.anim_left = 2

def setup(book, cfg_over=None, ask=None, front=lambda: True):
    out = os.path.join(tempfile.mkdtemp(), "notes.md")
    cfg = dict(g["DEFAULTS"], output_file=out, every_n_pages=2, max_pages=50, model="m", highlight_in_kindle=False)
    cfg.update(cfg_over or {})
    reports, calls = [], {"ask": [], "marks": [], "front": front}
    g.update(capture_page=book.capture, turn_page=book.turn, page_signature=lambda p: str(p), kindle_frontmost=lambda: calls["front"](),
             accessibility_ok=lambda: True, activate_kindle=lambda: None, kindle_book_title=lambda: "Test Book",
             prepare_for_claude=lambda p: (p, "image/png"), start_caffeinate=lambda: None, get_api_key=lambda refresh=False: "k",
             open_settings=lambda w: None, safe_escape=lambda: None, reading_position=lambda png: {})
    g["STOP"].clear(); g["_SESSION"]["written"] = False
    def default_ask(client, cfg_, img, page, title="", recent=None):
        calls["ask"].append(page)
        return {"chapter": "Ch", "annotations": [{"quote": f"This is the important sentence number {page}.", "note": f"note {page}" if page % 4 == 1 else ""}]}
    g["ask_claude"] = ask(calls) if ask else default_ask
    def fake_mark(c, cf, res, kstate, notes_ok=True):
        qs = [a["quote"] for a in res["annotations"]]
        calls["marks"].append((qs, notes_ok))
        nn = sum(1 for a in res["annotations"] if a.get("note")) if notes_ok else 0
        return {"highlights": len(qs), "notes": nn, "failed": 0, "hl_problem": "", "note_problem": ""}
    g["mark_quotes"] = fake_mark
    r = g["Runner"](cfg, lambda kind, status, detail="", page=None, latest=None: reports.append((kind, status, detail, page, latest)))
    return r, reports, calls, out

def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name); assert cond, name

# 1. whole book, ends cleanly
b = Book(10); r, rep, calls, out = setup(b); r.run()
check("end of book detected", rep[-1][0] == "done" and "end of book" in rep[-1][1])
check("every page visited exactly once, in order", b.visited == list(range(1, 11)))
check("annotated every 2nd page", calls["ask"] == [1, 3, 5, 7, 9])
md = open(out, encoding="utf-8").read()
check("markdown has session heading with title and notes", "### Session" in md and "Test Book" in md and "> This is the important sentence number 5." in md)
check("empty notes write no bullet; real notes do", "- note 1" in md and "- note 3" not in md)
check("summary counts", "5 notes saved" in rep[-1][2])

# 2. dropped key press is recovered without skipping a page
b = Book(8, drop=3); r, rep, calls, out = setup(b); r.run()
check("dropped key press retried; no skipped/duplicate page", b.visited == list(range(1, 9)))
check("retry press was needed", b.turns > len(b.visited) - 1 + 1)

# 3. page-turn animation: settles before reading
seen_pngs = []
b = Book(4, anim=True)
r, rep, calls, out = setup(b, ask=lambda calls: (lambda client, cfg, img, page, title="", recent=None: (seen_pngs.append(img[0]), {"annotations": []})[1]))
r.run()
check("never reads a half-animated page", all(not p.startswith(b"animating") for p in seen_pngs) and len(seen_pngs) >= 2)

# 4. max pages
b = Book(100); r, rep, calls, out = setup(b, {"max_pages": 6}); r.run()
check("page limit -> All done", rep[-1][1] == "All done" and b.visited == list(range(1, 7)))

# 5. Claude errors: one failure is skipped, run continues
def flaky(calls):
    def f(client, cfg, img, page, title="", recent=None):
        calls["ask"].append(page)
        if len(calls["ask"]) == 2: raise ConnectionError("network down")
        return {"annotations": [{"quote": f"A reasonable quote on page {page}", "note": ""}]}
    return f
b = Book(10); r, rep, calls, out = setup(b, ask=flaky); r.run()
check("one failed Claude call is skipped, run continues to the end", rep[-1][1].startswith("Finished") and any(x[0] == "warn" and "didn't answer" in x[1] for x in rep))
# three in a row stops
def dead(calls):
    def f(*a, **k): raise ConnectionError("offline")
    return f
b = Book(20); r, rep, calls, out = setup(b, ask=dead); r.run()
check("3 failures in a row -> clear error", rep[-1][0] == "error" and "isn't answering" in rep[-1][2])
# bad API key
def auth(calls):
    def f(*a, **k): raise AuthErr("401")
    return f
b = Book(20); r, rep, calls, out = setup(b, ask=auth); r.run()
check("bad API key -> immediate error + flag to open key box", rep[-1][0] == "error" and "API key" in rep[-1][2] and r.auth_failed and b.page == 1)

# 6. stop
b = Book(30); r, rep, calls, out = setup(b)
orig = g["turn_page"]; n = {"c": 0}
def stop_after_3():
    n["c"] += 1; b.turn()
    if n["c"] == 3: g["STOP"].set()
g["turn_page"] = stop_after_3; r.run()
check("stop request -> Stopped", rep[-1][1] == "Stopped" and rep[-1][0] == "warn")
# 7. focus lost
b = Book(30); fr = {"n": 0}
def front(): fr["n"] += 1; return fr["n"] < 6
r, rep, calls, out = setup(b, front=front); r.run()
check("focus lost -> Stopped: Kindle lost focus", rep[-1][1] == "Stopped: Kindle lost focus")
# 8. page never changes
b = Book(10, stuck_at=1); r, rep, calls, out = setup(b); r.run()
check("stuck page -> end of book after ONE press + ONE retry, after long quiet waits", rep[-1][1].startswith("Finished") and b.turns == 2)


# 8b. Kindle lags: the page shows up only after 9 s. Exactly ONE press per page, never a pile of queued presses
class LagBook(Book):
    def __init__(self, n, lag):
        super().__init__(n); self.lag, self.pending = lag, []
    def turn(self):
        self.turns += 1; self.pending.append(Clock.t + self.lag)
    def capture(self):
        while self.pending and Clock.t >= self.pending[0]:
            self.pending.pop(0)
            if self.page < self.n: self.page += 1; self.visited.append(self.page)
        return b"page-%d" % self.page
b = LagBook(6, lag=9.0); r, rep, calls, out = setup(b); r.run()
check("slow Kindle (9 s per turn): one press per page, no skipped pages", b.visited == list(range(1, 7)) and b.turns == 5 + 2)
b = LagBook(5, lag=15.0); r, rep, calls, out = setup(b); r.run()
check("very slow Kindle (15 s): still exactly one press per page", b.visited == list(range(1, 6)) and b.turns == 4 + 2)
check("turns are counted", r.s["turns"] == b.turns)

# 8c. a jump is noticed and logged (footer page numbers)
b = Book(8); r, rep, calls, out = setup(b)
fp = lambda png: {"page": int(png.split(b"-")[1]) * 2, "text": "Page %d of 440" % (int(png.split(b"-")[1]) * 2)} if png.startswith(b"page-") else {}
g["reading_position"] = fp
r.check_jump({"page": 10}, {"page": 12}); r.check_jump({"page": 12}, {"page": 14}); r.check_jump({"page": 14}, {"page": 16})
check("normal steps are not jumps", r.s["jumps"] == 0 and r.warn == "")
r.check_jump({"page": 16}, {"page": 24})
check("a +8 turn after +2 steps is flagged as a jump", r.s["jumps"] == 1 and "jumped from page 16 to 24" in r.warn)
g["reading_position"] = lambda png: {}
pp = g["parse_position"]
check("footer parsing", pp("Page 163 of 440 | 37%")["page"] == 163 and pp("Page 163 of 440 | 37%")["total"] == 440 and pp("Page 163 of 440 | 37%")["pct"] == 37
      and pp("Location 1234 of 9000")["loc"] == 1234 and pp("nothing here")["page"] is None)
check("other_page tolerates a toolbar fading in but sees a new page", not g["other_page"](bytes([10] * 100), bytes([10] * 95 + [90] * 5)) and g["other_page"](bytes([10] * 100), bytes([90] * 100)))

# 8d. page moved while Claude was reading -> don't mark it, re-baseline
b = Book(4); r, rep, calls, out = setup(b, {"highlight_in_kindle": True, "every_n_pages": 1}, ask=lambda calls: (lambda client, cfg, img, page, title="", recent=None: (calls["ask"].append(page), {"annotations": [{"quote": "A reasonably long quote here", "note": ""}]})[1]))
orig_cap = g["capture_page"]; first = {"done": False}
def moving_capture():
    if calls["ask"] and not first["done"]:
        first["done"] = True; b.page += 1; b.visited.append(b.page)      # Kindle turned on its own while Claude read page 1
    return orig_cap()
g["capture_page"] = moving_capture
r.run(); g["capture_page"] = orig_cap
check("page that moved under us is not marked", calls["marks"] == [] or calls["marks"][0][0] != ["A reasonably long quote here"] or len(calls["marks"]) < len(calls["ask"]))

# 9. highlight mode: notes always written for quotes with notes; plain highlights for the rest
def mixed(calls):
    def f(client, cfg, img, page, title="", recent=None):
        calls["ask"].append(page)
        return {"annotations": [{"quote": f"Quote with a note on page {page}", "note": "Short note."},
                                {"quote": f"Plain highlight only on page {page}", "note": ""}]}
    return f
b = Book(4); r, rep, calls, out = setup(b, {"highlight_in_kindle": True}, ask=mixed); r.run()
check("highlight mode marks every quote of the page in one go, notes allowed", calls["marks"][0] == (["Quote with a note on page 1", "Plain highlight only on page 1"], True))
check("summary mentions Kindle notes", "Kindle notes" in rep[-1][2])
b = Book(4); r, rep, calls, out = setup(b, {"highlight_in_kindle": False}, ask=mixed); r.run()
check("highlight mode off -> nothing touches Kindle", calls["marks"] == [])
# note problem -> notes off, highlights continue
b = Book(8); r, rep, calls, out = setup(b, {"highlight_in_kindle": True, "every_n_pages": 1}, ask=mixed)
cnt = {"n": 0}
def note_trouble(c, cf, res, kstate, notes_ok=True):
    cnt["n"] += 1; calls["marks"].append((len(res["annotations"]), notes_ok))
    return {"highlights": 2, "notes": 0, "failed": 1, "hl_problem": "", "note_problem": "couldn't confirm Kindle saved the note" if notes_ok else ""}
g["mark_quotes"] = note_trouble; r.run()
check("Kindle notes disabled after a note problem, highlights go on", "turned off" in rep[-1][2] and cnt["n"] > 1 and calls["marks"][0][1] is True and all(m[1] is False for m in calls["marks"][1:]))
check("skipped count shows in the summary", "skipped" in rep[-1][2])
# highlight problem -> Kindle step off for the rest of the run
b = Book(8); r, rep, calls, out = setup(b, {"highlight_in_kindle": True, "every_n_pages": 1}, ask=mixed)
cnt = {"n": 0}
def hl_trouble(c, cf, res, kstate, notes_ok=True):
    cnt["n"] += 1
    return {"highlights": 0, "notes": 0, "failed": 3, "hl_problem": "the text didn't get selected", "note_problem": ""}
g["mark_quotes"] = hl_trouble; r.run()
check("highlight problem -> Kindle step off, run finishes", cnt["n"] == 1 and rep[-1][1].startswith("Finished") and "Highlighting in Kindle was turned off" in rep[-1][2])
# generic exception in the Kindle step never kills the run
b = Book(6); r, rep, calls, out = setup(b, {"highlight_in_kindle": True, "every_n_pages": 1}, ask=mixed)
def boom(*a, **k): raise OSError("screencapture failed")
g["mark_quotes"] = boom; r.run()
check("Kindle crash -> Kindle step disabled, run goes on to the end", rep[-1][1].startswith("Finished") and "Highlighting in Kindle was turned off" in rep[-1][2])
# focus lost inside kindle step stops cleanly
b = Book(6); r, rep, calls, out = setup(b, {"highlight_in_kindle": True, "every_n_pages": 1}, ask=mixed)
def lost(*a, **k): raise g["FocusLost"]("Kindle lost focus while marking a quote")
g["mark_quotes"] = lost; r.run()
check("focus lost inside Kindle step -> clean stop", rep[-1][1] == "Stopped: Kindle lost focus")

# 10. helpers
ns = g["normalize_result"]; cfg = dict(g["DEFAULTS"], max_per_page=2)
seen = set()
res = ns({"annotations": [{"quote": "Short"}, {"quote": "A long enough quote number one", "note": "  hi\n there "},
                          {"quote": "a long enough QUOTE number one!", "note": "dup"}, {"quote": "Another long enough quote", "note": ""},
                          {"quote": "Third long enough quote here", "note": ""}, "junk", None]}, seen, cfg)
check("normalize: drops short, duplicate, junk; caps; tidies notes", [a["quote"] for a in res["annotations"]] == ["A long enough quote number one", "Another long enough quote"] and res["annotations"][0]["note"] == "hi there")
check("normalize: survives garbage", ns("nonsense", set(), cfg)["annotations"] == [] and ns({"annotations": "x"}, set(), cfg)["annotations"] == [])
p = g["build_prompt"](dict(g["DEFAULTS"], focus="FOCUSX", style="STYLEY"), 7, "My Book", ["old idea"])
check("prompt includes focus, style, title, page, recent", all(x in p for x in ("FOCUSX", "STYLEY", "My Book", "page 7", "old idea", "ONLY JSON")))
fq = g["find_quote"]
lines = [("It was the best of times, it was the worst of times, it was the age of wisdom,", None), ("it was the age of foolishness, it was the epoch of belief", None)]
check("find_quote exact", fq(lines, "it was the worst of times, it was the age of wisdom") is not None)
lines2 = [("It was the best of times, it was the wrst of tirnes, it was the age of wisdom,", None), ("it was the age of foolishness, it was the epoch of belief", None)]
hit = fq(lines2, "It was the best of times, it was the worst of times, it was the age of wisdom, it was the age of foolishness")
check("find_quote tolerates OCR errors mid-quote", hit is not None and hit[0][0] == 0 and hit[1][0] == 1)
check("find_quote rejects unrelated text", fq(lines, "completely different sentence about quantum chromodynamics and tea") is None)
sp = g["same_page"]
check("same_page: identical / tiny noise same; real change differs", sp(bytes([10] * 100), bytes([12] * 100)) and not sp(bytes([10] * 100), bytes([10] * 99 + [90])) and sp("a", "a") and not sp("a", "b") and not sp(None, b"x"))
check("fmt elapsed", g["_fmt_elapsed"](5) == "5s" and g["_fmt_elapsed"](125) == "2m 05s")
print("ALL OK")
