"""Tests for the pinned Gemma 4 E4B IT QAT Q4_0 downloader, recovery, and offline verification."""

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
from unittest.mock import patch

from lecture_atlas.audio_notes import (
    AudioNotesError,
    ManagedLlamaServer,
    find_local_gemma_status,
    load_verification_record,
    pair_model_label,
    verify_local_gemma_readiness,
)
from lecture_atlas.gemma_download import (
    ALLOWED_REDIRECT_HOSTS,
    FREE_SPACE_BUFFER_BYTES,
    GEMMA_E4B_FILES,
    GEMMA_E4B_LICENSE,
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


def _start_file_server(
    payloads: dict[str, bytes],
    *,
    host: str = "127.0.0.1",
    ignore_range: bool = False,
    etag: str | None = '"v1"',
    redirect_to: str = "",
    bad_range_end: bool = False,
):
    requests_log: list[dict] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            name = self.path.lstrip("/").split("?", 1)[0]
            requests_log.append(
                {
                    "path": self.path,
                    "host": self.headers.get("Host"),
                    "range": self.headers.get("Range"),
                    "if_range": self.headers.get("If-Range"),
                    "auth": self.headers.get("Authorization"),
                }
            )
            if redirect_to:
                target = redirect_to.format(name=name) if "{name}" in redirect_to else redirect_to
                self.send_response(302)
                self.send_header("Location", target)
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
                end = (len(data) - 2) if bad_range_end else (len(data) - 1)
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
                self.send_header("Content-Length", str(len(body)))
                if etag is not None:
                    self.send_header("ETag", etag)
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            if etag is not None:
                self.send_header("ETag", etag)
            self.end_headers()
            self.wfile.write(data)

    server = ThreadingHTTPServer((host, 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://{host}:{server.server_port}", requests_log


def _start_standin_gemma_server(*, audio_ok: bool = True, reply_mode: str = "pass", on_request=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/health":
                self.send_response(200)
                self.end_headers()
                return
            if self.path == "/props":
                body = json.dumps({"modalities": {"audio": audio_ok}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if on_request:
                on_request(payload)
            content = payload["messages"][0]["content"]
            prompt = content[0]["text"]
            m = re.search(r"CHECK-[0-9A-F]{8}", prompt)
            marker = m.group(0) if m else ""
            replies = {
                "pass": {"marker": marker, "values": ["two", "five"]},
                "numeric": {"marker": marker, "values": [2, 5]},
                "text_only": {"marker": marker, "values": []},
                "decimal_25": {"marker": marker, "values": ["2.5", "2.5"]},
                "extra_guess": {"marker": marker, "values": ["two", "five", "six"]},
                "prose": {"marker": marker, "values": ["entries are two and five"]},
                "wrong_marker": {"marker": "WRONG-MARKER", "values": ["two", "five"]},
            }
            resp_obj = replies[reply_mode]
            body = json.dumps({"choices": [{"message": {"content": json.dumps(resp_obj)}}]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


class _StandinServerWrapper:
    def __init__(self, base_url: str, *, start_error: Exception | None = None, **kwargs):
        self.base_url = base_url
        self.api_key = "ephemeral-test-key"
        self.start_error = start_error
        self.stopped = False

    def start(self, cancel_event=None):
        if self.start_error is not None:
            raise self.start_error
        return self.base_url

    def stop(self):
        self.stopped = True


class GemmaDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.launcher = _make_fake_launcher(self.root)
        self.data_dir = self.root / "data"

    def tearDown(self):
        self.tmp.cleanup()

    def test_pinned_e4b_manifest_exact_values_and_no_12b(self):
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

    def test_two_origin_redirect_rewrites_host_and_drops_auth(self):
        manifest, payloads = _make_manifest_and_payloads()
        cdn_srv, cdn_url, cdn_reqs = _start_file_server(payloads, host="127.0.0.1")
        hub_srv, hub_url, _ = _start_file_server(
            payloads, host="127.0.0.1", redirect_to=f"{cdn_url.replace('127.0.0.1', 'localhost')}/{{name}}"
        )
        try:
            dl = GemmaDownloader(
                self.data_dir,
                manifest=manifest,
                base_url=hub_url,
                allowed_hosts=frozenset({"127.0.0.1", "localhost"}),
                allow_http_loopback=True,
                buffer_bytes=1024,
                chunk_bytes=256,
                free_space_fn=lambda _p: 100 * 1024,
            )
            status = dl.download(llama_server_bin=str(self.launcher))
        finally:
            hub_srv.shutdown()
            hub_srv.server_close()
            cdn_srv.shutdown()
            cdn_srv.server_close()

        self.assertTrue(status["installed"])
        self.assertEqual(len(cdn_reqs), 2)
        for req in cdn_reqs:
            self.assertTrue(req["host"].startswith("localhost:"))
            self.assertIsNone(req["auth"])

    def test_bad_redirect_and_signed_url_scrubbing(self):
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

    def test_symlink_hardlink_fifo_and_concurrent_install_refused(self):
        manifest, _ = _make_manifest_and_payloads()
        dl = GemmaDownloader(self.data_dir, manifest=manifest, buffer_bytes=1024)
        dl.staging_dir.mkdir(parents=True, exist_ok=True)
        outside = self.root / "outside.bin"
        outside.write_bytes(b"outside")
        (dl.staging_dir / f"{manifest[0].filename}.part").symlink_to(outside)
        with self.assertRaisesRegex(GemmaDownloadError, "symlink"):
            dl.download(llama_server_bin=str(self.launcher))

        dl_hl = GemmaDownloader(self.data_dir / "hl", manifest=manifest, buffer_bytes=1024, free_space_fn=lambda _p: 100 * 1024)
        dl_hl.staging_dir.mkdir(parents=True, exist_ok=True)
        victim = self.root / "victim.bin"
        victim.write_bytes(b"keep-me")
        os.link(victim, dl_hl.staging_dir / f"{manifest[0].filename}.part")
        dl_hl.state_path.write_text(json.dumps({"revision": GEMMA_E4B_REVISION, "state": "paused", "files": {}}))
        with self.assertRaisesRegex(GemmaDownloadError, "hard-linked"):
            dl_hl.download(llama_server_bin=str(self.launcher))
        self.assertEqual(victim.read_bytes(), b"keep-me")

        dl_fifo = GemmaDownloader(self.data_dir / "fifo", manifest=manifest, buffer_bytes=1024, free_space_fn=lambda _p: 100 * 1024)
        dl_fifo.staging_dir.mkdir(parents=True, exist_ok=True)
        os.mkfifo(dl_fifo.staging_dir / f"{manifest[0].filename}.part")
        os.mkfifo(dl_fifo.state_path)
        st_fifo = dl_fifo.status(llama_server_bin=str(self.launcher))
        self.assertEqual(st_fifo["state"], "not_installed")
        with self.assertRaisesRegex(GemmaDownloadError, "non-regular"):
            dl_fifo.download(llama_server_bin=str(self.launcher))

        dl2 = GemmaDownloader(self.data_dir / "other", manifest=manifest, buffer_bytes=1024)
        dl2.root_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(dl2.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(GemmaDownloadError, "already installing"):
                dl2.download(llama_server_bin=str(self.launcher))
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_cancel_preserves_partial_and_resume_validator_rules(self):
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

        noval_srv, noval_url, _ = _start_file_server(payloads, etag=None)
        dl_nv = GemmaDownloader(
            self.data_dir / "nv",
            manifest=manifest,
            base_url=noval_url,
            allowed_hosts=frozenset({"127.0.0.1"}),
            allow_http_loopback=True,
            buffer_bytes=1024,
            free_space_fn=lambda _p: 100 * 1024,
        )
        dl_nv.staging_dir.mkdir(parents=True, exist_ok=True)
        (dl_nv.staging_dir / f"{manifest[0].filename}.part").write_bytes(payloads[manifest[0].filename][:100])
        dl_nv.state_path.write_text(
            json.dumps({"revision": GEMMA_E4B_REVISION, "state": "paused", "files": {manifest[0].filename: {"validator": '"etag-abc"'}}})
        )
        try:
            with self.assertRaisesRegex(GemmaDownloadError, "validator missing"):
                dl_nv.download(llama_server_bin=str(self.launcher))
        finally:
            noval_srv.shutdown()
            noval_srv.server_close()

        bad_rng_srv, bad_rng_url, _ = _start_file_server(payloads, etag='"etag-abc"', bad_range_end=True)
        dl_br = GemmaDownloader(
            self.data_dir / "br",
            manifest=manifest,
            base_url=bad_rng_url,
            allowed_hosts=frozenset({"127.0.0.1"}),
            allow_http_loopback=True,
            buffer_bytes=1024,
            free_space_fn=lambda _p: 100 * 1024,
        )
        dl_br.staging_dir.mkdir(parents=True, exist_ok=True)
        (dl_br.staging_dir / f"{manifest[0].filename}.part").write_bytes(payloads[manifest[0].filename][:100])
        dl_br.state_path.write_text(
            json.dumps({"revision": GEMMA_E4B_REVISION, "state": "paused", "files": {manifest[0].filename: {"validator": '"etag-abc"'}}})
        )
        try:
            with self.assertRaisesRegex(GemmaDownloadError, "Resume range mismatch"):
                dl_br.download(llama_server_bin=str(self.launcher))
        finally:
            bad_rng_srv.shutdown()
            bad_rng_srv.server_close()

    def test_range_ignored_restarts_cleanly_and_clears_stale_validator(self):
        manifest, payloads = _make_manifest_and_payloads()
        server, base_url, _ = _start_file_server(payloads, ignore_range=True, etag=None)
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
            dl.staging_dir.mkdir(parents=True, exist_ok=True)
            (dl.staging_dir / f"{manifest[0].filename}.part").write_bytes(b"OLD-PARTIAL" * 20)
            dl.state_path.write_text(
                json.dumps(
                    {
                        "revision": GEMMA_E4B_REVISION,
                        "state": "paused",
                        "files": {manifest[0].filename: {"validator": '"stale-etag"', "downloaded_bytes": 220}},
                    }
                ),
                encoding="utf-8",
            )

            def pause_after_chunk(prog):
                if prog["state"] == "downloading" and prog["file_downloaded"] >= 256:
                    cancel.set()

            paused = dl.download(
                llama_server_bin=str(self.launcher),
                cancel_event=cancel,
                progress_callback=pause_after_chunk,
            )
            self.assertEqual(paused["state"], "paused")
            # Observe persisted state before publication removes download_state.json.
            persisted = json.loads(dl.state_path.read_text(encoding="utf-8"))
            self.assertEqual(persisted["files"][manifest[0].filename]["validator"], "")
            self.assertEqual(persisted["files"][manifest[0].filename]["downloaded_bytes"], 256)

            status = dl.download(llama_server_bin=str(self.launcher))
        finally:
            server.shutdown()
            server.server_close()

        self.assertTrue(status["installed"])
        self.assertEqual((dl.dest_dir / manifest[0].filename).read_bytes(), payloads[manifest[0].filename])

    def test_corrupt_bytes_same_size_replacement_and_atomic_publish_failure(self):
        manifest, payloads = _make_manifest_and_payloads()
        tampered = dict(payloads)
        name = manifest[0].filename
        tampered[name] = b"X" + payloads[name][1:]
        manual_model = self.root / "manual_e4b.gguf"
        manual_model.write_bytes(b"MANUAL-MODEL")
        cfg_path = self.data_dir / "gemma_config.json"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(json.dumps({"model_path": str(manual_model), "mmproj_path": ""}), encoding="utf-8")

        server, base_url, _ = _start_file_server(tampered)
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
        self.assertFalse(dl.dest_dir.exists())
        dl.discard_partials()
        self.assertFalse(dl.staging_dir.exists())
        self.assertTrue(manual_model.is_file())
        self.assertEqual(manual_model.read_bytes(), b"MANUAL-MODEL")
        self.assertTrue(cfg_path.is_file())

        good_srv, good_url, _ = _start_file_server(payloads)
        try:
            dl_good = GemmaDownloader(
                self.data_dir / "pub",
                manifest=manifest,
                base_url=good_url,
                allowed_hosts=frozenset({"127.0.0.1"}),
                allow_http_loopback=True,
                buffer_bytes=1024,
                free_space_fn=lambda _p: 100 * 1024,
            )
            dl_good.dest_dir.mkdir(parents=True, exist_ok=True)
            sentinel = dl_good.dest_dir / name
            sentinel.write_bytes(b"Z" * len(payloads[name]))
            unrelated = dl_good.dest_dir / "user-notes.txt"
            unrelated.write_text("keep")
            with self.assertRaisesRegex(GemmaDownloadError, "unexpected entry"):
                dl_good.download(llama_server_bin=str(self.launcher))
            self.assertTrue(unrelated.is_file())
            self.assertTrue((dl_good.staging_dir / f"{name}.part").is_file())
            unrelated.unlink()

            real_replace = os.replace

            def fail_publish_swap(src, dst):
                if Path(dst) == dl_good.dest_dir and ".ready-" in str(src):
                    raise OSError("simulated swap failure")
                return real_replace(src, dst)

            with patch("lecture_atlas.gemma_download.os.replace", side_effect=fail_publish_swap):
                with self.assertRaisesRegex(GemmaDownloadError, "publish verified files"):
                    dl_good.download(llama_server_bin=str(self.launcher))
            self.assertTrue(sentinel.is_file())
            self.assertEqual(sentinel.read_bytes(), b"Z" * len(payloads[name]))
            self.assertFalse((dl_good.dest_dir / manifest[1].filename).exists())
            self.assertTrue((dl_good.staging_dir / f"{name}.part").is_file())

            good_dl = GemmaDownloader(
                self.data_dir / "repair",
                manifest=manifest,
                base_url=good_url,
                allowed_hosts=frozenset({"127.0.0.1"}),
                allow_http_loopback=True,
                buffer_bytes=1024,
                chunk_bytes=256,
                free_space_fn=lambda _p: 100 * 1024,
            )
            good_dl.download(llama_server_bin=str(self.launcher))
            corrupt_path = good_dl.dest_dir / name
            corrupt_path.write_bytes(b"Z" * len(payloads[name]))
            with patch("lecture_atlas.audio_notes.GemmaDownloader") as dl_cls:
                dl_cls.side_effect = lambda d, **kw: GemmaDownloader(d, manifest=manifest, **kw)
                with self.assertRaisesRegex(AudioNotesError, "SHA-256"):
                    verify_local_gemma_readiness(
                        data_dir=self.data_dir / "repair",
                        model_path=str(corrupt_path),
                        mmproj_path=str(good_dl.dest_dir / manifest[1].filename),
                        llama_server_bin=str(self.launcher),
                    )
            st_after = good_dl.status(llama_server_bin=str(self.launcher))
            self.assertFalse(st_after["installed"])
            self.assertTrue(st_after["integrity_failed"])
            self.assertEqual(st_after["state"], "failed")

            cancel_repair = Event()

            def pause_repair(prog):
                if prog["state"] == "downloading" and prog["file_downloaded"] >= 256:
                    cancel_repair.set()

            paused_repair = good_dl.download(
                llama_server_bin=str(self.launcher),
                cancel_event=cancel_repair,
                progress_callback=pause_repair,
            )
            # Check persisted failure state from a fresh instance after a partial chunk and before discard.
            self.assertFalse(paused_repair["installed"])
            self.assertTrue(paused_repair["has_partials"])
            self.assertTrue(paused_repair["integrity_failed"])
            self.assertEqual(paused_repair["state"], "paused")

            mid_dl = GemmaDownloader(
                self.data_dir / "repair",
                manifest=manifest,
                base_url=good_url,
                allowed_hosts=frozenset({"127.0.0.1"}),
                allow_http_loopback=True,
                buffer_bytes=1024,
                free_space_fn=lambda _p: 100 * 1024,
            )
            st_mid = mid_dl.status(llama_server_bin=str(self.launcher))
            self.assertFalse(st_mid["installed"])
            self.assertTrue(st_mid["integrity_failed"])
            self.assertTrue(st_mid["has_partials"])

            after_discard = mid_dl.discard_partials()
            self.assertFalse(after_discard["installed"])
            self.assertTrue(after_discard["integrity_failed"])
            self.assertEqual(after_discard["state"], "failed")

            fresh_dl = GemmaDownloader(
                self.data_dir / "repair",
                manifest=manifest,
                base_url=good_url,
                allowed_hosts=frozenset({"127.0.0.1"}),
                allow_http_loopback=True,
                buffer_bytes=1024,
                free_space_fn=lambda _p: 100 * 1024,
            )
            self.assertFalse(fresh_dl.status(llama_server_bin=str(self.launcher))["installed"])
            self.assertTrue(fresh_dl.status(llama_server_bin=str(self.launcher))["integrity_failed"])

            corrupt_path.write_bytes(payloads[name])
            cleared = fresh_dl.download(llama_server_bin=str(self.launcher))
            self.assertTrue(cleared["installed"])
            self.assertFalse(cleared["integrity_failed"])

            dir_dl = GemmaDownloader(
                self.data_dir / "dir_clash",
                manifest=manifest,
                base_url=good_url,
                allowed_hosts=frozenset({"127.0.0.1"}),
                allow_http_loopback=True,
                buffer_bytes=1024,
                free_space_fn=lambda _p: 100 * 1024,
            )
            clash_dir = dir_dl.dest_dir / name
            clash_dir.mkdir(parents=True, exist_ok=True)
            nested = clash_dir / "keep.txt"
            nested.write_text("do-not-delete")
            with self.assertRaisesRegex(GemmaDownloadError, "non-regular"):
                dir_dl.download(llama_server_bin=str(self.launcher))
            self.assertTrue(nested.is_file())

            meta_dl = GemmaDownloader(
                self.data_dir / "bad_meta",
                manifest=manifest,
                base_url=good_url,
                allowed_hosts=frozenset({"127.0.0.1"}),
                allow_http_loopback=True,
                buffer_bytes=1024,
                free_space_fn=lambda _p: 100 * 1024,
            )
            meta_dl.staging_dir.mkdir(parents=True, exist_ok=True)
            meta_dl.state_path.write_text(
                json.dumps({"revision": GEMMA_E4B_REVISION, "state": "paused", "files": {name: 123}}),
                encoding="utf-8",
            )
            self.assertTrue(meta_dl.download(llama_server_bin=str(self.launcher))["installed"])

            corrupt_path.write_bytes(b"Z" * len(payloads[name]))
            repaired = fresh_dl.download(llama_server_bin=str(self.launcher))
            self.assertTrue(repaired["installed"])
            self.assertFalse(repaired["integrity_failed"])
            ok2, _ = fresh_dl.verify_installed_integrity()
            self.assertTrue(ok2)
        finally:
            good_srv.shutdown()
            good_srv.server_close()

    def test_managed_server_flags_cpu_retry_and_thinking_off(self):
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

    def test_offline_joint_verification_real_props_and_ambiguous_replies(self):
        model = self.root / "manual_model.gguf"
        mmproj = self.root / "manual_mmproj.gguf"
        model.write_bytes(b"MODEL-BYTES")
        mmproj.write_bytes(b"MMPROJ-BYTES")

        captured = []

        wrappers: list[_StandinServerWrapper] = []

        def make_wrapper(url, *, start_error=None):
            w = _StandinServerWrapper(url, start_error=start_error)
            wrappers.append(w)
            return w

        no_audio_srv, no_audio_url = _start_standin_gemma_server(audio_ok=False, reply_mode="pass")
        try:
            with self.assertRaisesRegex(AudioNotesError, "audio"):
                verify_local_gemma_readiness(
                    data_dir=self.data_dir,
                    model_path=str(model),
                    mmproj_path=str(mmproj),
                    llama_server_bin=str(self.launcher),
                    server_factory=lambda **_kw: make_wrapper(no_audio_url),
                )
        finally:
            no_audio_srv.shutdown()
            no_audio_srv.server_close()
        self.assertTrue(all(w.stopped for w in wrappers))

        for bad_mode in ("text_only", "decimal_25", "extra_guess", "prose", "wrong_marker"):
            srv, url = _start_standin_gemma_server(audio_ok=True, reply_mode=bad_mode)
            try:
                with self.assertRaises(AudioNotesError):
                    verify_local_gemma_readiness(
                        data_dir=self.data_dir,
                        model_path=str(model),
                        mmproj_path=str(mmproj),
                        llama_server_bin=str(self.launcher),
                        server_factory=lambda **_kw: make_wrapper(url),
                    )
            finally:
                srv.shutdown()
                srv.server_close()
            self.assertFalse(
                find_local_gemma_status(
                    model_path=str(model),
                    mmproj_path=str(mmproj),
                    llama_server_bin=str(self.launcher),
                    data_dir=self.data_dir,
                )["ready"]
            )
        self.assertTrue(all(w.stopped for w in wrappers))

        ok_srv, ok_url = _start_standin_gemma_server(
            audio_ok=True, reply_mode="pass", on_request=captured.append
        )
        try:
            rec = verify_local_gemma_readiness(
                data_dir=self.data_dir,
                model_path=str(model),
                mmproj_path=str(mmproj),
                llama_server_bin=str(self.launcher),
                server_factory=lambda **_kw: make_wrapper(ok_url),
            )
            self.assertEqual(rec["state"], "passed")
            prompt_text = captured[0]["messages"][0]["content"][0]["text"]
            self.assertFalse(re.search(r"\b(?:two|five|2|5)\b", prompt_text.lower()))
            self.assertFalse(captured[0]["chat_template_kwargs"]["enable_thinking"])
            self.assertEqual(captured[0]["messages"][0]["content"][1]["type"], "input_audio")

            orig_st = model.stat()
            repl = self.root / "replacement_model.gguf"
            repl.write_bytes(b"X" * len(b"MODEL-BYTES"))
            os.utime(repl, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
            os.replace(repl, model)
            st_repl = find_local_gemma_status(
                model_path=str(model),
                mmproj_path=str(mmproj),
                llama_server_bin=str(self.launcher),
                data_dir=self.data_dir,
            )
            self.assertFalse(st_repl["ready"])
            self.assertEqual(st_repl["verification_state"], "stale")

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
                model=pair_model_label(str(model), str(mmproj)),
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
                    expected_model=pair_model_label(str(model), str(mmproj)),
                    voice_permission_confirmed=True,
                    gemma_model_path=str(model),
                    gemma_mmproj_path=str(mmproj),
                    llama_server_bin=str(self.launcher),
                )
            self.assertIsNone(lib.study_notes(math["id"]))

            cancel = Event()
            cancel.set()
            with self.assertRaisesRegex(AudioNotesError, "cancelled"):
                verify_local_gemma_readiness(
                    data_dir=self.data_dir,
                    model_path=str(model),
                    mmproj_path=str(mmproj),
                    llama_server_bin=str(self.launcher),
                    cancel_event=cancel,
                    server_factory=lambda **_kw: make_wrapper(ok_url),
                )
            self.assertFalse(
                find_local_gemma_status(
                    model_path=str(model),
                    mmproj_path=str(mmproj),
                    llama_server_bin=str(self.launcher),
                    data_dir=self.data_dir,
                )["ready"]
            )

            verify_local_gemma_readiness(
                data_dir=self.data_dir,
                model_path=str(model),
                mmproj_path=str(mmproj),
                llama_server_bin=str(self.launcher),
                server_factory=lambda **_kw: make_wrapper(ok_url),
            )
            with self.assertRaisesRegex(AudioNotesError, "launcher crashed"):
                verify_local_gemma_readiness(
                    data_dir=self.data_dir,
                    model_path=str(model),
                    mmproj_path=str(mmproj),
                    llama_server_bin=str(self.launcher),
                    server_factory=lambda **_kw: make_wrapper(ok_url, start_error=OSError("launcher crashed")),
                )
            self.assertFalse(
                find_local_gemma_status(
                    model_path=str(model),
                    mmproj_path=str(mmproj),
                    llama_server_bin=str(self.launcher),
                    data_dir=self.data_dir,
                )["ready"]
            )
            self.assertTrue(all(w.stopped for w in wrappers))

            link_model = self.root / "linked_model.gguf"
            link_model.symlink_to(model)
            st_link = find_local_gemma_status(
                model_path=str(link_model),
                mmproj_path=str(mmproj),
                llama_server_bin=str(self.launcher),
                data_dir=self.data_dir,
            )
            self.assertTrue(st_link["files_present"])

            managed_dir = self.data_dir / "models" / "gemma-4" / GEMMA_E4B_REVISION
            managed_dir.mkdir(parents=True, exist_ok=True)
            ext_link = managed_dir / "gemma-4-E4B_q4_0-it.gguf"
            ext_link.symlink_to(model)
            with self.assertRaisesRegex(AudioNotesError, "symlink"):
                verify_local_gemma_readiness(
                    data_dir=self.data_dir,
                    model_path=str(ext_link),
                    mmproj_path=str(mmproj),
                    llama_server_bin=str(self.launcher),
                )
        finally:
            ok_srv.shutdown()
            ok_srv.server_close()

    def test_per_pair_records_and_projector_switch_rejects_stale_approval(self):
        m1 = self.root / "m1.gguf"
        mm1 = self.root / "mm1.gguf"
        mm2 = self.root / "mm2.gguf"
        m1.write_bytes(b"MODEL-1")
        mm1.write_bytes(b"MMPROJ-1")
        mm2.write_bytes(b"MMPROJ-2")

        ok_srv, ok_url = _start_standin_gemma_server(audio_ok=True, reply_mode="pass")
        bad_srv, bad_url = _start_standin_gemma_server(audio_ok=False, reply_mode="pass")
        try:
            verify_local_gemma_readiness(
                data_dir=self.data_dir,
                model_path=str(m1),
                mmproj_path=str(mm1),
                llama_server_bin=str(self.launcher),
                server_factory=lambda **_kw: _StandinServerWrapper(ok_url),
            )
            with self.assertRaises(AudioNotesError):
                verify_local_gemma_readiness(
                    data_dir=self.data_dir,
                    model_path=str(m1),
                    mmproj_path=str(mm2),
                    llama_server_bin=str(self.launcher),
                    server_factory=lambda **_kw: _StandinServerWrapper(bad_url),
                )
            st1 = find_local_gemma_status(
                model_path=str(m1),
                mmproj_path=str(mm1),
                llama_server_bin=str(self.launcher),
                data_dir=self.data_dir,
            )
            self.assertTrue(st1["ready"])

            verify_local_gemma_readiness(
                data_dir=self.data_dir,
                model_path=str(m1),
                mmproj_path=str(mm2),
                llama_server_bin=str(self.launcher),
                server_factory=lambda **_kw: _StandinServerWrapper(ok_url),
            )
            lib = Library(self.data_dir)
            vault = AccountVault(self.root / "vault")
            math = next(c for c in lib.catalog() if c["course"] == "MATH 301")
            label_1 = pair_model_label(str(m1), str(mm1))
            label_2 = pair_model_label(str(m1), str(mm2))
            self.assertNotEqual(label_1, label_2)

            preview = prepare_notes_consent_preview(
                lib,
                math["id"],
                {},
                mode="notes",
                account_id="local_gemma",
                provider="local_gemma",
                model=label_1,
            )
            with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
                run_study_notes(
                    lib,
                    vault,
                    math["id"],
                    mode="notes",
                    account_id="local_gemma",
                    approved_sha256=preview.sha256,
                    expected_provider="local_gemma",
                    expected_model=label_1,
                    voice_permission_confirmed=True,
                    gemma_model_path=str(m1),
                    gemma_mmproj_path=str(mm2),
                    llama_server_bin=str(self.launcher),
                )
            self.assertIsNotNone(load_verification_record(self.data_dir, fingerprint=st1["fingerprint"]))
        finally:
            ok_srv.shutdown()
            ok_srv.server_close()
            bad_srv.shutdown()
            bad_srv.server_close()


if __name__ == "__main__":
    unittest.main()
