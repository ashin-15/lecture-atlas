"""Tests for LEA-22 lecture-only worked explanations, MathML AST validation, and consent binding."""

import json
import tempfile
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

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
            AccountMeta(id="offline", provider="offline", label="Offline", status="connected", billing_note="Zero cost"),
            select=True,
        )
        map_only = prepare_consent_preview(
            self.library, self.hist["id"], {}, account_id="offline", provider="offline", include_explanations=False
        )
        with_exp = prepare_consent_preview(
            self.library, self.hist["id"], {}, account_id="offline", provider="offline", include_explanations=True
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
                account_id="offline",
                redaction_options={},
                approved_sha256=map_only.sha256,
                expected_provider="offline",
                include_explanations=True,
            )

    def test_offline_grouping_and_older_map_compatibility(self):
        # Intent: LEA-22 offline grouping shows ordered source excerpts; older maps without steps stay readable.
        vault = AccountVault(self.root / "vault2")
        vault.upsert_account(
            AccountMeta(id="offline", provider="offline", label="Offline", status="connected", billing_note="Zero cost"),
            select=True,
        )
        map_only_preview = prepare_consent_preview(
            self.library, self.hist["id"], {}, account_id="offline", provider="offline", include_explanations=False
        )
        old_map = run_mapping(
            self.library,
            vault,
            self.hist["id"],
            account_id="offline",
            redaction_options={},
            approved_sha256=map_only_preview.sha256,
            expected_provider="offline",
            include_explanations=False,
        )
        self.assertFalse(old_map["has_explanations"])
        self.assertNotIn("steps", old_map["nodes"][0])

        exp_preview = prepare_consent_preview(
            self.library, self.hist["id"], {}, account_id="offline", provider="offline", include_explanations=True
        )
        saved = run_mapping(
            self.library,
            vault,
            self.hist["id"],
            account_id="offline",
            redaction_options={},
            approved_sha256=exp_preview.sha256,
            expected_provider="offline",
            include_explanations=True,
        )
        self.assertTrue(saved["has_explanations"])
        self.assertEqual(saved["nodes"][1]["steps"][0]["attribution"], "excerpt")
        self.assertEqual(saved["nodes"][2]["steps"][0]["kind"], "gap")

        # Invalid Prompt Pack reply with fabricated step link must preserve last good saved map.
        bad_reply = json.dumps(
            {
                "concepts": [
                    {
                        "title": "Bad step",
                        "spans": [{"passage_id": self.hist_passages[1]["id"], "quote": "freight costs"}],
                        "steps": [{"kind": "result", "text": "Fabricated", "sources": [{"passage_id": 999, "quote": "nope"}]}],
                    }
                ]
            }
        )
        with self.assertRaises((ProviderError, ValueError)):
            import_prompt_pack(self.library, self.hist["id"], bad_reply)
        self.assertEqual(self.library.concept_map(self.hist["id"]), saved)

    def test_local_loopback_provider_returns_validated_explanation_steps(self):
        # Intent: LEA-22 loopback provider flow generates steps in the same reviewed request with zero external calls.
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
        seen_prompts = []

        class MockLocal(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                seen_prompts.append(body["messages"][0]["content"])
                resp = json.dumps({"choices": [{"message": {"content": json.dumps(reply_payload)}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        server = HTTPServer(("127.0.0.1", 0), MockLocal)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}/v1"
            vault = AccountVault(self.root / "vault3")
            vault.upsert_account(
                AccountMeta(
                    id="local_model",
                    provider="local_model",
                    label="Local stand-in",
                    status="connected",
                    billing_note="Loopback stand-in",
                    endpoint=endpoint,
                    model="standin",
                ),
                select=True,
            )
            preview = prepare_consent_preview(
                self.library,
                self.math["id"],
                {},
                account_id="local_model",
                provider="local_model",
                endpoint=endpoint,
                model="standin",
                include_explanations=True,
            )
            saved = run_mapping(
                self.library,
                vault,
                self.math["id"],
                account_id="local_model",
                redaction_options={},
                approved_sha256=preview.sha256,
                expected_provider="local_model",
                expected_endpoint=endpoint,
                expected_model="standin",
                include_explanations=True,
            )
        finally:
            server.shutdown()
            server.server_close()

        self.assertEqual(len(seen_prompts), 1)
        self.assertEqual(seen_prompts[0], preview.outgoing_text)
        self.assertTrue(saved["has_explanations"])
        self.assertEqual(saved["verified_count"], 1)
        self.assertEqual(saved["flagged_count"], 0)
        self.assertTrue(saved["nodes"][0]["steps"][2]["math"]["boxed"])


if __name__ == "__main__":
    unittest.main()
