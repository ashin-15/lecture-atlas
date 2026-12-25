"""Optional English transcription setup and the library format guard.

Intent: "isolate and verify optional ASR outside code", locked faster-whisper 1.2.1, pinned base.en files
totalling 147,769,510 bytes, explicit consent, keep checkout setup working, no model downloads in
checks; and "block rollback across incompatible formats". Downloads come from a loopback server that
serves small fixture bytes under the pinned names; uv is a recording stand-in."""

import hashlib
import http.server
import io
import os
import re
import sqlite3
import subprocess
import sys
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from lecture_atlas import DATA_FORMAT, asr, library, speech_setup  # noqa: E402

BODIES = {"config.json": b'{"fixture": 1}', "model.bin": b"weights stand-in" * 10,
          "tokenizer.json": b'{"tok": 1}', "vocabulary.txt": b"a\nb\n"}


class Server:
    def __init__(self, bodies, redirect_to=None):
        outer = self
        self.hits = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                outer.hits.append(self.path)
                name = self.path.rsplit("/", 1)[1]
                if redirect_to:
                    self.send_response(302)
                    self.send_header("Location", redirect_to)
                    self.end_headers()
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(bodies[name])

            def log_message(self, *args):
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class PinTests(unittest.TestCase):
    def test_pinned_model_totals_the_approved_size(self):
        self.assertEqual(speech_setup.MODEL_BYTES, 147_769_510)
        self.assertEqual(sorted(speech_setup.FILES), ["config.json", "model.bin", "tokenizer.json", "vocabulary.txt"])
        self.assertEqual(speech_setup.REVISION, "3d3d5dee26484f91867d81cb899cfcf72b96be6c")

    def test_runtime_lock_pins_faster_whisper_and_hashes_every_package(self):
        text = speech_setup.LOCK.read_text()
        self.assertIn("faster-whisper==1.2.1 \\", text)
        packages = re.findall(r"^([A-Za-z0-9_.-]+)==", text, re.M)
        self.assertGreaterEqual(len(packages), 20)
        blocks = re.split(r"\n(?=[A-Za-z0-9_.-]+==)", text)[1:]
        for block in blocks:
            self.assertRegex(block, r"--hash=sha256:[0-9a-f]{64}", block.splitlines()[0])

    def test_description_shows_sizes_licence_host_and_space_before_consent(self):
        text = speech_setup.describe(Path("/somewhere"))
        for expected in ("147,769,510", "MIT", "huggingface.co", "1 GiB", "114 MB", "/somewhere"):
            self.assertIn(expected, text)


class DownloadTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        files = {n: (len(b), hashlib.sha256(b).hexdigest()) for n, b in BODIES.items()}
        patch = mock.patch.object(speech_setup, "FILES", files)
        patch.start()
        self.addCleanup(patch.stop)

    def serve(self, bodies=BODIES, redirect_to=None):
        server = Server(bodies, redirect_to)
        self.addCleanup(server.close)
        return server

    def test_verified_files_are_published(self):
        server = self.serve()
        speech_setup.fetch("tokenizer.json", self.tmp / "t", server.base, loopback=True)
        self.assertEqual((self.tmp / "t").read_bytes(), BODIES["tokenizer.json"])
        self.assertIn(f"/{speech_setup.REPO}/resolve/{speech_setup.REVISION}/tokenizer.json", server.hits[0])

    def test_wrong_bytes_larger_bytes_and_foreign_hosts_publish_nothing(self):
        for name, body, text in (("config.json", b'{"fixture": 2}', "pinned size and SHA-256"),
                                 ("config.json", BODIES["config.json"] + b"x", "larger")):
            with self.subTest(text=text):
                server = self.serve({**BODIES, name: body})
                with self.assertRaisesRegex(speech_setup.SetupError, text):
                    speech_setup.fetch(name, self.tmp / "out", server.base, loopback=True)
                self.assertEqual(list(self.tmp.glob("out*")), [])
        server = self.serve(redirect_to="https://evil.example/model.bin")
        with self.assertRaisesRegex(speech_setup.SetupError, "refusing download from evil.example"):
            speech_setup.fetch("config.json", self.tmp / "out", server.base, loopback=True)
        with self.assertRaisesRegex(speech_setup.SetupError, "refusing download"):
            speech_setup.fetch("config.json", self.tmp / "out", "https://example.com")

    def test_setup_installs_locked_runtime_then_model_and_is_idempotent(self):
        server = self.serve()
        dest = self.tmp / "speech"
        calls = []

        def uv(argv, check):
            calls.append(argv)
            if argv[1] == "venv":
                (Path(argv[-1]) / "bin").mkdir(parents=True)
                (Path(argv[-1]) / "bin/python").write_text("")

        with mock.patch.object(speech_setup.shutil, "which", return_value="/usr/bin/uv"):
            speech_setup.run(dest, server.base, run_cmd=uv, loopback=True)
            self.assertEqual(calls[0], ["/usr/bin/uv", "venv", "--python", "3.12", str(dest)])
            self.assertEqual(calls[1][:3], ["/usr/bin/uv", "pip", "install"])
            self.assertIn("--require-hashes", calls[1])
            self.assertIn(str(speech_setup.LOCK), calls[1])
            self.assertTrue(speech_setup.verify_model(dest / "base.en"))
            hits = len(server.hits)
            speech_setup.run(dest, server.base, run_cmd=uv, loopback=True)
            self.assertEqual(len(server.hits), hits, "a verified model is not downloaded again")

    def test_failed_model_download_leaves_no_partial_model_and_missing_uv_is_reported(self):
        server = self.serve({**BODIES, "model.bin": b"corrupt"})
        dest = self.tmp / "speech"
        with mock.patch.object(speech_setup.shutil, "which", return_value="/usr/bin/uv"):
            with self.assertRaises(speech_setup.SetupError):
                speech_setup.run(dest, server.base, run_cmd=lambda *a, **k: None, loopback=True)
        self.assertEqual(list(dest.glob("*base.en*")) if dest.exists() else [], [])
        with mock.patch.object(speech_setup.shutil, "which", return_value=None):
            with self.assertRaisesRegex(speech_setup.SetupError, "uv is required"):
                speech_setup.run(dest, server.base, loopback=True)


