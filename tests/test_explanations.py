"""Tests for LEA-22 lecture-only worked explanations, MathML AST validation, and consent binding."""

import json
import tempfile
import unittest
from pathlib import Path

from lecture_atlas.library import Library
from lecture_atlas.mapper import (
    import_prompt_pack,
    prepare_consent_preview,
    run_mapping,
    validate_concept_map,
    validate_math_ast,
)
from lecture_atlas.providers import ProviderError
from lecture_atlas.redaction import EXPLANATION_INSTRUCTIONS, MAPPER_INSTRUCTIONS
from lecture_atlas.vault import AccountMeta, AccountVault

FOURIER_INTEGRAL_AST = {
    "expr": {
        "type": "mrow",
        "items": [
            {
                "type": "int",
                "lower": {"type": "mi", "value": "c"},
                "upper": {
                    "type": "mrow",
                    "items": [
                        {"type": "mi", "value": "c"},
                        {"type": "mo", "value": "+"},
                        {"type": "mn", "value": "2"},
                        {"type": "mi", "value": "π"},
                    ],
                },
                "body": {
                    "type": "mrow",
                    "items": [
                        {"type": "mi", "value": "f"},
                        {"type": "parens", "inner": {"type": "mi", "value": "x"}},
                        {"type": "mi", "value": "dx"},
                    ],
                },
            },
            {"type": "mo", "value": "="},
            {
                "type": "mfrac",
                "num": {"type": "msub", "base": {"type": "mi", "value": "a"}, "sub": {"type": "mn", "value": "0"}},
                "den": {"type": "mn", "value": "2"},
            },
            {
                "type": "parens",
                "inner": {
                    "type": "mrow",
                    "items": [{"type": "mn", "value": "2"}, {"type": "mi", "value": "π"}],
                },
            },
        ],
    },
    "text": "∫_c^(c+2π) f(x) dx = (a₀/2)(2π)",
    "spoken": "Integral from c to c plus 2 pi of f of x dx equals a subscript 0 over 2 times 2 pi",
    "boxed": False,
}

FOURIER_RESULT_AST = {
    "expr": {
        "type": "mrow",
        "items": [
            {"type": "msub", "base": {"type": "mi", "value": "a"}, "sub": {"type": "mn", "value": "0"}},
            {"type": "mo", "value": "="},
            {"type": "mfrac", "num": {"type": "mn", "value": "1"}, "den": {"type": "mi", "value": "π"}},
            {
                "type": "int",
                "lower": {"type": "mi", "value": "c"},
                "upper": {
                    "type": "mrow",
                    "items": [
                        {"type": "mi", "value": "c"},
                        {"type": "mo", "value": "+"},
                        {"type": "mn", "value": "2"},
                        {"type": "mi", "value": "π"},
                    ],
                },
                "body": {
                    "type": "mrow",
                    "items": [
                        {"type": "mi", "value": "f"},
                        {"type": "parens", "inner": {"type": "mi", "value": "x"}},
                        {"type": "mi", "value": "dx"},
                    ],
                },
            },
        ],
    },
    "text": "a₀ = (1/π) ∫_c^(c+2π) f(x) dx",
    "spoken": "a subscript 0 equals 1 over pi times the integral from c to c plus 2 pi of f of x dx",
    "boxed": True,
}

ORTHOGONALITY_CASES_AST = {
    "expr": {
        "type": "mrow",
        "items": [
            {
                "type": "int",
                "lower": {"type": "mi", "value": "c"},
                "upper": {"type": "mtext", "value": "c+2π"},
                "body": {"type": "mtext", "value": "cos(mx) cos(nx) dx"},
            },
            {"type": "mo", "value": "="},
            {
                "type": "cases",
                "rows": [
                    {"expr": {"type": "mn", "value": "0"}, "cond": {"type": "mtext", "value": "m ≠ n"}},
                    {"expr": {"type": "mi", "value": "π"}, "cond": {"type": "mtext", "value": "m = n"}},
                ],
            },
        ],
    },
    "text": "∫_c^(c+2π) cos(mx) cos(nx) dx = { 0 if m ≠ n; π if m = n }",
    "spoken": "Integral from c to c plus 2 pi of cos mx cos nx dx equals 0 when m is not equal to n and pi when m equals n",
    "boxed": False,
}


class ExplanationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.library = Library(self.root / "lib")
        catalog = self.library.catalog()
        self.hist = next(c for c in catalog if c["course"] == "HIST 204")
        self.hist_passages = self.library.passages(self.hist["id"])
        self.math = next(c for c in catalog if c["course"] == "MATH 301")
        self.math_passages = self.library.passages(self.math["id"])

    def tearDown(self):
        self.tmp.cleanup()

    def test_math_ast_accepts_fourier_and_cases_and_rejects_unsafe_payloads(self):
        # Intent: LEA-22 safe local MathML built from allowlisted AST only, never model HTML.
        for valid in (FOURIER_INTEGRAL_AST, FOURIER_RESULT_AST, ORTHOGONALITY_CASES_AST):
            cleaned, issues = validate_math_ast(valid)
            self.assertEqual(issues, [])
            self.assertIsNotNone(cleaned)
            self.assertEqual(cleaned["text"], valid["text"])
            self.assertEqual(cleaned["boxed"], valid["boxed"])

        bad_cases = [
            ("missing_text", {"expr": {"type": "mn", "value": "1"}, "text": ""}),
            ("disallowed_type", {"expr": {"type": "script", "value": "alert(1)"}, "text": "x"}),
            ("disallowed_op", {"expr": {"type": "mo", "value": "<script>"}, "text": "x"}),
            (
                "too_deep",
                {
                    "expr": eval("{'type': 'parens', 'inner': " * 14 + "{'type': 'mn', 'value': '1'}" + "}" * 14),
                    "text": "1",
                },
            ),
        ]
        for label, payload in bad_cases:
            with self.subTest(case=label):
                cleaned, issues = validate_math_ast(payload)
                self.assertIsNone(cleaned)
                self.assertTrue(issues)

    def test_step_validation_enforces_exact_quotes_redaction_placeholders_and_withholding(self):
        # Intent: LEA-22 strict source rules for worked steps: preserve case/symbols, reject placeholders, withhold unsupported claims.
        p1, p2, p3, p4 = self.hist_passages[1], self.hist_passages[2], self.hist_passages[3], self.hist_passages[4]
        raw = {
            "concepts": [
                {
                    "title": "Freight costs",
                    "summary": "Claim and qualification",
                    "kind": "claim",
                    "spans": [{"passage_id": p1["id"], "quote": "railways lowered freight costs"}],
                    "qualifications": [{"passage_id": p3["id"], "quote": p3["text"], "relation": "caveat"}],
                    "gaps": [{"passage_id": p2["id"], "note": "Board chart missing"}],
                    "steps": [
                        {
                            "kind": "step",
                            "text": p1["text"],
                            "attribution": "excerpt",  # AI must not spoof offline excerpt label
                            "sources": [{"passage_id": p1["id"], "quote": p1["text"]}],
                        },
                        {
                            "kind": "step",
                            "text": "Lecturer notes inland corridors.",
                            "attribution": "verbatim",  # AI must not spoof verbatim label for paraphrase
                            "sources": [{"passage_id": p1["id"], "quote": "inland corridors"}],
                        },
                        {
                            "kind": "result",
                            "text": "Unsupported conclusion.",
                            "sources": [{"passage_id": 999999, "quote": "ghost"}],
                        },
                        {
                            "kind": "step",
                            "text": "Wrong case quote.",
                            "sources": [{"passage_id": p1["id"], "quote": "RAILWAYS LOWERED FREIGHT COSTS"}],
                        },
                        {
                            "kind": "step",
                            "text": "Placeholder quote.",
                            "sources": [{"passage_id": p1["id"], "quote": "[email redacted]"}],
                        },
                        {
                            "kind": "gap",
                            "text": "Missing board chart.",
                            "sources": [{"passage_id": p2["id"], "quote": "[Board chart not captured.]"}],
                        },
                        {
                            "kind": "gap",
                            "text": "Fake gap on normal passage.",
                            "sources": [{"passage_id": p4["id"], "quote": p4["text"]}],
                        },
                    ],
                }
            ]
        }
        validated = validate_concept_map(raw, self.hist_passages, self.hist["seconds"])
        self.assertEqual(validated["verified_count"], 0)
        self.assertEqual(validated["flagged_count"], 1)
        steps = validated["nodes"][0]["steps"]

        self.assertTrue(steps[0]["verified"])
        self.assertEqual(steps[0]["attribution"], "verbatim")
        self.assertFalse(steps[0]["withheld"])

        self.assertTrue(steps[1]["verified"])
        self.assertEqual(steps[1]["attribution"], "paraphrase")

        self.assertFalse(steps[2]["verified"])
        self.assertTrue(steps[2]["withheld"])

        self.assertFalse(steps[3]["verified"])
        self.assertTrue(steps[3]["withheld"])
        self.assertIn("verbatim", " ".join(steps[3]["issues"]))

        self.assertFalse(steps[4]["verified"])
        self.assertIn("redaction placeholder", " ".join(steps[4]["issues"]))

        self.assertTrue(steps[5]["verified"])
        self.assertEqual(steps[5]["attribution"], "gap")

        self.assertFalse(steps[6]["verified"])
        self.assertIn("no supported gap passage", " ".join(steps[6]["issues"]))

    def test_cross_chapter_and_untimed_invented_time_are_rejected(self):
        # Intent: LEA-22 associate steps only with this chapter's approved passages and never invent times for untimed notes.
        note_path = self.root / "notes.txt"
        note_path.write_text("First untimed note about eigenvalues.\nSecond note with a nonzero condition.\n")
        lid = self.library.import_file(note_path, "MATH 301", "Untimed notes", "2026-10-20", None)
        note_passages = self.library.passages(lid)

        raw = {
            "concepts": [
                {
                    "title": "Cross-chapter check",
                    "kind": "claim",
                    "spans": [{"passage_id": note_passages[0]["id"], "quote": "eigenvalues"}],
                    "steps": [
                        {
                            "kind": "step",
                            "text": "Wrong chapter passage",
                            "sources": [{"passage_id": self.math_passages[0]["id"], "quote": self.math_passages[0]["text"]}],
                        },
                        {
                            "kind": "step",
                            "text": "Invented timestamp",
                            "sources": [{"passage_id": note_passages[1]["id"], "start": 12.0, "end": 14.0, "quote": "nonzero condition"}],
                        },
                    ],
                }
            ]
        }
        validated = validate_concept_map(raw, note_passages, None)
        steps = validated["nodes"][0]["steps"]
        self.assertFalse(steps[0]["verified"])
        self.assertTrue(steps[0]["withheld"])
        self.assertFalse(steps[1]["verified"])
        self.assertIn("invented a timestamp", " ".join(steps[1]["issues"]))
        self.assertIsNone(steps[1]["sources"][0]["start"])

    def test_consent_digest_changes_with_include_explanations_toggle(self):
        # Intent: LEA-22 any change to the preview (including Include explanations) invalidates approval.
        vault = AccountVault(self.root / "vault")
        vault.upsert_account(
            AccountMeta(id="prompt_pack", provider="prompt_pack", label="Prompt Pack", status="connected", billing_note="Zero cost"),
            select=True,
        )
        map_only = prepare_consent_preview(
            self.library, self.hist["id"], {}, account_id="prompt_pack", provider="prompt_pack", include_explanations=False
        )
        with_exp = prepare_consent_preview(
            self.library, self.hist["id"], {}, account_id="prompt_pack", provider="prompt_pack", include_explanations=True
        )
        self.assertIn(MAPPER_INSTRUCTIONS, map_only.outgoing_text)
        self.assertIn(EXPLANATION_INSTRUCTIONS, with_exp.outgoing_text)
        self.assertNotEqual(map_only.sha256, with_exp.sha256)
        self.assertFalse(map_only.include_explanations)
        self.assertTrue(with_exp.include_explanations)

        with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
            run_mapping(
                self.library,
                vault,
                self.hist["id"],
                account_id="prompt_pack",
                redaction_options={},
                approved_sha256=map_only.sha256,
                expected_provider="prompt_pack",
                include_explanations=True,
            )

    def test_older_map_without_steps_stays_readable(self):
        # Intent: LEA-22 maps saved without steps stay readable, and a bad reply never replaces the last good map.
        passage = self.hist_passages[1]
        plain = json.dumps({"concepts": [{"title": "Freight costs", "spans": [{"passage_id": passage["id"], "quote": "freight costs"}]}]})
        old_map = import_prompt_pack(self.library, self.hist["id"], plain)
        self.assertFalse(old_map["has_explanations"])
        self.assertNotIn("steps", old_map["nodes"][0])

        with_steps = json.dumps(
            {
                "concepts": [
                    {
                        "title": "Freight costs",
                        "spans": [{"passage_id": passage["id"], "quote": "freight costs"}],
                        "steps": [{"kind": "result", "text": "Freight costs matter.", "sources": [{"passage_id": passage["id"], "quote": "freight costs"}]}],
                    }
                ]
            }
        )
        saved = import_prompt_pack(self.library, self.hist["id"], with_steps)
        self.assertTrue(saved["has_explanations"])
        self.assertEqual(saved["nodes"][0]["steps"][0]["kind"], "result")

        bad_reply = json.dumps(
            {
                "concepts": [
                    {
                        "title": "Bad step",
                        "spans": [{"passage_id": passage["id"], "quote": "freight costs"}],
                        "steps": [{"kind": "result", "text": "Fabricated", "sources": [{"passage_id": 999, "quote": "nope"}]}],
                    }
                ]
            }
        )
        with self.assertRaises((ProviderError, ValueError)):
            import_prompt_pack(self.library, self.hist["id"], bad_reply)
        self.assertEqual(self.library.concept_map(self.hist["id"]), saved)

    def test_prompt_pack_reply_returns_validated_explanation_steps(self):
        # Intent: LEA-22 a reply with explanation steps is validated against exact quotes and keeps boxed math.
        p0, p2, p3 = self.math_passages[0], self.math_passages[2], self.math_passages[3]
        reply_payload = {
            "concepts": [
                {
                    "title": "Eigenvalues and Rayleigh bound",
                    "summary": "Real symmetric matrices have real eigenvalues; bound requires nonzero x.",
                    "kind": "claim",
                    "spans": [{"passage_id": p0["id"], "quote": p0["text"]}],
                    "qualifications": [{"passage_id": p3["id"], "quote": p3["text"], "relation": "condition"}],
                    "gaps": [{"passage_id": p2["id"], "note": "Chalkboard proof not captured."}],
                    "steps": [
                        {
                            "kind": "step",
                            "text": "Any real symmetric matrix A keeps all eigenvalues real.",
                            "sources": [{"passage_id": p0["id"], "quote": p0["text"]}],
                        },
                        {
                            "kind": "gap",
                            "text": "Missing chalkboard proof step for the lower bound.",
                            "sources": [{"passage_id": p2["id"], "quote": "[Chalkboard proof not captured.]"}],
                        },
                        {
                            "kind": "result",
                            "text": "The Rayleigh quotient bound requires nonzero x.",
                            "sources": [{"passage_id": p3["id"], "quote": p3["text"]}],
                            "math": FOURIER_RESULT_AST,
                        },
                    ],
                }
            ]
        }
        saved = import_prompt_pack(self.library, self.math["id"], json.dumps(reply_payload))
        self.assertTrue(saved["has_explanations"])
        self.assertEqual(saved["verified_count"], 1)
        self.assertEqual(saved["flagged_count"], 0)
        self.assertTrue(saved["nodes"][0]["steps"][2]["math"]["boxed"])


if __name__ == "__main__":
    unittest.main()
