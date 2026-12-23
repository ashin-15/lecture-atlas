"""Tests for LEA-32 pinned Gemma 4 E4B IT QAT Q4_0 downloader, recovery, and offline verification."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

from lecture_atlas.audio_notes import (
    AudioNotesError,
    ManagedLlamaServer,
    find_local_gemma_status,
    pair_model_label,
    verify_local_gemma_readiness,
)
from lecture_atlas.gemma_download import (
    ALLOWED_REDIRECT_HOSTS,
    FREE_SPACE_BUFFER_BYTES,
    GEMMA_E4B_FILES,
    GEMMA_E4B_LICENSE,
    GEMMA_E4B_MODEL_LABEL,
    GEMMA_E4B_REPO,
    GEMMA_E4B_REVISION,
    GEMMA_E4B_TOTAL_BYTES,
    GemmaDownloader,
    GemmaDownloadError,
    ManifestFile,
    sanitize_url,
    scrub_download_error,
)
from lecture_atlas.library import Library
from lecture_atlas.mapper import prepare_notes_consent_preview, run_study_notes
from lecture_atlas.redaction import verify_consent_digest
from lecture_atlas.vault import AccountVault


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_manifest_and_payloads() -> tuple[tuple[ManifestFile, ...], dict[str, bytes]]:
    model_bytes = (b"GGUF-E4B-MODEL-CHUNK-" * 64)[:1024]
    mmproj_bytes = (b"GGUF-E4B-MMPROJ-CHUNK-" * 32)[:512]
    manifest = (
        ManifestFile("model", "gemma-4-E4B_q4_0-it.gguf", len(model_bytes), _sha256(model_bytes)),
        ManifestFile("mmproj", "gemma-4-E4B-it-mmproj.gguf", len(mmproj_bytes), _sha256(mmproj_bytes)),
    )
    return manifest, {
        "gemma-4-E4B_q4_0-it.gguf": model_bytes,
        "gemma-4-E4B-it-mmproj.gguf": mmproj_bytes,
    }


def _make_fake_launcher(directory: Path) -> Path:
    path = directory / "llama-server"
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _start_file_server(payloads: dict[str, bytes], *, ignore_range: bool = False, etag: str = '"v1"', redirect_to: str = ""):
    requests_log: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            name = self.path.lstrip("/").split("?", 1)[0]
            requests_log.append(
                {
                    "path": self.path,
                    "range": self.headers.get("Range"),
                    "if_range": self.headers.get("If-Range"),
                    "auth": self.headers.get("Authorization"),
                }
            )
            if redirect_to:
                self.send_response(302)
                self.send_header("Location", redirect_to)
                self.end_headers()
                return
            data = payloads.get(name)
            if data is None:
                self.send_error(404)
                return
            rng = self.headers.get("Range")
            if rng and not ignore_range and rng.startswith("bytes="):
                start = int(rng.removeprefix("bytes=").split("-", 1)[0] or "0")
                if start >= len(data):
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{len(data)}")
                    self.end_headers()
                    return
                body = data[start:]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("ETag", etag)
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("ETag", etag)
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}", requests_log


class GemmaDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.launcher = _make_fake_launcher(self.root)
        self.data_dir = self.root / "data"

    def tearDown(self):
        self.tmp.cleanup()

    def test_pinned_e4b_manifest_exact_values_and_no_12b(self):
        # Intent: LEA-32 approved plan with submitted e4b-qat selection only (not 12B).
        self.assertEqual(GEMMA_E4B_REPO, "google/gemma-4-E4B-it-qat-q4_0-gguf")
        self.assertEqual(GEMMA_E4B_REVISION, "4b4a2c1d584be7264f87aac328a1bc739ce81b6c")
        self.assertEqual(GEMMA_E4B_LICENSE, "Apache 2.0")
        self.assertEqual(len(GEMMA_E4B_FILES), 2)
        by_role = {f.role: f for f in GEMMA_E4B_FILES}
        self.assertEqual(by_role["model"].filename, "gemma-4-E4B_q4_0-it.gguf")
        self.assertEqual(by_role["model"].size_bytes, 5154941280)
        self.assertEqual(
            by_role["model"].sha256,
            "676c35070db6dbe52f93e9c864ee0fba4eddea94b9c875d9cb10daff453fbaee",
        )
        self.assertEqual(by_role["mmproj"].filename, "gemma-4-E4B-it-mmproj.gguf")
        self.assertEqual(by_role["mmproj"].size_bytes, 991552256)
        self.assertEqual(
            by_role["mmproj"].sha256,
            "7498a37cb619e55f2fcf87eb931f56e99389ed6d432e4c5c66110694c0d65578",
        )
        self.assertEqual(GEMMA_E4B_TOTAL_BYTES, 6146493536)
        self.assertIn("us.aws.cdn.hf.co", ALLOWED_REDIRECT_HOSTS)
        self.assertEqual(FREE_SPACE_BUFFER_BYTES, 1024 ** 3)
        for f in GEMMA_E4B_FILES:
            self.assertNotIn("12b", f.filename.lower())

        dl = GemmaDownloader(self.data_dir)
        status = dl.status(llama_server_bin=str(self.launcher))
        self.assertEqual(status["state"], "not_installed")
        self.assertFalse(status["installed"])
        self.assertEqual(status["manifest"]["revision"], GEMMA_E4B_REVISION)

    def test_download_verifies_integrity_and_publishes_atomically(self):
        # Intent: LEA-32 steps 3 & 5 — verify both files before atomic rename into private app-owned storage.
        manifest, payloads = _make_manifest_and_payloads()
        server, base_url, reqs = _start_file_server(payloads)
        try:
            dl = GemmaDownloader(
                self.data_dir,
                manifest=manifest,
                base_url=base_url,
                allowed_hosts=frozenset({"127.0.0.1"}),
                allow_http_loopback=True,
                buffer_bytes=1024,
                chunk_bytes=256,
                free_space_fn=lambda _p: 100 * 1024,
            )
            progress_events = []
            status = dl.download(
                llama_server_bin=str(self.launcher),
                progress_callback=progress_events.append,
            )
        finally:
            server.shutdown()
            server.server_close()

        self.assertTrue(status["installed"])
        self.assertEqual(status["state"], "downloaded")
        self.assertFalse(dl.staging_dir.exists())
        self.assertTrue(all(r["auth"] is None for r in reqs))
        self.assertTrue(any(e["state"] == "verifying" for e in progress_events))
        for item in manifest:
            final_path = dl.dest_dir / item.filename
            self.assertTrue(final_path.is_file())
            self.assertEqual(final_path.read_bytes(), payloads[item.filename])
            self.assertEqual(final_path.stat().st_mode & 0o077, 0)

    def test_bad_redirect_and_signed_url_scrubbing(self):
        # Intent: LEA-32 step 3 — restrict redirects to reviewed Hub hosts and never log signed URLs.
        manifest, payloads = _make_manifest_and_payloads()
        secret_url = "https://evil.example/model.gguf?X-Amz-Signature=SECRETTOKEN999"
        server, base_url, _ = _start_file_server(payloads, redirect_to=secret_url)
        try:
            dl = GemmaDownloader(
                self.data_dir,
                manifest=manifest,
                base_url=base_url,
                allowed_hosts=frozenset({"127.0.0.1"}),
                allow_http_loopback=True,
                buffer_bytes=1024,
                free_space_fn=lambda _p: 100 * 1024,
            )
            with self.assertRaises(GemmaDownloadError) as ctx:
                dl.download(llama_server_bin=str(self.launcher))
        finally:
            server.shutdown()
            server.server_close()

        self.assertIn("evil.example", str(ctx.exception))
        self.assertNotIn("SECRETTOKEN999", str(ctx.exception))
        self.assertEqual(sanitize_url(secret_url), "https://evil.example/model.gguf")
        self.assertNotIn("SECRETTOKEN999", scrub_download_error(f"failed at {secret_url}"))

        # Non-HTTPS URL on non-loopback host is refused.
        dl_http = GemmaDownloader(
            self.data_dir,
            manifest=manifest,
            base_url="http://huggingface.co/foo",
            buffer_bytes=1024,
            free_space_fn=lambda _p: 100 * 1024,
        )
        with self.assertRaisesRegex(GemmaDownloadError, "non-HTTPS"):
            dl_http.download(llama_server_bin=str(self.launcher))

    def test_low_disk_space_and_missing_launcher_refused(self):
        # Intent: LEA-32 step 2 — require remaining bytes + 1 GiB buffer and launcher before download.
        manifest, _ = _make_manifest_and_payloads()
        dl = GemmaDownloader(
            self.data_dir,
            manifest=manifest,
            buffer_bytes=1024,
            free_space_fn=lambda _p: 500,
        )
        with self.assertRaisesRegex(GemmaDownloadError, "Not enough free disk space"):
            dl.download(llama_server_bin=str(self.launcher))

        with self.assertRaisesRegex(GemmaDownloadError, "llama-server binary"):
            dl.download(llama_server_bin=str(self.root / "missing-llama-server"))

    def test_symlink_and_concurrent_install_refused(self):
        # Intent: LEA-32 step 3 — reject symlinked storage paths and concurrent installs.
        manifest, _ = _make_manifest_and_payloads()
        dl = GemmaDownloader(self.data_dir, manifest=manifest, buffer_bytes=1024)
        dl.staging_dir.mkdir(parents=True, exist_ok=True)
        outside = self.root / "outside.bin"
        outside.write_bytes(b"outside")
        (dl.staging_dir / f"{manifest[0].filename}.part").symlink_to(outside)
        with self.assertRaisesRegex(GemmaDownloadError, "symlink"):
            dl.download(llama_server_bin=str(self.launcher))

        # Concurrent install lock held by another descriptor is rejected.
        dl2 = GemmaDownloader(self.data_dir / "other", manifest=manifest, buffer_bytes=1024)
        dl2.dest_dir.mkdir(parents=True, exist_ok=True)
        lock_file = dl2.dest_dir / ".install.lock"
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(GemmaDownloadError, "already installing"):
                dl2.download(llama_server_bin=str(self.launcher))
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_cancel_preserves_partial_and_resume_with_matching_validator(self):
        # Intent: LEA-32 step 4 — cancel keeps resumable partials; resume sends Range + If-Range.
        manifest, payloads = _make_manifest_and_payloads()
        server, base_url, reqs = _start_file_server(payloads, etag='"etag-abc"')
        cancel = Event()
        try:
            dl = GemmaDownloader(
                self.data_dir,
                manifest=manifest,
                base_url=base_url,
                allowed_hosts=frozenset({"127.0.0.1"}),
                allow_http_loopback=True,
                buffer_bytes=1024,
                chunk_bytes=256,
                free_space_fn=lambda _p: 100 * 1024,
            )

            def cancel_after_first(prog):
                if prog["state"] == "downloading" and prog["file_downloaded"] >= 256:
                    cancel.set()

            paused = dl.download(
                llama_server_bin=str(self.launcher),
                cancel_event=cancel,
                progress_callback=cancel_after_first,
            )
            self.assertEqual(paused["state"], "paused")
            self.assertTrue(paused["has_partials"])
            self.assertFalse(paused["installed"])
            self.assertEqual(paused["downloaded_bytes"], 256)

            resumed = dl.download(llama_server_bin=str(self.launcher))
            self.assertEqual(resumed["state"], "downloaded")
            self.assertTrue(resumed["installed"])
        finally:
            server.shutdown()
            server.server_close()

        resume_reqs = [r for r in reqs if r["range"] == "bytes=256-"]
        self.assertEqual(len(resume_reqs), 1)
        self.assertEqual(resume_reqs[0]["if_range"], '"etag-abc"')

    def test_range_ignored_restarts_cleanly_from_zero(self):
        # Intent: LEA-32 step 4 — restart safely if the server ignores Range headers.
        manifest, payloads = _make_manifest_and_payloads()
        server, base_url, _ = _start_file_server(payloads, ignore_range=True, etag='"etag-1"')
        try:
            dl = GemmaDownloader(
                self.data_dir,
                manifest=manifest,
                base_url=base_url,
                allowed_hosts=frozenset({"127.0.0.1"}),
                allow_http_loopback=True,
                buffer_bytes=1024,
                chunk_bytes=256,
                free_space_fn=lambda _p: 100 * 1024,
            )
            dl.staging_dir.mkdir(parents=True, exist_ok=True)
            (dl.staging_dir / f"{manifest[0].filename}.part").write_bytes(b"OLD-PARTIAL" * 20)
            dl.state_path.write_text(
                json.dumps(
                    {
                        "revision": GEMMA_E4B_REVISION,
                        "state": "paused",
                        "files": {manifest[0].filename: {"validator": '"etag-1"', "downloaded_bytes": 220}},
                    }
                ),
                encoding="utf-8",
            )
            status = dl.download(llama_server_bin=str(self.launcher))
        finally:
            server.shutdown()
            server.server_close()

        self.assertTrue(status["installed"])
        self.assertEqual((dl.dest_dir / manifest[0].filename).read_bytes(), payloads[manifest[0].filename])

    def test_corrupt_bytes_rejected_and_discard_preserves_manual_setup(self):
        # Intent: LEA-32 steps 4 & 5 — reject corrupt files; discard touches only app-owned partials.
        manifest, payloads = _make_manifest_and_payloads()
        tampered = dict(payloads)
        name = manifest[0].filename
        tampered[name] = b"X" + payloads[name][1:]
        server, base_url, _ = _start_file_server(tampered)

        manual_model = self.root / "manual_e4b.gguf"
        manual_model.write_bytes(b"MANUAL-MODEL")
        cfg_path = self.data_dir / "gemma_config.json"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps({"model_path": str(manual_model), "mmproj_path": ""}), encoding="utf-8")

        try:
            dl = GemmaDownloader(
                self.data_dir,
                manifest=manifest,
                base_url=base_url,
                allowed_hosts=frozenset({"127.0.0.1"}),
                allow_http_loopback=True,
                buffer_bytes=1024,
                free_space_fn=lambda _p: 100 * 1024,
            )
            with self.assertRaisesRegex(GemmaDownloadError, "SHA-256"):
                dl.download(llama_server_bin=str(self.launcher))
        finally:
            server.shutdown()
            server.server_close()

        self.assertFalse(dl.is_installed())
        self.assertFalse((dl.dest_dir / name).exists())
        self.assertTrue(manual_model.is_file())
        self.assertEqual(manual_model.read_bytes(), b"MANUAL-MODEL")

        dl.discard_partials()
        self.assertFalse(dl.staging_dir.exists())
        self.assertTrue(manual_model.is_file())
        self.assertTrue(cfg_path.is_file())

    def test_managed_server_flags_cpu_retry_and_thinking_off(self):
        # Intent: LEA-32 step 6 — one 8192 slot, no cache-ram, thinking off, Vulkan default and CPU retry.
        model = self.root / "model.gguf"
        mmproj = self.root / "mmproj.gguf"
        model.write_bytes(b"GGUF")
        mmproj.write_bytes(b"GGUF")

        auto_srv = ManagedLlamaServer(
            server_binary=str(self.launcher),
            model_path=str(model),
            mmproj_path=str(mmproj),
            device_mode="auto",
        )
        auto_srv.port = 12345
        auto_srv.api_key = "ephemeral"
        auto_cmd = auto_srv.build_command()
        for flag in ("--offline", "--no-webui", "--log-disable", "--ctx-size", "--parallel", "--cache-ram", "--reasoning"):
            self.assertIn(flag, auto_cmd)
        self.assertEqual(auto_cmd[auto_cmd.index("--ctx-size") + 1], "8192")
        self.assertEqual(auto_cmd[auto_cmd.index("--parallel") + 1], "1")
        self.assertEqual(auto_cmd[auto_cmd.index("--cache-ram") + 1], "0")
        self.assertEqual(auto_cmd[auto_cmd.index("--reasoning") + 1], "off")
        self.assertNotIn("--device", auto_cmd)

        cpu_srv = ManagedLlamaServer(
            server_binary=str(self.launcher),
            model_path=str(model),
            mmproj_path=str(mmproj),
            device_mode="cpu",
        )
        cpu_srv.port = 12346
        cpu_srv.api_key = "ephemeral"
        cpu_cmd = cpu_srv.build_command()
        self.assertEqual(cpu_cmd[cpu_cmd.index("--device") + 1], "none")
        self.assertEqual(cpu_cmd[cpu_cmd.index("--n-gpu-layers") + 1], "0")

    def test_offline_joint_verification_guards_and_stale_recheck(self):
        # Intent: LEA-32 steps 7 & 8 — require /props audio, marker + both spoken values, and recheck on file change.
        model_dir = self.data_dir / "models" / "gemma-4" / GEMMA_E4B_REVISION
        model_dir.mkdir(parents=True, exist_ok=True)
        model = model_dir / "gemma-4-E4B_q4_0-it.gguf"
        mmproj = model_dir / "gemma-4-E4B-it-mmproj.gguf"
        model.write_bytes(b"MODEL-BYTES")
        mmproj.write_bytes(b"MMPROJ-BYTES")

        captured = {}

        class FakeStandinClient:
            def __init__(self, reply_mode: str):
                self.reply_mode = reply_mode

            def analyze_clip(self, *, clip, wav_bytes, prompt_text, cancel_event=None):
                captured["prompt"] = prompt_text
                captured["wav_len"] = len(wav_bytes)
                # Confirm spoken values are withheld from prompt text.
                self.assert_not_spoken_in_prompt = prompt_text
                m = re.search(r"CHECK-[0-9A-F]{8}", prompt_text)
                marker = m.group(0) if m else ""
                if self.reply_mode == "pass":
                    return {"marker": marker, "values": ["two", "five"]}
                if self.reply_mode == "text_only":
                    return {"marker": marker, "values": []}
                return {"marker": "WRONG-MARKER", "values": ["two", "five"]}

        # 1. Text-only reply must fail and NOT mark Ready.
        with self.assertRaisesRegex(AudioNotesError, "spoken matrix values"):
            verify_local_gemma_readiness(
                data_dir=self.data_dir,
                model_path=str(model),
                mmproj_path=str(mmproj),
                llama_server_bin=str(self.launcher),
                audio_client_factory=lambda **_kw: FakeStandinClient("text_only"),
            )
        self.assertFalse(
            find_local_gemma_status(
                model_path=str(model),
                mmproj_path=str(mmproj),
                llama_server_bin=str(self.launcher),
                data_dir=self.data_dir,
            )["ready"]
        )

        # 2. Wrong marker must fail.
        with self.assertRaisesRegex(AudioNotesError, "text marker"):
            verify_local_gemma_readiness(
                data_dir=self.data_dir,
                model_path=str(model),
                mmproj_path=str(mmproj),
                llama_server_bin=str(self.launcher),
                audio_client_factory=lambda **_kw: FakeStandinClient("wrong_marker"),
            )

        # 3. Passing reply with both spoken values and exact marker marks Ready.
        rec = verify_local_gemma_readiness(
            data_dir=self.data_dir,
            model_path=str(model),
            mmproj_path=str(mmproj),
            llama_server_bin=str(self.launcher),
            audio_client_factory=lambda **_kw: FakeStandinClient("pass"),
        )
        self.assertEqual(rec["state"], "passed")
        self.assertNotIn("two and five", captured["prompt"].lower())
        self.assertGreater(captured["wav_len"], 1000)

        st_ok = find_local_gemma_status(
            model_path=str(model),
            mmproj_path=str(mmproj),
            llama_server_bin=str(self.launcher),
            data_dir=self.data_dir,
        )
        self.assertTrue(st_ok["ready"])
        self.assertEqual(st_ok["model_label"], GEMMA_E4B_MODEL_LABEL)

        # 4. Changing model bytes invalidates Ready (stale fingerprint).
        model.write_bytes(b"MODEL-BYTES-CHANGED")
        st_stale = find_local_gemma_status(
            model_path=str(model),
            mmproj_path=str(mmproj),
            llama_server_bin=str(self.launcher),
            data_dir=self.data_dir,
        )
        self.assertFalse(st_stale["ready"])
        self.assertEqual(st_stale["verification_state"], "stale")

        # 5. Backend guard blocks unverified/stale real local_gemma Notes runs.
        lib = Library(self.data_dir)
        vault = AccountVault(self.root / "vault")
        math = next(c for c in lib.catalog() if c["course"] == "MATH 301")
        preview = prepare_notes_consent_preview(
            lib,
            math["id"],
            {},
            mode="notes",
            account_id="local_gemma",
            provider="local_gemma",
            model=GEMMA_E4B_MODEL_LABEL,
        )
        with self.assertRaisesRegex(AudioNotesError, "changed since the last offline check"):
            run_study_notes(
                lib,
                vault,
                math["id"],
                mode="notes",
                account_id="local_gemma",
                approved_sha256=preview.sha256,
                expected_provider="local_gemma",
                expected_model=GEMMA_E4B_MODEL_LABEL,
                voice_permission_confirmed=True,
                gemma_model_path=str(model),
                gemma_mmproj_path=str(mmproj),
                llama_server_bin=str(self.launcher),
            )
        # No sample notes were saved to DB.
        self.assertIsNone(lib.study_notes(math["id"]))

    def test_model_identity_binds_to_consent_digest(self):
        # Intent: LEA-32 step 8 — bind actual model identity to consent and invalidate stale previews.
        managed_label = pair_model_label(
            f"/tmp/models/gemma-4/{GEMMA_E4B_REVISION}/gemma-4-E4B_q4_0-it.gguf"
        )
        manual_label = pair_model_label("/home/user/custom/my-e4b.gguf")
        self.assertEqual(managed_label, GEMMA_E4B_MODEL_LABEL)
        self.assertIn("manual", manual_label)
        self.assertIn("my-e4b.gguf", manual_label)

        lib = Library(self.data_dir)
        math = next(c for c in lib.catalog() if c["course"] == "MATH 301")
        preview = prepare_notes_consent_preview(
            lib,
            math["id"],
            {},
            mode="notes",
            account_id="local_gemma",
            provider="local_gemma",
            model=managed_label,
        )
        with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
            verify_consent_digest(
                math["id"],
                preview.outgoing_text,
                preview.sha256,
                account_id="local_gemma",
                provider="local_gemma",
                model=manual_label,
                mode="notes",
                audio_clips=preview.audio_clips,
                excluded_ranges=preview.excluded_ranges,
            )


if __name__ == "__main__":
    unittest.main()
