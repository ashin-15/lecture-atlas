"""Launch the real desktop window from a given tree and wait until it shows the sample lectures.

Usage: smoke_launch.py TREE VERSION  (XDG_DATA_HOME must already point at a disposable folder.)
"""

import sys
from pathlib import Path

tree, version = Path(sys.argv[1]).resolve(), sys.argv[2]
sys.path.insert(0, str(tree))

from lecture_atlas import __main__ as app  # noqa: E402
from lecture_atlas import __version__  # noqa: E402

assert Path(app.__file__).resolve().is_relative_to(tree), "imported code is not from the given tree"
assert __version__ == version, f"tree reports {__version__}, expected {version}"

PROBE = "document.getElementById('chapters').innerText + '|' + document.getElementById('search').disabled"
state = {"ticks": 0, "ok": False}


def finish(desktop):
    desktop.window.destroy()


def poll(desktop):
    state["ticks"] += 1
    if state["ticks"] > 160:
        print("FAIL the window did not show the sample lectures in 40 seconds")
        finish(desktop)
        return False

    def done(view, result, _data):
        try:
            text = view.run_javascript_finish(result).get_js_value().to_string()
        except Exception:  # the page is still loading
            return
        if "Lecture 4" in text and text.endswith("|false") and not state["ok"]:
            state["ok"] = True
            print("ok   window loaded the bundled lectures from", tree)
            finish(desktop)

    desktop.view.run_javascript(PROBE, None, done, None)
    return not state["ok"]


def main():
    library = app.Library(Path(app.GLib.get_user_data_dir()) / "lecture-atlas")
    with app.serve(library) as url:
        desktop = app.Desktop(library, url)
        app.GLib.timeout_add(250, poll, desktop)
        app.Gtk.main()
    return 0 if state["ok"] else 1


sys.exit(main())
