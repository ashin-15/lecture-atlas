"""Use an installed copy the way a student does, in two separate processes: import and replay, then reopen.

Usage: installed_use.py TREE first|again  (HOME and XDG_* must already be disposable.) The code under
test is TREE, not this checkout. Only loopback is used and no model is touched.
"""

import sys
import urllib.request
from pathlib import Path

tree = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(tree))

from gi.repository import GLib, Gst  # noqa: E402

from lecture_atlas import __main__ as app  # noqa: E402
from lecture_atlas.library import SAMPLES, Library  # noqa: E402

assert Path(app.__file__).resolve().is_relative_to(tree), "imported code is not from the installed tree"
library = Library(Path(GLib.get_user_data_dir()) / "lecture-atlas")
NOTE = "Tariffs shape the freight corridors discussed today.\nBring the canal ledger to the next class."


def check(condition, message):
    print(("ok   " if condition else "FAIL ") + message, flush=True)
    if not condition:
        sys.exit(1)


def titles():
    return [row["title"] for row in library.catalog()]


if sys.argv[2] == "first":
    note = Path(GLib.get_user_cache_dir()) / "note.txt"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(NOTE)
    lecture = library.import_file(note, "History", "Imported notes", "2026-01-02", speech=None)
    check("Imported notes" in titles(), "text import added a chapter")
    check(len(library.passages(lecture)) == 2, "each line became a passage")
    check(bool(library.search("canal ledger")), "search finds the imported words")

    sample = next(row for row in library.catalog() if row.get("sample"))
    passage = library.passages(sample["id"])[1]
    with app.serve(library) as url:
        request = urllib.request.Request(f"{url}audio/{sample['id']}", headers={"Range": "bytes=0-1023"})
        with urllib.request.urlopen(request) as reply:
            check(reply.status == 206 and len(reply.read()) == 1024, "replay serves the recording by byte range")
    Gst.init(None)
    pipeline = Gst.parse_launch(f'filesrc location="{library.audio(sample["id"])}" ! wavparse ! audioconvert '
                                "! audioresample ! fakesink sync=false")
    pipeline.set_state(Gst.State.PLAYING)
    message = pipeline.get_bus().timed_pop_filtered(30 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
    pipeline.set_state(Gst.State.NULL)
    check(bool(message) and message.type == Gst.MessageType.EOS, f"recording plays to its end (passage at {passage['start']}s)")
else:
    check("Imported notes" in titles(), "reopened library still lists the imported chapter")
    check(bool(library.search("canal ledger")), "reopened library still finds the imported words")
    check(len([t for t in titles() if t != "Imported notes"]) >= 2, "bundled lectures are still present")
