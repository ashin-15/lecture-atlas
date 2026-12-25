"""The real app, launched as separate processes on one disposable library.

Intent: "Launching the app again brings the open window forward instead of starting a second copy on the same
library, and a restart opens the last lecture read at its playback position instead of the oldest lecture."
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Not the oldest sample, which is what the app opens when it has nothing to resume.
TITLE = json.loads((ROOT / "lecture_atlas/samples/math.json").read_text())["title"]

# Runs the app's own main(). The script argument is polled in the page until it answers; "close" then closes the
# window once the page's last report has reached the host, "stay" leaves it open until the test stops it.
DRIVER = """
import sys
from lecture_atlas import __main__ as app

then, script = sys.argv[1:]
real_init = app.Desktop.__init__


def init(self, *args):
    real_init(self, *args)
    present = self.window.present
    self.window.present = lambda: (print("raised", flush=True), present())
    answered = []

    def done(view, result, _data):
        try:
            text = view.evaluate_javascript_finish(result).to_string()
        except Exception:  # the page is still loading
            return
        if text and not answered:
            answered.append(text)
            print(text, flush=True)

    def poll():
        if not answered:
            self.view.evaluate_javascript(script, -1, None, None, None, done, None)
        elif then == "close" and self.reading and self.reading[1] == 13:
            self.window.destroy()
            return False
        return True

    app.GLib.timeout_add(200, poll)
    app.GLib.timeout_add_seconds(60, lambda: sys.exit(app.Gtk.main_quit()))


app.Desktop.__init__ = init
app.main()
"""

# The second seek is too small to be written at once, so only closing the window can save it.
READ_TO_13 = """(() => {
  const lecture = chapters.find(c => c.title === %s);
  if (!lecture || !chapter) return '';
  if (chapter.id !== lecture.id) { window.opening ||= openChapter(lecture.id); return ''; }
  if (audio.readyState === 0) return '';
  seekTo(11);
  seekTo(13);
  return 'read';
})()""" % json.dumps(TITLE)

SHOWN = """(() => chapter && audio.readyState > 0 && pendingSeek == null && !audio.seeking
  ? JSON.stringify([chapter.title, Math.floor(audio.currentTime)]) : '')()"""


@unittest.skipUnless(
    os.environ.get("DISPLAY") and os.environ.get("DBUS_SESSION_BUS_ADDRESS"), "needs a display and a session bus"
)
class OneWindowOnTheLastLectureRead(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.env = {
            **os.environ,
            "XDG_DATA_HOME": temp.name,
            "PYTHONPATH": os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")])),
        }

    def app(self, then, script):
        process = subprocess.Popen(
            [sys.executable, "-c", DRIVER, then, script], env=self.env, stdout=subprocess.PIPE, text=True
        )
        self.addCleanup(process.communicate)
        self.addCleanup(process.kill)
        return process

    def test_a_restart_opens_the_last_lecture_read_where_playback_was(self):
        first = self.app("close", READ_TO_13)
        self.assertEqual(first.communicate(timeout=90)[0], "read\n")

        second = self.app("stay", SHOWN)
        self.assertEqual(json.loads(second.stdout.readline()), [TITLE, 13])

    def test_launching_again_raises_the_open_window_and_starts_no_second_copy(self):
        first = self.app("stay", SHOWN)
        first.stdout.readline()  # its window is up

        again = subprocess.run([sys.executable, "-m", "lecture_atlas"], env=self.env, timeout=30)

        self.assertEqual(again.returncode, 0)
        self.assertEqual(first.stdout.readline(), "raised\n")
        self.assertIsNone(first.poll())


if __name__ == "__main__":
    unittest.main()
