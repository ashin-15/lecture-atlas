"""Approved offline desktop checks: local imports, faithful order, search, speech and replay."""

import json
import os
import subprocess
import sys
import unittest
import wave
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from lecture_atlas import asr
from lecture_atlas.__main__ import ImportJob
from lecture_atlas.library import SAMPLES, Library
from lecture_atlas.server import serve


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.library = Library(self.root / "data")

    def transcript(self, name, contents):
        path = self.root / name
        path.write_text(contents)
        return self.library.import_file(
            path, "HIST 204", path.stem, "2026-10-09", asr.FasterWhisper()
        )

    def test_srt_restores_class_order_and_preserves_the_later_qualification(self):
        lecture = self.transcript(
            "Freight rates.srt",
            """1
00:00:14,175 --> 00:00:18,675
The decline started earlier in some regions before trunk lines opened.

2
00:00:05,515 --> 00:00:10,385
One argument is that railways lowered freight costs across inland corridors.
""",
        )
        reopened = Library(self.library.directory)
        self.assertEqual(reopened.catalog()[0]["id"], lecture)
        self.assertEqual(
            [(p["start"], p["end"], p["text"]) for p in reopened.passages(lecture)],
            [
                (
                    5.515,
                    10.385,
                    "One argument is that railways lowered freight costs across inland corridors.",
                ),
                (
                    14.175,
                    18.675,
                    "The decline started earlier in some regions before trunk lines opened.",
                ),
            ],
        )

    def test_vtt_preserves_multiline_cues_not_header_or_position_settings(self):
        lecture = self.transcript(
            "Regional timing.vtt",
            """\ufeffWEBVTT

NOTE First chart

regions
00:10.885 --> 00:13.675 align:start
The table on the board
separates the regions by year.
""",
        )
        (row,) = self.library.passages(lecture)
        self.assertEqual(
            (row["start"], row["end"], row["text"]),
            (10.885, 13.675, "The table on the board\nseparates the regions by year."),
        )

    def test_caption_controls_do_not_interrupt_phrase_search_or_erase_code(self):
        lecture = self.transcript(
            "Railways.vtt",
            """WEBVTT

00:05.515 --> 00:10.385
<v Lecturer>Compare freight<00:07.000><c.emphasis> costs</c> &amp; timing.</v>
<v Student>Is <b>x</b> &lt; y? Print &lt;i&gt; and <code>.</v>
""",
        )
        (row,) = self.library.passages(lecture)
        self.assertEqual(
            row["text"],
            "Lecturer: Compare freight costs & timing.\nStudent: Is x < y? Print <i> and <code>.",
        )
        self.assertIn(row["id"], [hit["id"] for hit in self.library.search("freight costs")])

    def test_srt_allows_explanatory_arrows_but_not_joined_cues(self):
        cue = "1\n00:00:05,515 --> 00:00:10,385\nRoute <i>A --> B</i>"
        lecture = self.transcript("Route.srt", cue)
        self.assertEqual(self.library.passages(lecture)[0]["text"], "Route A --> B")
        with self.assertRaises(ValueError):
            self.transcript("Routes.srt", cue + "\n2\n00:00:14,175 --> 00:00:18,675\nRoute B --> C")

    def test_txt_keeps_notes_in_order_without_inventing_timestamps(self):
        notes = ["    if cost < previous:", "        print(cost)", "    previous = cost"]
        lecture = self.transcript("Notes.txt", "\n\n".join(notes))
        rows = self.library.passages(lecture)
        self.assertEqual(
            [(p["text"], p["start"], p["end"]) for p in rows],
            [(line, None, None) for line in notes],
        )
        self.assertIsNone(self.library.audio(lecture))

    def test_missing_visuals_and_unclear_speech_are_identifiable_gaps(self):
        lecture = self.transcript(
            "Class notes.txt",
            """The chart compares the two regions.
[Board chart not captured.]
[Missing code example]
[Inaudible]
""",
        )
        self.assertEqual(
            [p["tag"] for p in self.library.passages(lecture)], ["", "Gap", "Gap", "Gap"]
        )

    def test_wrapped_gap_marker_keeps_its_original_line_breaks(self):
        marker = "[Board chart\nnot  captured]"
        lecture = self.transcript("Table.srt", "1\n00:00:10,885 --> 00:00:13,675\n" + marker)
        (row,) = self.library.passages(lecture)
        self.assertEqual((row["text"], row["tag"]), (marker, "Gap"))

    def test_invalid_caption_does_not_leave_a_partial_record(self):
        before = self.library.catalog()
        with self.assertRaises(ValueError):
            self.transcript(
                "Partial.srt",
                """1
00:00:05,515 --> 00:00:10,385
One argument is that railways lowered freight costs.

2
00:00:18,675 --> 00:00:14,175
The decline started earlier in some regions.
""",
            )
        self.assertEqual(self.library.catalog(), before)

    def test_fts_ranks_the_shorter_single_match_first_and_marks_the_phrase(self):
        history = json.loads((SAMPLES / "history.json").read_text())["passages"]
        hits = self.library.search("freight")
        self.assertEqual([p["start"] for p in hits], [history[1]["start"], history[0]["start"]])
        (hit,) = self.library.search("freight costs")
        self.assertEqual(
            hit["text"],
            [
                "One argument is that railways lowered ",
                "freight costs",
                " across inland corridors.",
            ],
        )
        self.assertEqual(hit["id"], hits[0]["id"])

    def speech_standin(self):
        venv = self.root / "venv"
        (venv / "bin").mkdir(parents=True)
        (venv / "bin/python").symlink_to(sys.executable)
        (venv / "base.en").mkdir()
        (venv / "base.en/tokenizer.json").touch()
        self.enterContext(patch.object(asr, "VENV", venv))
        self.enterContext(patch.dict(os.environ, PYTHONPATH=str(Path(__file__).parent / "standin")))

    def recorded_format(self):
        with self.library.connect() as db:
            return db.execute("SELECT value FROM library_meta WHERE key='data_format'").fetchone()[0]

    def served_type(self, lecture):
        with serve(self.library) as url:
            client = build_opener(ProxyHandler({}))
            with client.open(Request(f"{url}audio/{lecture}", headers={"Range": "bytes=0-3"})) as reply:
                return reply.headers["Content-Type"], reply.read()

    def test_local_audio_import_passes_all_formats_through_offline_english_worker(self):
        self.speech_standin()
        master = SAMPLES / "history.wav"
        cues = json.loads(master.with_suffix(".json").read_text())["passages"]
        for suffix in (".wav", ".mp3", ".m4a"):
            with self.subTest(suffix=suffix):
                source = self.root / ("Freight costs" + suffix)
                subprocess.run(["ffmpeg", "-loglevel", "error", "-i", master, source], check=True)
                lecture = self.library.import_file(
                    source, "HIST 204", source.stem, "2026-10-14", asr.FasterWhisper()
                )
                source.unlink()
                # Intent: new imports keep only an Opus replay copy, served as the audio it is.
                replay = self.library.audio(lecture)
                self.assertEqual(replay.suffix, ".opus")
                self.assertLess(replay.stat().st_size, master.stat().st_size / 5)
                self.assertEqual(list(self.library.directory.glob("*.wav")), [])
                self.assertEqual(self.served_type(lecture), ("audio/ogg", b"OggS"))
                # Older releases cannot play or delete an Opus copy, so they must refuse this library.
                self.assertEqual(self.recorded_format(), "2")
                rows = self.library.passages(lecture)
                # Confidence alone must distinguish doubtful words from clear speech.
                self.assertEqual((rows[1]["text"], rows[1]["tag"]), (cues[1]["text"], "Gap"))
                self.assertEqual((rows[3]["text"], rows[3]["tag"]), (cues[3]["text"], ""))
                self.assertEqual(rows[2]["tag"], "Gap")
                self.assertEqual(rows[2]["text"], "[Unclear speech]")
                self.assertEqual(rows[2]["start"], cues[2]["start"])
                self.assertIn(lecture, [p["lecture"] for p in self.library.search("some regions")])

    def test_a_failed_opus_encode_keeps_a_wav_that_plays_deletes_and_older_releases_can_open(self):
        # Intent: a finished transcription is never lost, and WAV replay copies still play and delete.
        self.speech_standin()

        def without_opus(command, **kwargs):
            if "libopus" in command:
                command = [part if part != "libopus" else "no-such-encoder" for part in command]
            return subprocess.run(command, **kwargs)

        lecture = self.library.import_file(
            SAMPLES / "history.wav", "HIST 204", "Kept", "2026-10-14", asr.FasterWhisper(), run=without_opus
        )
        replay = self.library.audio(lecture)
        self.assertEqual(replay.suffix, ".wav")
        self.assertEqual(list(self.library.directory.glob("*.opus")), [])
        self.assertEqual(self.served_type(lecture), ("audio/wav", b"RIFF"))
        self.assertEqual(self.recorded_format(), "1")
        self.assertEqual(self.library.delete_lecture(lecture)["cleanup_status"], "deleted")
        self.assertFalse(replay.exists())

    def test_cancelling_during_the_opus_encode_leaves_no_lecture_and_no_audio(self):
        # Intent: closing the window mid-import leaves nothing behind.
        self.speech_standin()
        before = self.library.catalog()
        job = ImportJob()

        def cancel_at_encode(command, **kwargs):
            done = job.run(command, **kwargs)
            if "libopus" in command:
                # The copy is on disk and the lecture is not: the window closes now.
                self.assertEqual(len(list(self.library.directory.glob("*.opus"))), 1)
                job.cancel()
                return job.run(["true"])
            return done

        with self.assertRaisesRegex(ValueError, "Import cancelled"):
            self.library.import_file(
                SAMPLES / "history.wav", "HIST 204", "Stopped", "2026-10-16", asr.FasterWhisper(), run=cancel_at_encode
            )
        self.assertEqual(self.library.catalog(), before)
        self.assertEqual(list(self.library.directory.glob("*.wav")), [])
        self.assertEqual(list(self.library.directory.glob("*.opus")), [])
        self.assertEqual(self.recorded_format(), "1")

    def test_load_wav_validates_pcm_and_scales_samples(self):
        # Validate normalized mono 16 kHz s16le PCM loading used to bypass PyAV re-decoding.
        import struct

        import numpy as np

        def write_wav(name, *, channels=1, width=2, rate=16000, frames=b""):
            path = self.root / name
            with wave.open(str(path), "wb") as out:
                out.setnchannels(channels)
                out.setsampwidth(width)
                out.setframerate(rate)
                out.writeframes(frames)
            return path

        raw = struct.pack("<4h", 0, 16384, -32768, 32767)
        good = write_wav("good.wav", frames=raw)
        samples = asr.load_wav(good)
        self.assertEqual(samples.dtype, np.float32)
        self.assertEqual(samples.ndim, 1)
        np.testing.assert_allclose(
            samples,
            np.array([0.0, 0.5, -1.0, 32767 / 32768.0], dtype=np.float32),
            atol=1e-7,
        )

        for label, kwargs in [
            ("stereo", {"channels": 2, "frames": b"\x00\x00\x00\x00"}),
            ("8khz", {"rate": 8000, "frames": b"\x00\x00"}),
            ("8bit", {"width": 1, "frames": b"\x80"}),
            ("empty", {"frames": b""}),
        ]:
            with self.subTest(case=label):
                bad = write_wav(f"{label}.wav", **kwargs)
                with self.assertRaises(ValueError):
                    asr.load_wav(bad)

    def test_missing_local_model_explains_setup_before_decoding(self):
        decoder = Mock(wraps=subprocess.run)
        with (
            patch.object(asr, "VENV", self.root / "missing"),
            self.assertRaisesRegex(ValueError, "setup-asr"),
        ):
            self.library.import_file(
                SAMPLES / "math.wav",
                "MATH 301",
                "Bounds",
                "2026-10-16",
                asr.FasterWhisper(),
                run=decoder,
            )
        decoder.assert_not_called()
        self.assertEqual(list(self.library.directory.glob("*.wav")), [])

    def test_failed_transcription_removes_decoded_audio_and_leaves_no_chapter(self):
        before = self.library.catalog()

        def fail_after_decode(path):
            self.assertEqual(path.parent, self.library.directory)
            with wave.open(str(path)) as replay:
                self.assertGreater(replay.getnframes(), 0)
            raise RuntimeError("Transcription interrupted")

        speech = Mock(spec=asr.TranscriptionHook)
        speech.transcribe.side_effect = fail_after_decode
        with self.assertRaisesRegex(RuntimeError, "Transcription interrupted"):
            self.library.import_file(
                SAMPLES / "math.wav", "MATH 301", "Bounds", "2026-10-16", speech
            )
        self.assertEqual(list(self.library.directory.glob("*.wav")), [])
        self.assertEqual(self.library.catalog(), before)

    def test_http_seek_returns_exact_partial_audio_and_rejects_past_end(self):
        base = self.enterContext(serve(self.library))
        client = build_opener(ProxyHandler({}))
        lecture = self.library.catalog()[0]["id"]
        url = f"{base}audio/{lecture}"
        data = (SAMPLES / "history.wav").read_bytes()
        size = len(data)
        for header, start, stop in [
            ("bytes=128-255", 128, 256),
            ("bytes=-128", size - 128, size),
            (f"bytes={size - 32}-", size - 32, size),
        ]:
            with client.open(Request(url, headers={"Range": header})) as response:
                self.assertEqual(response.status, 206)
                self.assertEqual(
                    response.headers["Content-Range"], f"bytes {start}-{stop - 1}/{size}"
                )
                self.assertEqual(response.read(), data[start:stop])
        with self.assertRaises(HTTPError) as error:
            client.open(Request(url, headers={"Range": f"bytes={size}-"}))
        with error.exception as response:
            self.assertEqual(response.code, 416)
            self.assertEqual(response.headers["Content-Range"], f"bytes */{size}")

    def test_local_library_requires_the_current_window_address(self):
        base = self.enterContext(serve(self.library))
        client = build_opener(ProxyHandler({}))
        with client.open(base + "catalog") as response:
            self.assertEqual(json.load(response), self.library.catalog())
        with self.assertRaises(HTTPError) as error:
            client.open(base.rsplit("/", 2)[0] + "/catalog")
        with error.exception as response:
            self.assertEqual(response.code, 404)
