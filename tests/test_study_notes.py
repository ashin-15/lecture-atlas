"""Tests for LEA-24 notes-first study documents, paired local audio+transcript Gemma 4 E4B transport,
redaction across both media, coverage tracking, recovery, and revision material.
"""

from __future__ import annotations

import base64
import io
import json
import math
import struct
import tempfile
import unittest
import urllib.request
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Event, Thread

from lecture_atlas.audio_notes import (
    GEMMA_MAX_CLIP_SECONDS,
    AudioNotesError,
    LocalGemmaAudioClient,
    ManagedLlamaServer,
    compute_coverage,
    derive_excluded_audio_ranges,
    extract_clip_wav_bytes,
    find_local_gemma_status,
    merge_clip_results,
    plan_audio_clips,
    probe_audio_capability,
)
from lecture_atlas.library import Library
from lecture_atlas.mapper import (
    prepare_notes_consent_preview,
    run_study_notes,
    validate_study_notes,
)
from lecture_atlas.redaction import RedactionOptions
from lecture_atlas.server import serve
from lecture_atlas.vault import AccountMeta, AccountVault


def _write_tone_wav(path: Path, duration_seconds: float, freq: float = 440.0, rate: int = 16000) -> None:
    total_frames = int(round(duration_seconds * rate))
    buf = bytearray()
    for n in range(total_frames):
        sample = int(8000 * math.sin(2.0 * math.pi * freq * n / rate))
        buf.extend(struct.pack("<h", sample))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(bytes(buf))


SIMPLE_FOURIER_AST = {
    "expr": {
        "type": "mrow",
        "items": [
            {"type": "mi", "value": "S"},
            {"type": "parens", "inner": {"type": "mi", "value": "x"}},
            {"type": "mo", "value": "="},
            {
                "type": "mfrac",
                "num": {
                    "type": "mrow",
                    "items": [
                        {"type": "mi", "value": "f"},
                        {"type": "parens", "inner": {"type": "msup", "base": {"type": "mi", "value": "x"}, "sup": {"type": "mo", "value": "−"}}},
                        {"type": "mo", "value": "+"},
                        {"type": "mi", "value": "f"},
                        {"type": "parens", "inner": {"type": "msup", "base": {"type": "mi", "value": "x"}, "sup": {"type": "mo", "value": "+"}}},
                    ],
                },
                "den": {"type": "mn", "value": "2"},
            },
        ],
    },
    "text": "S(x) = [f(x−) + f(x+)] / 2",
    "spoken": "S of x equals f of x minus plus f of x plus over 2",
    "boxed": True,
}


class StudyNotesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.library = Library(self.root / "lib")
        self.vault = AccountVault(self.root / "vault")
        catalog = self.library.catalog()
        self.hist = next(c for c in catalog if c["course"] == "HIST 204")
        self.hist_passages = self.library.passages(self.hist["id"])
        self.math = next(c for c in catalog if c["course"] == "MATH 301")
        self.math_passages = self.library.passages(self.math["id"])

    def tearDown(self):
        self.tmp.cleanup()

    def test_joint_request_sends_actual_wav_bytes_and_aligned_transcript_and_blocks_before_approval(self):
        # Intent: LEA-24 / card-fm-12-5b2f88 pair actual audio clip bytes with aligned transcript in the same request.
        captured_requests = []

        class MockGemma(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/props":
                    body = json.dumps({"modalities": {"audio": True}}).encode("utf-8")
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
                captured_requests.append(payload)
                p0, p2, p3 = self.math_passages[0], self.math_passages[2], self.math_passages[3]
                reply = {
                    "concepts": [
                        {
                            "title": "Symmetric matrix eigenvalues",
                            "summary": "Real eigenvalues and missing proof step.",
                            "kind": "definition",
                            "spans": [{"passage_id": p0["id"], "quote": p0["text"]}],
                            "qualifications": [{"passage_id": p3["id"], "quote": p3["text"], "relation": "condition"}],
                            "gaps": [{"passage_id": p2["id"], "note": "Chalkboard proof not captured."}],
                        }
                    ],
                    "concept_relations": [
                        {"from": "Real eigenvalues", "to": "Rayleigh bound", "relation": "builds_on", "note": "Uses real spectrum."}
                    ],
                    "sections": [
                        {
                            "id": "sec-eigen",
                            "title": "Real eigenvalues and bounds",
                            "summary": "Keep missing proof explicit.",
                            "depends_on": [],
                            "items": [
                                {"kind": "definition", "text": "Symmetric matrix A has real eigenvalues.", "sources": [{"passage_id": p0["id"], "quote": p0["text"]}]},
                                {"kind": "gap", "text": "Chalkboard proof step was not captured.", "sources": [{"passage_id": p2["id"], "quote": "[Chalkboard proof not captured.]"}]},
                                {"kind": "caveat", "text": "Rayleigh quotient bound holds only when x is nonzero.", "sources": [{"passage_id": p3["id"], "quote": p3["text"]}]},
                            ],
                        }
                    ],
                    "formula_sheet": [],
                    "learning_checklist": [
                        {"id": "chk-1", "text": "Explain why x must be nonzero for the Rayleigh quotient.", "section_id": "sec-eigen", "sources": [{"passage_id": p3["id"], "quote": p3["text"]}]},
                        {"id": "chk-quiz", "text": "What is the eigenvalue of a diagonal matrix?", "section_id": "sec-eigen", "sources": [{"passage_id": p0["id"], "quote": p0["text"]}]},
                    ],
                }
                resp = json.dumps({"choices": [{"message": {"content": json.dumps(reply)}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        MockGemma.math_passages = self.math_passages
        server = HTTPServer(("127.0.0.1", 0), MockGemma)
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}"
            preview = prepare_notes_consent_preview(
                self.library,
                self.math["id"],
                {},
                mode="notes",
                account_id="local_gemma",
                provider="local_gemma",
                model="Gemma 4 E4B (local offline)",
            )
            self.assertEqual(len(preview.audio_clips), 1)
            self.assertEqual(len(captured_requests), 0)

            # Must refuse without affirmative voice permission.
            with self.assertRaisesRegex(ValueError, "affirmative permission"):
                run_study_notes(
                    self.library,
                    self.vault,
                    self.math["id"],
                    mode="notes",
                    account_id="local_gemma",
                    approved_sha256=preview.sha256,
                    expected_provider="local_gemma",
                    expected_model="Gemma 4 E4B (local offline)",
                    voice_permission_confirmed=False,
                    audio_client_factory=lambda: LocalGemmaAudioClient(endpoint),
                )
            self.assertEqual(len(captured_requests), 0)

            saved = run_study_notes(
                self.library,
                self.vault,
                self.math["id"],
                mode="notes",
                account_id="local_gemma",
                approved_sha256=preview.sha256,
                expected_provider="local_gemma",
                expected_model="Gemma 4 E4B (local offline)",
                voice_permission_confirmed=True,
                audio_client_factory=lambda: LocalGemmaAudioClient(endpoint),
            )
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(len(captured_requests), 1)
        content = captured_requests[0]["messages"][0]["content"]
        self.assertEqual(content[0]["type"], "text")
        self.assertIn("Rayleigh quotient", content[0]["text"])
        self.assertEqual(content[1]["type"], "input_audio")
        self.assertEqual(content[1]["input_audio"]["format"], "wav")
        raw_wav = base64.b64decode(content[1]["input_audio"]["data"])
        expected_wav = extract_clip_wav_bytes(
            self.library.audio(self.math["id"]),
            preview.audio_clips[0]["start"],
            preview.audio_clips[0]["end"],
        )
        self.assertEqual(raw_wav, expected_wav)

        # Checklist rejects question form ("What is ...?") while keeping statement form.
        checklist = saved["document"]["learning_checklist"]
        self.assertEqual(len(checklist), 1)
        self.assertEqual(checklist[0]["id"], "chk-1")
        self.assertTrue(saved["coverage"]["complete"])
        self.assertEqual(saved["version"], 1)

        # Matching concept map was saved atomically alongside study notes.
        cmap = self.library.concept_map(self.math["id"])
        self.assertIsNotNone(cmap)
        self.assertEqual(cmap["consent_sha256"], saved["consent_sha256"])

        # Checklist ticks persist locally for that version.
        ticked = self.library.set_checklist_tick(self.math["id"], "chk-1", True)
        self.assertTrue(ticked["checklist_state"].get("chk-1"))

        # Local HTTP server exposes study-notes/<id> offline.
        with serve(self.library) as base_url:
            with urllib.request.urlopen(f"{base_url}study-notes/{self.math['id']}", timeout=5) as resp:
                served_notes = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(served_notes["version"], 1)
        self.assertTrue(served_notes["checklist_state"].get("chk-1"))

    def test_redaction_excludes_matching_audio_intervals_and_blocks_ambiguous_cuts(self):
        # Intent: LEA-24 text redaction cannot remove voices, so matching audio intervals are excluded by default.
        wav_path = self.root / "lecture.wav"
        _write_tone_wav(wav_path, 40.0)
        passages = [
            {"id": 1, "start": 0.0, "end": 10.0, "text": "Intro to Fourier series.", "tag": ""},
            {"id": 2, "start": 10.0, "end": 18.0, "text": "Student: contact me at alice@example.com", "tag": ""},
            {"id": 3, "start": 18.0, "end": 40.0, "text": "Even functions satisfy f(-x) = f(x).", "tag": ""},
        ]
        opts = RedactionOptions(redact_qa=True, redact_emails=True)
        excluded, ambiguous = derive_excluded_audio_ranges(passages, opts, total_seconds=40.0)
        self.assertEqual(ambiguous, [])
        self.assertEqual(len(excluded), 1)
        self.assertEqual(excluded[0]["start"], 10.0)
        self.assertEqual(excluded[0]["end"], 18.0)

        clips = plan_audio_clips(wav_path, passages, excluded, max_clip_seconds=28.0, overlap_seconds=2.0)
        self.assertGreaterEqual(len(clips), 2)
        for clip in clips:
            self.assertLessEqual(clip["duration"], GEMMA_MAX_CLIP_SECONDS)
            # No clip may overlap the excluded interval [10.0, 18.0].
            self.assertTrue(clip["end"] <= 10.0 + 1e-4 or clip["start"] >= 18.0 - 1e-4)
            self.assertNotIn(2, clip["passage_ids"])

        # Untimed redacted passage blocks joint audio analysis as an ambiguous cut.
        bad_passages = [{"id": 9, "start": None, "end": None, "text": "Student: secret question", "tag": ""}]
        _, ambig = derive_excluded_audio_ranges(bad_passages, opts, total_seconds=40.0)
        self.assertTrue(ambig)

    def test_audio_only_change_invalidates_digest_and_conflict_keeps_transcript_unchanged(self):
        # Intent: LEA-24 approval binds to exact clip bytes; conflicts stay visibly unresolved without editing transcript.
        wav_a = self.root / "a.wav"
        _write_tone_wav(wav_a, 10.0, freq=440.0)
        passages = [{"id": 1, "start": 0.0, "end": 10.0, "text": "The coefficient has a plus sign.", "tag": ""}]
        clips_a = plan_audio_clips(wav_a, passages, [])
        _write_tone_wav(wav_a, 10.0, freq=660.0)
        clips_b = plan_audio_clips(wav_a, passages, [])
        self.assertNotEqual(clips_a[0]["sha256"], clips_b[0]["sha256"])

        raw = {
            "concepts": [
                {
                    "title": "Sign check",
                    "kind": "caveat",
                    "spans": [{"passage_id": 1, "quote": "The coefficient has a plus sign."}],
                }
            ],
            "sections": [
                {
                    "id": "sec-sign",
                    "title": "Coefficient sign",
                    "items": [
                        {
                            "kind": "conflict",
                            "text": "Audio sounds like minus while transcript reads plus.",
                            "sources": [{"passage_id": 1, "quote": "The coefficient has a plus sign."}],
                            "conflict": {
                                "transcript_reading": "plus sign",
                                "audio_reading": "minus sign",
                                "note": "Replay to verify before relying on the sign.",
                            },
                        }
                    ],
                }
            ],
            "conflicts": [
                {
                    "passage_id": 1,
                    "transcript_reading": "plus sign",
                    "audio_reading": "minus sign",
                    "note": "Check sign against recording.",
                }
            ],
        }
        doc, _ = validate_study_notes(raw, passages, 10.0, mode="notes")
        self.assertEqual(len(doc["conflicts"]), 1)
        self.assertEqual(doc["sections"][0]["items"][0]["kind"], "conflict")
        # Original passage text stays untouched.
        self.assertEqual(passages[0]["text"], "The coefficient has a plus sign.")

    def test_hour_long_timeline_clip_cap_overlap_and_final_short_clip(self):
        # Intent: LEA-24 Gemma 4 E4B 30s limit => at least 120 passes for an uninterrupted hour before overlap.
        clips = plan_audio_clips(
            None,
            [],
            [],
            total_seconds=3605.0,
            max_clip_seconds=28.0,
            overlap_seconds=2.0,
            compute_hashes=False,
        )
        self.assertGreaterEqual(len(clips), 120)
        self.assertTrue(all(c["duration"] <= GEMMA_MAX_CLIP_SECONDS for c in clips))
        self.assertEqual(clips[0]["start"], 0.0)
        self.assertEqual(clips[-1]["end"], 3605.0)
        self.assertLess(clips[-1]["duration"], 28.0)

        # Partial coverage (missing last clip) must NEVER be marked complete.
        partial_cov = compute_coverage(3605.0, [], clips, [c["clip_id"] for c in clips[:-1]])
        self.assertFalse(partial_cov["complete"])
        self.assertEqual(len(partial_cov["missing_ranges"]), 1)

        full_cov = compute_coverage(3605.0, [], clips, [c["clip_id"] for c in clips])
        self.assertTrue(full_cov["complete"])
        self.assertEqual(full_cov["missing_ranges"], [])

    def test_cancellation_and_missing_gemma_preserve_previous_saved_notes(self):
        # Intent: LEA-24 failed/cancelled runs never overwrite saved notes or download weights.
        status = find_local_gemma_status(model_path="", mmproj_path="", llama_server_bin="")
        self.assertFalse(status["ready"])
        self.assertIn("Gemma 4 E4B GGUF model file", status["missing"])
        self.assertIn("matching mmproj audio projector file", status["missing"])

        # Seed a valid offline version first.
        off_preview = prepare_notes_consent_preview(
            self.library,
            self.hist["id"],
            {},
            mode="notes_offline",
            account_id="offline",
            provider="offline",
            model="deterministic-rules",
        )
        saved_v1 = run_study_notes(
            self.library,
            self.vault,
            self.hist["id"],
            mode="notes_offline",
            account_id="offline",
            approved_sha256=off_preview.sha256,
            expected_provider="offline",
            expected_model="deterministic-rules",
        )
        self.assertEqual(saved_v1["mode"], "notes_offline")
        self.assertIn("Offline excerpts", saved_v1["document"]["label"])

        # Cancelled joint run must raise and leave saved_v1 intact.
        joint_preview = prepare_notes_consent_preview(
            self.library,
            self.hist["id"],
            {},
            mode="notes",
            account_id="local_gemma",
            provider="local_gemma",
            model="Gemma 4 E4B (local offline)",
        )
        cancel = Event()
        cancel.set()

        class NeverCalledClient:
            def analyze_clip(self, **_kwargs):
                raise AssertionError("Should not call model after cancel")

        with self.assertRaisesRegex(AudioNotesError, "Cancelled"):
            run_study_notes(
                self.library,
                self.vault,
                self.hist["id"],
                mode="notes",
                account_id="local_gemma",
                approved_sha256=joint_preview.sha256,
                expected_provider="local_gemma",
                expected_model="Gemma 4 E4B (local offline)",
                voice_permission_confirmed=True,
                cancel_event=cancel,
                audio_client_factory=NeverCalledClient,
            )
        self.assertEqual(self.library.study_notes(self.hist["id"]), saved_v1)

    def test_audio_capability_probe_rejects_text_only_server(self):
        # Intent: LEA-24 never assume a local server supports audio without verifying capability.
        class TextOnlyHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                body = json.dumps({"modalities": {"audio": False}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = HTTPServer(("127.0.0.1", 0), TextOnlyHandler)
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            ok, msg = probe_audio_capability(f"http://127.0.0.1:{server.server_port}")
            self.assertFalse(ok)
            self.assertIn("did not confirm audio", msg)
        finally:
            server.shutdown()
            server.server_close()

    def test_managed_llama_server_flags_offline_loopback_and_no_log(self):
        # Intent: LEA-24 app-managed llama-server runs strictly offline on 127.0.0.1 with request logging disabled.
        captured_cmd = []
        fake_server = self.root / "llama-server"
        fake_model = self.root / "gemma.gguf"
        fake_mmproj = self.root / "mmproj.gguf"
        fake_server.write_text("#!/bin/sh\n")
        fake_model.write_bytes(b"GGUF")
        fake_mmproj.write_bytes(b"GGUF")

        class FakeProc:
            returncode = 0

            def poll(self):
                return 0

            def terminate(self):
                pass

            def wait(self, timeout=None):
                pass

            def kill(self):
                pass

        def fake_popen(cmd, **_kwargs):
            captured_cmd.extend(cmd)
            return FakeProc()

        mgr = ManagedLlamaServer(
            server_binary=str(fake_server),
            model_path=str(fake_model),
            mmproj_path=str(fake_mmproj),
            popen=fake_popen,
        )
        with self.assertRaisesRegex(AudioNotesError, "exited early"):
            mgr.start()

        self.assertIn("--offline", captured_cmd)
        self.assertIn("--no-webui", captured_cmd)
        self.assertIn("--log-disable", captured_cmd)
        self.assertIn("--mmproj", captured_cmd)
        host_idx = captured_cmd.index("--host")
        self.assertEqual(captured_cmd[host_idx + 1], "127.0.0.1")
        self.assertIn("--api-key", captured_cmd)
        self.assertEqual(mgr.api_key, "")

    def test_history_omits_formula_sheet_and_preserves_qualification_and_gap(self):
        # Intent: LEA-24 adapt to subject — history preserves missing board chart and 14.175s qualification with no formulas.
        p2, p3 = self.hist_passages[2], self.hist_passages[3]
        raw = {
            "concepts": [
                {"title": "Freight rates", "kind": "claim", "spans": [{"passage_id": self.hist_passages[1]["id"], "quote": "railways lowered freight costs"}],
                 "qualifications": [{"passage_id": p3["id"], "quote": p3["text"], "relation": "caveat"}],
                 "gaps": [{"passage_id": p2["id"], "note": "Board chart missing"}]},
            ],
            "sections": [
                {
                    "id": "sec-hist",
                    "title": "Regional freight timing",
                    "items": [
                        {"kind": "gap", "text": "Board chart separating regions by year is missing.", "sources": [{"passage_id": p2["id"], "quote": "[Board chart not captured.]"}]},
                        {"kind": "caveat", "text": "Decline started earlier in some regions before trunk lines opened.", "sources": [{"passage_id": p3["id"], "quote": p3["text"]}]},
                    ],
                }
            ],
            "formula_sheet": [],
            "learning_checklist": [],
        }
        doc, _ = validate_study_notes(raw, self.hist_passages, self.hist["seconds"], mode="notes")
        self.assertEqual(doc["formula_sheet"], [])
        qual_src = doc["sections"][0]["items"][1]["sources"][0]
        self.assertAlmostEqual(qual_src["start"], 14.175, places=3)

    def test_deduplication_across_overlapping_clips_and_formula_sheet(self):
        # Intent: LEA-24 deduplicate overlapping clips and formula sheet entries cleanly.
        p0 = self.math_passages[0]
        clip_a = {
            "concepts": [{"title": "Jump limit", "spans": [{"passage_id": p0["id"], "quote": p0["text"]}]}],
            "sections": [{"id": "s1", "title": "Dirichlet limit", "items": [{"kind": "formula", "text": "Midpoint limit.", "sources": [{"passage_id": p0["id"], "quote": p0["text"]}], "math": SIMPLE_FOURIER_AST}]}],
            "formula_sheet": [{"label": "Jump limit", "conditions": "Piecewise smooth", "section_id": "s1", "math": SIMPLE_FOURIER_AST, "sources": [{"passage_id": p0["id"], "quote": p0["text"]}]}],
        }
        clip_b = dict(clip_a)
        merged = merge_clip_results([clip_a, clip_b], {"complete": True})
        self.assertEqual(len(merged["concepts"]), 1)
        self.assertEqual(len(merged["sections"]), 1)
        self.assertEqual(len(merged["formula_sheet"]), 1)


if __name__ == "__main__":
    unittest.main()
