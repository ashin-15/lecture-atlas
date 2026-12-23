"""Integration tests for LEA-26 bounded algebra reconstruction inside LEA-25 Notes.

Intent: Verify LEA-24's approved bridge option reuses LEA-27's standalone
validator inside study notes, binds opt-in to consent review, keeps Explanation
and revision surfaces clean, and persists attribution for offline reopening.
"""

from __future__ import annotations

import json
import math
import struct
import tempfile
import unittest
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

from lecture_atlas.audio_notes import merge_clip_results
from lecture_atlas.library import Library
from lecture_atlas.mapper import (
    prepare_notes_consent_preview,
    run_study_notes,
    validate_study_notes,
)
from lecture_atlas.reconstruction import RECONSTRUCTION_LABEL
from lecture_atlas.redaction import RECONSTRUCTION_INSTRUCTIONS


def _write_tone_wav(path: Path, duration_seconds: float = 4.0, rate: int = 16000) -> None:
    frames = int(round(duration_seconds * rate))
    buf = bytearray()
    for n in range(frames):
        buf.extend(struct.pack("<h", int(4000 * math.sin(2.0 * math.pi * 440.0 * n / rate))))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(bytes(buf))


class ReconstructionIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.library = Library(self.root / "lib")
        self.wav_path = self.root / "lib" / "basel.wav"
        _write_tone_wav(self.wav_path, 4.0)
        with self.library.connect() as db:
            cur = db.execute(
                "INSERT INTO lectures(course, title, day, seconds, audio, sample) VALUES(?,?,?,?,?,?)",
                ("MATH 310", "Fourier series and Basel sum", "2026-12-20", 4.0, "basel.wav", 0),
            )
            self.lid = cur.lastrowid
            rows = [
                (self.lid, 0.2, 1.4, "From Parseval we have pi squared equals pi squared over three plus 4S.", "Equation", "Parseval identity"),
                (self.lid, 1.5, 2.5, "[Chalkboard algebra skipped.]", "Gap", "Missing algebra"),
                (self.lid, 2.6, 3.8, "So S equals pi squared over six.", "Result", "Basel sum"),
            ]
            for row in rows:
                db.execute(
                    "INSERT INTO passages(lecture, start, end, text, tag, label) VALUES(?,?,?,?,?,?)",
                    row,
                )
        self.passages = self.library.passages(self.lid)
        self.p0, self.p1, self.p2 = self.passages

    def tearDown(self):
        self.tmp.cleanup()

    def _base_raw(self, reconstructions=None, *, conflicts=None, extra_formulas=None, extra_checklist=None) -> dict:
        raw = {
            "concepts": [
                {
                    "title": "Basel problem",
                    "summary": "Parseval identity leads to S = pi^2/6.",
                    "kind": "example",
                    "spans": [{"passage_id": self.p0["id"], "quote": self.p0["text"]}],
                    "qualifications": [],
                    "gaps": [{"passage_id": self.p1["id"], "note": "Algebra skipped on board."}],
                    "steps": [
                        {"kind": "step", "text": "Start from Parseval identity.", "sources": [{"passage_id": self.p0["id"], "quote": self.p0["text"]}]},
                        {"kind": "gap", "text": "Algebra skipped.", "sources": [{"passage_id": self.p1["id"], "quote": self.p1["text"]}]},
                        {"kind": "result", "text": "Final sum S = pi^2/6.", "sources": [{"passage_id": self.p2["id"], "quote": self.p2["text"]}]},
                    ],
                }
            ],
            "sections": [
                {
                    "id": "sec-basel",
                    "title": "Basel worked example",
                    "summary": "",
                    "depends_on": [],
                    "items": [
                        {"kind": "formula", "text": "pi^2 = pi^2/3 + 4S", "sources": [{"passage_id": self.p0["id"], "quote": self.p0["text"]}]},
                        {"kind": "gap", "text": "Algebra skipped on board.", "sources": [{"passage_id": self.p1["id"], "quote": self.p1["text"]}]},
                        {"kind": "derivation", "text": "S = pi^2/6", "sources": [{"passage_id": self.p2["id"], "quote": self.p2["text"]}]},
                    ],
                }
            ],
            "conflicts": conflicts or [],
            "formula_sheet": list(extra_formulas or []),
            "learning_checklist": list(extra_checklist or []),
        }
        if reconstructions is not None:
            raw["reconstructions"] = reconstructions
        return raw

    def _valid_basel_rec(self, **overrides) -> dict:
        rec = {
            "id": "rec-basel-1",
            "section_id": "sec-basel",
            "example_id": "ex-basel",
            "gap_id": "gap-basel-1",
            "gap_preserved": True,
            "start_anchor": {
                "anchor_id": "a-start",
                "example_id": "ex-basel",
                "passage_id": self.p0["id"],
                "expression": "π² = π²/3 + 4S",
                "quote": self.p0["text"],
            },
            "end_anchor": {
                "anchor_id": "a-end",
                "example_id": "ex-basel",
                "passage_id": self.p2["id"],
                "expression": "S = π²/6",
                "quote": self.p2["text"],
            },
            "steps": [
                {"step_id": "s-1", "expression": "Subtract π²/3 from both sides: 4S = 2π²/3."},
                {"step_id": "s-2", "expression": "Divide both sides by 4: S = π²/6."},
            ],
        }
        rec.update(overrides)
        return rec

    def test_valid_basel_bridge_attaches_to_notes_only_and_preserves_gap(self):
        # Intent: Approved bridge appears only in Notes with exact label, separate inputs, and preserved gap.
        doc, map_data = validate_study_notes(
            self._base_raw([self._valid_basel_rec()]),
            self.passages,
            4.0,
            mode="notes",
            include_reconstruction=True,
        )
        self.assertTrue(doc["reconstructions_enabled"])
        recs = doc["sections"][0]["reconstructions"]
        self.assertEqual(len(recs), 1)
        rec = recs[0]
        self.assertTrue(rec["allowed"])
        self.assertTrue(rec["preserve_gap"])
        self.assertTrue(rec["hideable"])
        self.assertTrue(rec["structural_only"])
        self.assertEqual(rec["mathematical_correctness"], "not_verified")
        self.assertEqual(rec["label"], RECONSTRUCTION_LABEL)
        self.assertEqual([s["step_id"] for s in rec["steps"]], ["s-1", "s-2"])
        for st in rec["steps"]:
            self.assertEqual(set(st.keys()), {"step_id", "expression", "label"})
            self.assertEqual(st["label"], RECONSTRUCTION_LABEL)
        # Original gap item remains untouched in section items.
        self.assertTrue(any(it["kind"] == "gap" for it in doc["sections"][0]["items"]))
        # Explanation / concept map never receives reconstructed steps.
        map_text = json.dumps(map_data)
        self.assertNotIn("Subtract π²/3", map_text)
        self.assertNotIn(RECONSTRUCTION_LABEL, map_text)

    def test_reconstructions_withheld_when_opt_in_is_false(self):
        # Intent: Default opt-in off must never display or expose reconstructed steps.
        doc, _ = validate_study_notes(
            self._base_raw([self._valid_basel_rec()]),
            self.passages,
            4.0,
            mode="notes",
            include_reconstruction=False,
        )
        self.assertFalse(doc["reconstructions_enabled"])
        rec = doc["reconstructions"][0]
        self.assertFalse(rec["allowed"])
        self.assertEqual(rec["steps"], [])
        self.assertTrue(rec["preserve_gap"])

    def test_final_only_basel_preserves_gap_without_steps(self):
        # Intent: Without a clear start anchor, preserve the gap and withhold steps.
        rec = self._valid_basel_rec(start_anchor=None)
        doc, _ = validate_study_notes(
            self._base_raw([rec]),
            self.passages,
            4.0,
            mode="notes",
            include_reconstruction=True,
        )
        out = doc["reconstructions"][0]
        self.assertFalse(out["allowed"])
        self.assertEqual(out["steps"], [])
        self.assertTrue(out["preserve_gap"])
        self.assertIn("missing_start_anchor", {i["code"] for i in out["issues"]})

    def test_conflicting_audio_transcript_passage_and_unclear_sign_rejected(self):
        # Intent: Conflicts recorded against a passage block reconstruction anchored to it.
        conflict = [
            {
                "passage_id": self.p0["id"],
                "transcript_reading": "plus 4S",
                "audio_reading": "minus 4S",
                "note": "Sign disagreement.",
            }
        ]
        doc, _ = validate_study_notes(
            self._base_raw([self._valid_basel_rec()], conflicts=conflict),
            self.passages,
            4.0,
            mode="notes",
            include_reconstruction=True,
        )
        out = doc["reconstructions"][0]
        self.assertFalse(out["allowed"])
        self.assertEqual(out["steps"], [])
        self.assertIn("conflicting_anchor", {i["code"] for i in out["issues"]})

        ambig_step = self._valid_basel_rec(
            steps=[{"step_id": "s-1", "expression": "4S = +/- 2π²/3"}]
        )
        doc2, _ = validate_study_notes(
            self._base_raw([ambig_step]),
            self.passages,
            4.0,
            mode="notes",
            include_reconstruction=True,
        )
        self.assertFalse(doc2["reconstructions"][0]["allowed"])
        self.assertIn("ambiguous_step_expression", {i["code"] for i in doc2["reconstructions"][0]["issues"]})

    def test_mismatched_examples_and_attribution_leaks_and_missing_premises_rejected(self):
        # Intent: Reuse LEA-27 checks for mismatched examples, attribution leaks, and unsupported premises.
        mismatch = self._valid_basel_rec(
            start_anchor={
                "anchor_id": "a-sq",
                "example_id": "ex-square-wave",
                "passage_id": self.p0["id"],
                "expression": "S(x) = [f(x−) + f(x+)] / 2",
                "quote": self.p0["text"],
            }
        )
        doc1, _ = validate_study_notes(
            self._base_raw([mismatch]),
            self.passages,
            4.0,
            mode="notes",
            include_reconstruction=True,
        )
        self.assertFalse(doc1["reconstructions"][0]["allowed"])
        self.assertIn("mismatched_example", {i["code"] for i in doc1["reconstructions"][0]["issues"]})

        attr_leak = self._valid_basel_rec(
            steps=[
                {
                    "step_id": "s-1",
                    "expression": "As the professor stated, 4S = 2π²/3.",
                    "quote": self.p0["text"],
                    "timestamp": 1.0,
                    "verified": True,
                }
            ]
        )
        doc2, _ = validate_study_notes(
            self._base_raw([attr_leak]),
            self.passages,
            4.0,
            mode="notes",
            include_reconstruction=True,
        )
        codes = {i["code"] for i in doc2["reconstructions"][0]["issues"]}
        self.assertIn("invented_attribution", codes)
        self.assertIn("invented_quote", codes)
        self.assertIn("invented_timestamp", codes)
        self.assertIn("verification_badge_forbidden", codes)

        bad_premise = self._valid_basel_rec(
            steps=[
                {
                    "step_id": "s-1",
                    "expression": "Subtract π²/3 from both sides: 4S = 2π²/3.",
                    "declared_premises": ["Assume the Fourier series of x^2 equals pi^2/3"],
                }
            ]
        )
        doc3, _ = validate_study_notes(
            self._base_raw([bad_premise]),
            self.passages,
            4.0,
            mode="notes",
            include_reconstruction=True,
        )
        self.assertFalse(doc3["reconstructions"][0]["allowed"])
        self.assertIn("unsupported_premise", {i["code"] for i in doc3["reconstructions"][0]["issues"]})

    def test_revision_material_excludes_reconstructions(self):
        # Intent: Formula sheet and learning checklist never accept reconstructed items.
        extra_formulas = [
            {
                "label": f"{RECONSTRUCTION_LABEL}: 4S = 2π²/3",
                "conditions": "",
                "section_id": "sec-basel",
                "math": {"expr": {"type": "mi", "value": "S"}, "text": "S", "spoken": "S", "boxed": False},
                "sources": [{"passage_id": self.p2["id"], "quote": self.p2["text"]}],
            },
            {
                "label": "Interim bridge",
                "is_reconstruction": True,
                "conditions": "",
                "section_id": "sec-basel",
                "math": {"expr": {"type": "mi", "value": "x"}, "text": "x", "spoken": "x", "boxed": False},
                "sources": [{"passage_id": self.p2["id"], "quote": self.p2["text"]}],
            },
        ]
        extra_checklist = [
            {
                "id": "chk-rec",
                "text": f"Review {RECONSTRUCTION_LABEL} bridge.",
                "section_id": "sec-basel",
                "sources": [{"passage_id": self.p0["id"], "quote": self.p0["text"]}],
            },
            {
                "id": "chk-real",
                "text": "State Parseval identity before solving for S.",
                "section_id": "sec-basel",
                "sources": [{"passage_id": self.p0["id"], "quote": self.p0["text"]}],
            },
        ]
        doc, _ = validate_study_notes(
            self._base_raw(
                [self._valid_basel_rec()],
                extra_formulas=extra_formulas,
                extra_checklist=extra_checklist,
            ),
            self.passages,
            4.0,
            mode="notes",
            include_reconstruction=True,
        )
        self.assertEqual(doc["formula_sheet"], [])
        self.assertEqual([c["id"] for c in doc["learning_checklist"]], ["chk-real"])

    def test_consent_digest_binds_reconstruction_opt_in_and_offline_disables_it(self):
        # Intent: LEA-24 requires invalidating approval whenever reconstruction opt-in changes.
        p_off = prepare_notes_consent_preview(
            self.library,
            self.lid,
            mode="notes",
            account_id="local_gemma",
            provider="local_gemma",
            model="Gemma 4 E4B (local offline)",
            include_reconstruction=False,
        )
        p_on = prepare_notes_consent_preview(
            self.library,
            self.lid,
            mode="notes",
            account_id="local_gemma",
            provider="local_gemma",
            model="Gemma 4 E4B (local offline)",
            include_reconstruction=True,
        )
        self.assertFalse(p_off.include_reconstruction)
        self.assertTrue(p_on.include_reconstruction)
        self.assertNotEqual(p_off.sha256, p_on.sha256)
        self.assertNotIn("Optional bounded reconstruction", p_off.outgoing_text)
        self.assertIn(RECONSTRUCTION_LABEL, p_on.outgoing_text)

        # Running with p_off digest while requesting include_reconstruction=True must fail.
        with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
            run_study_notes(
                self.library,
                None,  # type: ignore[arg-type]
                self.lid,
                mode="notes",
                account_id="local_gemma",
                expected_provider="local_gemma",
                expected_model="Gemma 4 E4B (local offline)",
                approved_sha256=p_off.sha256,
                voice_permission_confirmed=True,
                include_reconstruction=True,
            )

        # Offline excerpts always keep include_reconstruction False.
        p_offline = prepare_notes_consent_preview(
            self.library,
            self.lid,
            mode="notes_offline",
            account_id="offline",
            provider="offline",
            model="deterministic-rules",
            include_reconstruction=True,
        )
        self.assertFalse(p_offline.include_reconstruction)

    def test_merge_clip_results_deduplicates_reconstructions(self):
        # Intent: Reconstructions across overlapping clips are merged without duplicates.
        rec = self._valid_basel_rec()
        merged = merge_clip_results(
            [
                {"reconstructions": [rec]},
                {"reconstructions": [rec]},
            ],
            {"complete": True},
        )
        self.assertEqual(len(merged["reconstructions"]), 1)

    def test_run_study_notes_persists_reconstruction_for_offline_reopen(self):
        # Intent: End-to-end joint request sends reconstruction instructions only on opt-in and persists offline.
        captured_prompts: list[str] = []
        raw_reply = self._base_raw([self._valid_basel_rec()])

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
                captured_prompts.append(payload["messages"][0]["content"][0]["text"])
                resp = json.dumps({"choices": [{"message": {"content": json.dumps(raw_reply)}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        server = HTTPServer(("127.0.0.1", 0), MockGemma)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            from lecture_atlas.audio_notes import LocalGemmaAudioClient

            preview = prepare_notes_consent_preview(
                self.library,
                self.lid,
                mode="notes",
                account_id="local_gemma",
                provider="local_gemma",
                model="Gemma 4 E4B (local offline)",
                include_reconstruction=True,
            )
            saved = run_study_notes(
                self.library,
                None,  # type: ignore[arg-type]
                self.lid,
                mode="notes",
                account_id="local_gemma",
                expected_provider="local_gemma",
                expected_model="Gemma 4 E4B (local offline)",
                approved_sha256=preview.sha256,
                voice_permission_confirmed=True,
                include_reconstruction=True,
                audio_client_factory=lambda: LocalGemmaAudioClient(
                    f"http://127.0.0.1:{server.server_port}"
                ),
            )
        finally:
            server.shutdown()
            server.server_close()

        self.assertTrue(captured_prompts)
        self.assertIn(RECONSTRUCTION_INSTRUCTIONS.strip()[:60], captured_prompts[0])
        self.assertTrue(saved["document"]["reconstructions"][0]["allowed"])

        # Simulate offline reopen from SQLite directly.
        reopened = self.library.study_notes(self.lid)
        self.assertIsNotNone(reopened)
        rec = reopened["document"]["sections"][0]["reconstructions"][0]
        self.assertEqual(rec["label"], RECONSTRUCTION_LABEL)
        self.assertTrue(rec["structural_only"])
        self.assertEqual(rec["mathematical_correctness"], "not_verified")
        self.assertEqual(len(rec["steps"]), 2)
        self.assertTrue(any(it["kind"] == "gap" for it in reopened["document"]["sections"][0]["items"]))


if __name__ == "__main__":
    unittest.main()
