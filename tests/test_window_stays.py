"""Static checks: starting a run must never minimize/hide the window or steal focus from Kindle."""
import os, re
here = os.path.dirname(os.path.abspath(__file__))
src = open(next(p for p in (os.path.join(here, "..", "kindle_annotator.py"), os.path.join(here, "..", "..", "new", "kindle_annotator.py")) if os.path.exists(p)), encoding="utf-8").read()
def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name); assert cond, name
body = src[src.index("    def on_toggle(self, _):"):src.index("    def _begin_activity")]
check("on_toggle never minimizes / hides the window", not re.search(r"miniaturiz|orderOut|\.hide\(|hide_|setIsVisible|performMiniaturize", body))
run_part = src[src.index("    def run_loop(self):"):src.index("def has_menu_icon")]
check("run loop never shows/activates our window (would steal focus from Kindle)", ".show()" not in run_part and "activateIgnoringOtherApps" not in run_part)
check("nothing in the app calls miniaturize (only the user's own yellow button can)", not re.search(r"\.(miniaturize_|performMiniaturize_)\(", src))
check("window level is normal (never floats over the Kindle page)", "setLevel_" not in src and "NSFloatingWindowLevel" not in src)
check("App Nap is held off during a run", "beginActivityWithOptions_reason_" in src and "endActivity_" in src)
print("ALL OK")
