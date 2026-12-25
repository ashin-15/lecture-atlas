"""Importing a long recording: windowed transcription, percentage, cancel and the close question.

Intent (the approved long-lectures improvement): a recording is transcribed in windows that drop each
one's last segment and resume where the last kept one ended, so times stay ordered across a window
edge; the import shows a percentage; cancelling it from the notice leaves no lecture and no WAV; and
closing the app during an import asks first.

The speech model is the offline stand-in; FFmpeg, the worker process, the window and its page are real.
"""

import json
import os
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk  # noqa: E402

from lecture_atlas import asr  # noqa: E402
from lecture_atlas.__main__ import Desktop, ImportJob  # noqa: E402
from lecture_atlas.library import SAMPLES, Library  # noqa: E402
from lecture_atlas.models import Passage  # noqa: E402
from lecture_atlas.server import serve  # noqa: E402

STANDIN = str(Path(__file__).parent / "standin")


class WindowTest(unittest.TestCase):
    def test_times_and_words_stay_in_order_across_window_edges(self):
        cues = json.loads((SAMPLES / "history.json").read_text())["passages"]
        with TemporaryDirectory() as folder:
            model = Path(folder) / "base.en"
            model.mkdir()
            (model / "tokenizer.json").touch()
            percents = []
            # Twelve seconds puts a window edge inside the third and the fifth passage.
            with (
                patch.object(asr, "WINDOW_SECONDS", 12),
                patch.object(sys, "path", [STANDIN, *sys.path]),
                patch.dict(sys.modules),
                patch.dict(os.environ, HF_HUB_OFFLINE="1"),
            ):
                sys.modules.pop("faster_whisper", None)
                rows = asr.recognize(SAMPLES / "history.wav", model, percents.append)
        self.assertEqual(len(rows), len(cues))
        for row, cue in zip(rows, cues):
            self.assertAlmostEqual(row["start"], cue["start"], places=3)
            self.assertAlmostEqual(row["end"], cue["end"], places=3)
            self.assertEqual(row["text"], "" if cue["tag"] == "Gap" else cue["text"])
        # The first cue ends at 5.015 of 24.795 s and the last at 24.295, which is 20% and 97%.
        self.assertEqual((percents[0], percents[-1]), (20, 97))
        self.assertEqual(percents, sorted(set(percents)), "the percentage never goes back or repeats")


    def test_next_window_starts_in_the_pause_when_the_end_time_runs_into_speech(self):
        # Intent: no sentence loses its first word at a window edge. On the real model, a kept
        # segment's end time ran 0.2 s past the onset of the next sentence.
        cues = json.loads((SAMPLES / "history.json").read_text())["passages"]
        samples = asr.load_wav(SAMPLES / "history.wav")
        late = round((cues[2]["start"] + 0.2) * asr.SAMPLE_RATE)
        cut = asr.pause_near(samples, late) / asr.SAMPLE_RATE
        self.assertGreater(cut, cues[1]["end"] - 0.2)
        self.assertLess(cut, cues[2]["start"] + 0.05)
        self.assertLess(abs(samples[round(cut * asr.SAMPLE_RATE):][:160]).mean(), 0.001)


class ImportWindowTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        venv = self.root / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin/python").symlink_to(sys.executable)
        (venv / "base.en").mkdir()
        (venv / "base.en/tokenizer.json").touch()
        self.enterContext(patch.object(asr, "VENV", venv))
        self.enterContext(patch.dict(os.environ, PYTHONPATH=STANDIN, LECTURE_ATLAS_STANDIN_HOLD="1"))
        # Closing the window ends the app's main loop, which these tests never start.
        self.enterContext(patch.object(Gtk, "main_quit"))
        self.library = Library(self.root / "library")
        self.before = self.library.catalog()

    def open_app(self):
        url = self.enterContext(serve(self.library))
        desktop = Desktop(self.library, url)
        self.closed = []
        desktop.window.connect("destroy", lambda *_: self.closed.append(True))
        self.addCleanup(lambda: self.closed or desktop.window.destroy())
        desktop.choose = lambda: SAMPLES / "history.wav"
        self.wait(lambda: self.page(desktop, "String(document.querySelector('#choose')?.disabled === false)") == "true")
        return desktop

    def wait(self, check):
        deadline = time.monotonic() + 30
        while not check():
            self.assertLess(time.monotonic(), deadline, "timed out")
            if not GLib.MainContext.default().iteration(False):
                time.sleep(0.01)

    def page(self, desktop, script):
        answer = []
        desktop.view.evaluate_javascript(
            script, -1, None, None, None,
            lambda view, result, *_: answer.append(view.evaluate_javascript_finish(result).to_string()),
        )
        deadline = time.monotonic() + 30
        while not answer:
            self.assertLess(time.monotonic(), deadline, "the page did not answer")
            GLib.MainContext.default().iteration(True)
        return answer[0]

    def notices(self, desktop):
        """What a person can read in the two strips under the toolbar."""
        return json.loads(self.page(desktop, "JSON.stringify(['#import-notice', '#notice'].map(name => {"
                                             " const strip = document.querySelector(name);"
                                             " return strip.hidden ? '' : strip.innerText; }))"))

    def start_import(self, desktop):
        self.page(desktop, "document.querySelector('#choose').click(); ''")
        self.wait(lambda: self.page(desktop, "String(document.querySelector('#import-dialog').open)") == "true")
        self.page(desktop, "document.querySelector('#details').elements.course.value = 'HIST 204';"
                           "document.querySelector('#details').requestSubmit(); ''")
        # The stand-in holds after the narration's first passage: 5.015 of 24.795 seconds.
        self.wait(lambda: "Transcribing 20%" in self.notices(desktop)[0])

    def assert_nothing_added(self):
        self.assertEqual(self.library.catalog(), self.before)
        self.assertEqual(list(self.library.directory.glob("*.wav")) + list(self.library.directory.glob("*.opus")), [])

    def test_notice_shows_the_percentage_and_cancels_the_import(self):
        desktop = self.open_app()
        self.start_import(desktop)
        self.assertIn("Cancel import", self.notices(desktop)[0])
        self.page(desktop, "document.querySelector('#cancel-import').click(); ''")
        self.wait(lambda: desktop.job is None)
        self.wait(lambda: "Import cancelled. No lecture was added." in self.notices(desktop)[1])
        self.assertEqual(self.notices(desktop)[0], "")
        self.assertEqual(self.page(desktop, "String(document.querySelector('#choose').disabled)"), "false")
        self.assert_nothing_added()

    def answer_close_question(self, desktop, response):
        """Close the window the way its title bar does, answering whatever it asks."""
        asked = []

        def answer():
            if desktop.close_question:
                asked.append(desktop.close_question.get_property("text"))
                desktop.close_question.response(response)
                return False
            return not self.closed

        GLib.timeout_add(10, answer)
        desktop.window.close()
        self.wait(lambda: asked or self.closed)
        return asked

    def test_closing_during_an_import_asks_and_only_a_yes_closes(self):
        desktop = self.open_app()
        self.start_import(desktop)
        job = desktop.job
        self.assertEqual(self.answer_close_question(desktop, Gtk.ResponseType.CANCEL),
                         ["Close while a lecture is importing?"])
        self.assertEqual((self.closed, desktop.job, job.cancelled), ([], job, False))
        self.answer_close_question(desktop, Gtk.ResponseType.CLOSE)
        self.wait(lambda: self.closed)
        self.assert_nothing_added()

    def test_closing_with_nothing_importing_does_not_ask(self):
        desktop = self.open_app()
        asked = self.answer_close_question(desktop, Gtk.ResponseType.CANCEL)
        self.assertEqual(asked, [])
        self.wait(lambda: self.closed)

    def test_question_goes_away_when_the_import_ends_behind_it(self):
        desktop = self.open_app()
        job = desktop.job = ImportJob()
        asked = []

        def finish_behind_the_question():
            if not desktop.close_question:
                return True
            asked.append(True)
            desktop._idle_finish_import(job, "import_cancelled", None)
            return False

        GLib.timeout_add(10, finish_behind_the_question)

        def give_up():
            # Without the dismissal the question would stay up and hang the run instead of failing it.
            if desktop.close_question:
                desktop.close_question.response(Gtk.ResponseType.CLOSE)
            return False

        giving_up = GLib.timeout_add_seconds(5, give_up)
        desktop.window.close()
        # The close request and the question both run from the main loop.
        self.wait(lambda: asked and desktop.job is None and desktop.close_question is None)
        GLib.source_remove(giving_up)
        self.assertEqual((self.closed, desktop.close_question), ([], None))


class LateCancelTest(unittest.TestCase):
    def test_cancel_after_transcription_still_saves_nothing(self):
        with TemporaryDirectory() as folder:
            library, job = Library(Path(folder)), ImportJob()
            before = library.catalog()

            def cancel_as_it_finishes(_audio):
                job.cancel()
                return [Passage("Heard before Cancel landed.", 0.0, 1.0)]

            speech = Mock(spec=asr.TranscriptionHook)
            speech.transcribe.side_effect = cancel_as_it_finishes
            with self.assertRaisesRegex(ValueError, "cancelled"):
                library.import_file(SAMPLES / "math.wav", "MATH 301", "Bounds", "2026-10-16", speech,
                                    before_save=job.seal)
            self.assertEqual(library.catalog(), before)
            self.assertEqual(list(library.directory.glob("*.wav")) + list(library.directory.glob("*.opus")), [])