class ConsentTests(unittest.TestCase):
    def test_without_confirmation_nothing_runs(self):
        for stdin, answer in ((False, None), (True, "n")):
            with self.subTest(tty=stdin), mock.patch.object(speech_setup, "run") as run, \
                    mock.patch("sys.stdin.isatty", return_value=stdin), \
                    mock.patch("builtins.input", return_value=answer), mock.patch("sys.stdout", io.StringIO()), \
                    mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(speech_setup.main(["--dest", "/nonexistent/speech"]), 2)
                run.assert_not_called()

    def test_check_reports_without_downloading(self):
        with TemporaryDirectory() as tmp, mock.patch.object(speech_setup, "run") as run, \
                mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(speech_setup.main(["--check", "--dest", tmp]), 1)
            run.assert_not_called()

    def test_checkout_setup_script_shows_the_plan_and_refuses_without_consent(self):
        # The shipped checkout entry point, run for real with no terminal: nothing may download.
        with TemporaryDirectory() as tmp:
            result = subprocess.run([str(ROOT / "setup-asr")], capture_output=True, text=True,
                                    stdin=subprocess.DEVNULL, env={"PATH": os.environ["PATH"], "HOME": tmp,
                                                                    "LECTURE_ATLAS_SPEECH": f"{tmp}/speech"})
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("147,769,510", result.stdout)
        self.assertIn("Not confirmed", result.stderr)

    def test_the_app_finds_the_speech_environment_the_installer_names(self):
        code = "from lecture_atlas import asr; print(asr.VENV)"
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True,
                             env={"PATH": os.environ["PATH"], "LECTURE_ATLAS_SPEECH": "/data/speech"}).stdout
        self.assertEqual(out.strip(), "/data/speech")
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True,
                             env={"PATH": os.environ["PATH"]}).stdout
        self.assertEqual(out.strip(), str(ROOT / ".venv"))


class LibraryFormatTests(unittest.TestCase):
    # Intent: a library stays openable by older releases until it holds an Opus replay copy.
    def test_new_library_records_format_1_and_a_legacy_one_is_upgraded_in_place(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp) / "lib"
            library.Library(directory)
            with sqlite3.connect(directory / "library.sqlite3") as db:
                self.assertEqual(db.execute("SELECT value FROM library_meta WHERE key='data_format'").fetchone()[0],
                                 "1")
                db.execute("DELETE FROM library_meta WHERE key='data_format'")
            library.Library(directory)
            with sqlite3.connect(directory / "library.sqlite3") as db:
                self.assertEqual(db.execute("SELECT value FROM library_meta WHERE key='data_format'").fetchone()[0],
                                 "1")

    def test_a_newer_library_is_refused_and_left_untouched(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp) / "lib"
            library.Library(directory)
            with sqlite3.connect(directory / "library.sqlite3") as db:
                db.execute("UPDATE library_meta SET value = ? WHERE key = 'data_format'", (str(DATA_FORMAT + 1),))
            before = (directory / "library.sqlite3").read_bytes()
            with self.assertRaisesRegex(ValueError, "newer Lecture Atlas"):
                library.Library(directory)
            self.assertEqual((directory / "library.sqlite3").read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
