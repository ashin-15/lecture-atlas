"""Importing a long recording: windowed transcription, percentage, cancel and the close question.

Intent (the approved long-lectures improvement): a recording is transcribed in windows that meet in a
pause between words, so no words are lost and times stay ordered across a window edge; the import
shows a percentage; cancelling it from the notice leaves no lecture and no WAV; and closing the app
during an import asks first.

Intent (the approved faster import): two windows are transcribed at once, on four processor threads and
also on many, since three passed the plan's 1.5 GB memory limit; the percentage moves while they run, the replay copy is made meanwhile, and
Cancel and closing stop both programs.

The speech model is the offline stand-in; FFmpeg, the worker process, the window and its page are real.
The replay encoder is held by a stand-in that only replaces the Opus command.
"""

import json
import os
import shutil
import sys
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import gi
import numpy  # noqa: F401 - loaded before a test restores sys.modules, since it cannot load twice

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
        # Every window counts in full once done, and 99 is the most shown before the lecture is saved.
        self.assertEqual(percents[-1], 99)
        self.assertEqual(percents, sorted(set(percents)), "the percentage never goes back or repeats")

    def test_windows_run_together_and_a_later_one_moves_the_percentage(self):
        for threads, together in ((4, 2), (16, 2)):
            with self.subTest(threads=threads), TemporaryDirectory() as folder:
                model = Path(folder) / "base.en"
                model.mkdir()
                (model / "tokenizer.json").touch()
                lock, full, over, moved = threading.Lock(), threading.Event(), threading.Event(), threading.Event()
                running, most, moved_first, percents = 0, 0, [], []

                def progress(percent):
                    percents.append(percent)
                    moved.set()

                with (
                    patch.object(asr, "WINDOW_SECONDS", 6),
                    patch.object(asr.os, "sched_getaffinity", lambda _: range(threads)),
                    patch.object(sys, "path", [STANDIN, *sys.path]),
                    patch.dict(sys.modules),
                    patch.dict(os.environ, HF_HUB_OFFLINE="1"),
                ):
                    sys.modules.pop("faster_whisper", None)
                    import faster_whisper

                    real = faster_whisper.WhisperModel.transcribe

                    def held(engine, audio, *, language):
                        segments, info = real(engine, audio, language=language)
                        first = faster_whisper.heard(audio) == 0

                        def stream():
                            nonlocal running, most
                            with lock:
                                running += 1
                                most = max(most, running)
                                if running >= together:
                                    full.set()
                                if running > together:
                                    over.set()
                            full.wait(5)
                            over.wait(0.2)  # room for one window too many to show itself
                            if first:
                                moved_first.append(moved.wait(5))
                            yield from segments
                            with lock:
                                running -= 1

                        return stream(), info

                    with patch.object(faster_whisper.WhisperModel, "transcribe", held):
                        asr.recognize(SAMPLES / "history.wav", model, progress)
                self.assertEqual(most, together)
                self.assertEqual(moved_first, [True], "the percentage waited for the first window")
                self.assertEqual(percents, sorted(set(percents)))

    def test_no_words_are_lost_when_a_segment_ends_inside_a_sentence(self):
        # Intent: words spoken where two windows meet reach the transcript. On a real lecture the model
        # ended a segment before "150,000 years", so the next window began there and skipped the phrase.
        cues = json.loads((SAMPLES / "history.json").read_text())["passages"]
        with TemporaryDirectory() as folder:
            model = Path(folder) / "base.en"
            model.mkdir()
            (model / "tokenizer.json").touch()
            with (
                patch.object(sys, "path", [STANDIN, *sys.path]),
                patch.dict(sys.modules),
                patch.dict(os.environ, HF_HUB_OFFLINE="1"),
            ):
                sys.modules.pop("faster_whisper", None)
                import faster_whisper

                def halves(_engine, audio, *, language):
                    begins, length = faster_whisper.heard(audio), len(audio) / asr.SAMPLE_RATE
                    found = []
                    for cue in cues:
                        if not begins <= cue["start"] + 0.01 < begins + length:
                            continue
                        words, middle = cue["text"].split(), (cue["start"] + cue["end"]) / 2
                        half = len(words) // 2
                        for start, end, part in ((cue["start"], middle, words[:half]), (middle, cue["end"], words[half:])):
                            if start < begins + length:
                                found.append(SimpleNamespace(start=max(start - begins, 0.0), end=min(end - begins, length),
                                                             text=" ".join(part), avg_logprob=-0.1))
                    return iter(found), None

                for seconds in (8, 12, 17, 20):
                    with (self.subTest(window=seconds), patch.object(asr, "WINDOW_SECONDS", seconds),
                          patch.object(faster_whisper.WhisperModel, "transcribe", halves)):
                        rows = asr.recognize(SAMPLES / "history.wav", model)
                        self.assertEqual(" ".join(r["text"] for r in rows), " ".join(c["text"] for c in cues))
                        times = [t for r in rows for t in (r["start"], r["end"])]
                        self.assertEqual(times, sorted(times))


class ImportWindowTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        venv = self.root / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin/python").symlink_to(sys.executable)
        (venv / "base.en").mkdir()
        (venv / "base.en/tokenizer.json").touch()
        self.enterContext(patch.object(asr, "VENV", venv))
        self.encoder_pid = self.root / "encoder.pid"
        self.enterContext(patch.dict(
            os.environ,
            PYTHONPATH=STANDIN,
            LECTURE_ATLAS_STANDIN_HOLD="1",
            PATH=os.pathsep.join((str(Path(STANDIN) / "held_encoder"), os.environ["PATH"])),
            LECTURE_ATLAS_REAL_FFMPEG=shutil.which("ffmpeg"),
            LECTURE_ATLAS_ENCODER_PID=str(self.encoder_pid),
        ))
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
        job = desktop.job
        # A Cancel that misses a program must fail the test, not leave the run waiting for that program.
        self.addCleanup(lambda: [process.kill() for process in list(job.processes)])
        # The replay copy is being made while the speech program is still running.
        self.wait(lambda: self.encoder_pid.is_file() and self.encoder_pid.read_text().endswith("\n"))

    def assert_nothing_added(self):
        self.assertEqual(self.library.catalog(), self.before)
        self.assertEqual(list(self.library.directory.glob("*.wav")) + list(self.library.directory.glob("*.opus")), [])

    def assert_encoder_stopped(self):
        with self.assertRaises(ProcessLookupError):
            os.kill(int(self.encoder_pid.read_text()), 0)

    def test_notice_shows_the_percentage_and_cancels_the_import(self):
        desktop = self.open_app()
        self.start_import(desktop)
        self.assertIn("Cancel import", self.notices(desktop)[0])
        self.page(desktop, "document.querySelector('#cancel-import').click(); ''")
        self.wait(lambda: desktop.job is None)
        self.wait(lambda: "Import cancelled. No lecture was added." in self.notices(desktop)[1])
        self.assertEqual(self.notices(desktop)[0], "")
        self.assertEqual(self.page(desktop, "String(document.querySelector('#choose').disabled)"), "false")
        self.assert_encoder_stopped()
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
        self.assert_encoder_stopped()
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
