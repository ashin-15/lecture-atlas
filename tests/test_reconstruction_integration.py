"""Bounded algebra reconstruction inside the cloud study document (LEA-24 bridge option, LEA-26, LEA-53).

Intent: the approved bridge reuses the standalone reconstruction validator inside
the document, binds its opt-in to consent review, keeps the concept map and
revision surfaces clean, and stays out of the formula sheet and checklist.
"""

from __future__ import annotations

import json
import math
import struct
import tempfile
import unittest
import wave
from pathlib import Path

from lecture_atlas.cloud_notes import prepare_cloud_notes_preview, validate_cloud_notes
from lecture_atlas.library import Library
from lecture_atlas.reconstruction import RECONSTRUCTION_LABEL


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

    LECTURE = {"seconds": 4.0, "course": "MATH 310", "day": "2026-12-20"}

    def _base_raw(self, reconstructions=None, *, extra_formulas=None, extra_checklist=None) -> dict:
        def src(p):
            return {"passage_id": p["id"], "quote": p["text"]}

        raw = {
            "title": "Fourier series and the Basel sum",
            "topics": [
                {
                    "id": "sec-basel",
                    "title": "Basel worked example",
                    "start_passage_id": self.p0["id"],
                    "end_passage_id": self.p2["id"],
                    "blocks": [
                        {"type": "paragraph", "text": ["Parseval gives an equation for S."], "sources": [src(self.p0)]},
                        {"type": "note", "kind": "gap", "text": ["Algebra skipped on board."], "sources": [src(self.p1)]},
                        {"type": "paragraph", "text": ["The result is S = pi^2/6."], "sources": [src(self.p2)]},
                    ],
                }
            ],
            "formula_sheet": list(extra_formulas or []),
            "learning_checklist": list(extra_checklist or []),
        }
        if reconstructions is not None:
            raw["reconstructions"] = reconstructions
        return raw

    def _validate(self, raw, *, include=True):
        return validate_cloud_notes(raw, self.passages, self.LECTURE, include_reconstruction=include)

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
        doc, map_data = self._validate(self._base_raw([self._valid_basel_rec()]), include=True)
        self.assertTrue(doc["reconstructions_enabled"])
        recs = doc["topics"][0]["reconstructions"]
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
        self.assertTrue(any(b["type"] == "note" and b["kind"] == "gap" for b in doc["topics"][0]["blocks"]))
        # Explanation / concept map never receives reconstructed steps.
        map_text = json.dumps(map_data)
        self.assertNotIn("Subtract π²/3", map_text)
        self.assertNotIn(RECONSTRUCTION_LABEL, map_text)

    def test_reconstructions_withheld_when_opt_in_is_false(self):
        # Intent: Default opt-in off must never display or expose reconstructed steps.
        doc, _ = self._validate(self._base_raw([self._valid_basel_rec()]), include=False)
        self.assertFalse(doc["reconstructions_enabled"])
        rec = doc["reconstructions"][0]
        self.assertFalse(rec["allowed"])
        self.assertEqual(rec["steps"], [])
        self.assertTrue(rec["preserve_gap"])

    def test_final_only_basel_preserves_gap_without_steps(self):
        # Intent: Without a clear start anchor, preserve the gap and withhold steps.
        rec = self._valid_basel_rec(start_anchor=None)
        doc, _ = self._validate(self._base_raw([rec]), include=True)
        out = doc["reconstructions"][0]
        self.assertFalse(out["allowed"])
        self.assertEqual(out["steps"], [])
        self.assertTrue(out["preserve_gap"])
        self.assertIn("missing_start_anchor", {i["code"] for i in out["issues"]})

    def test_ambiguous_step_expression_is_rejected(self):
        # Intent: A step whose sign is unclear never becomes reconstruction text.
        ambig_step = self._valid_basel_rec(
            steps=[{"step_id": "s-1", "expression": "4S = +/- 2π²/3"}]
        )
        doc2, _ = self._validate(self._base_raw([ambig_step]), include=True)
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
        doc1, _ = self._validate(self._base_raw([mismatch]), include=True)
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
        doc2, _ = self._validate(self._base_raw([attr_leak]), include=True)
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
        doc3, _ = self._validate(self._base_raw([bad_premise]), include=True)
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
        doc, _ = self._validate(self._base_raw(
                [self._valid_basel_rec()],
                extra_formulas=extra_formulas,
                extra_checklist=extra_checklist,
            ), include=True)
        self.assertEqual(doc["formula_sheet"], [])
        self.assertEqual([c["id"] for c in doc["learning_checklist"]], ["chk-real"])


    def test_consent_digest_binds_reconstruction_opt_in(self):
        # Intent: LEA-24 requires invalidating approval whenever reconstruction opt-in changes.
        kwargs = dict(account_id="claude_api", provider="claude_api", model="claude-opus-5-6")
        p_off = prepare_cloud_notes_preview(self.library, self.lid, include_reconstruction=False, **kwargs)
        p_on = prepare_cloud_notes_preview(self.library, self.lid, include_reconstruction=True, **kwargs)
        self.assertFalse(p_off.include_reconstruction)
        self.assertTrue(p_on.include_reconstruction)
        self.assertNotEqual(p_off.sha256, p_on.sha256)
        self.assertNotIn("Optional bounded reconstruction", p_off.outgoing_text)
        self.assertIn(RECONSTRUCTION_LABEL, p_on.outgoing_text)


if __name__ == "__main__":
    unittest.main()
