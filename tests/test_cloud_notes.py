"""One selected cloud provider writes the whole study document from approved transcript text.

Every lecture, quote and reply is synthetic and every provider is a disposable loopback stand-in.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

sys.path.insert(0, str(Path(__file__).parent))

import synthetic_notes as sn

from lecture_atlas.cloud_notes import (
    MAX_OUTGOING_CHARS,
    _sample_library,
    prepare_cloud_notes_preview,
    prepare_sample_test,
    run_cloud_notes,
    run_sample_test,
    validate_cloud_notes,
)
from lecture_atlas.gemma_cleanup import delete_gemma_files, gemma_files_status
from lecture_atlas.library import Library
from lecture_atlas.providers import (
    DEFAULT_CAP_USD,
    REQUIRED_CHATGPT_SCOPE,
    ChatGPTAuthConfig,
    ClaudeAPIClient,
    ProviderError,
    estimate_cost,
)
from lecture_atlas.vault import AccountMeta, AccountVault, MemoryStore

CLAUDE_KEY = "sk-ant-synthetic-key-0001"
CLAUDE_MODEL = "claude-opus-5-6"


class StandIn:
    """Loopback provider that records every request it receives."""

    def __init__(self, *, claude_reply=None, claude_events=None, status=200, chatgpt_reply=None):
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _record(self, body):
                outer.requests.append({"method": self.command, "path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": body})

            def do_GET(self):
                self._record(None)
                if status != 200:
                    self.send_response(status)
                    self.end_headers()
                    return
                raw = json.dumps({"data": [{"id": CLAUDE_MODEL}, {"id": "claude-sonnet-5-6"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode())
                self._record(body)
                if status != 200:
                    self.send_response(status)
                    self.end_headers()
                    return
                if self.path.endswith("/v1/messages"):
                    reply = claude_reply(body) if callable(claude_reply) else claude_reply
                    events = claude_events if claude_events is not None else outer.claude_stream(reply)
                else:
                    text = json.dumps(chatgpt_reply(body) if callable(chatgpt_reply) else chatgpt_reply)
                    events = (
                        f"event: response.output_text.delta\ndata: {json.dumps({'type': 'response.output_text.delta', 'delta': text})}\n\n"
                        f"event: response.completed\ndata: {json.dumps({'type': 'response.completed'})}\n\n"
                    )
                raw = events.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)

    @staticmethod
    def claude_stream(reply, stop_reason="end_turn") -> str:
        text = json.dumps(reply)
        half = len(text) // 2
        parts = [
            {"type": "message_start", "message": {"usage": {"input_tokens": 1200, "output_tokens": 1}}},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text[:half]}},
            {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text[half:]}},
            {"type": "message_delta", "delta": {"stop_reason": stop_reason} if stop_reason else {}, "usage": {"output_tokens": 4000}},
            {"type": "message_stop"},
        ]
        return "".join(f"event: {p['type']}\ndata: {json.dumps(p)}\n\n" for p in parts)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def sends(self) -> list[dict]:
        return [r for r in self.requests if r["method"] == "POST"]


class CloudNotesCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.library = Library(self.root / "lib")
        self.lid, self.passages = sn.build_lecture(self.library)
        self.reply = sn.model_reply(self.passages)
        self.vault = AccountVault(self.root / "vault", store=MemoryStore())

    def connect_claude(self, model=CLAUDE_MODEL):
        self.vault.upsert_account(
            AccountMeta(id="claude_api", provider="claude_api", label="Claude", status="connected",
                        billing_note="Billed by Anthropic", available_models=(CLAUDE_MODEL, "claude-sonnet-5-6"), model=model),
            {"api_key": CLAUDE_KEY},
            select=True,
        )

    def connect_chatgpt(self):
        self.vault.upsert_account(
            AccountMeta(id="chatgpt_plan", provider="chatgpt_plan", label="ChatGPT plan", status="connected",
                        billing_note="Plan allowance", scopes=(REQUIRED_CHATGPT_SCOPE,), available_models=("synthetic-gpt",),
                        model="synthetic-gpt", expires_at=time.time() + 3600, client_id="synthetic-client", models_fetched_at=time.time()),
            {"access_token": "synthetic-access-token", "refresh_token": "r", "client_id": "synthetic-client",
             "scope": REQUIRED_CHATGPT_SCOPE},
            select=True,
        )

    def approve(self, provider, account_id, model, **kw):
        preview = prepare_cloud_notes_preview(self.library, self.lid, None, account_id=account_id, provider=provider, model=model, **kw)
        return preview

    def run_claude(self, stand_in, **overrides):
        preview = self.approve("claude_api", "claude_api", CLAUDE_MODEL)
        args = dict(
            account_id="claude_api", redaction_options=None, approved_sha256=preview.sha256,
            expected_provider="claude_api", expected_model=CLAUDE_MODEL, sharing_confirmed=True,
            claude_base_url=stand_in.base,
        )
        args.update(overrides)
        return run_cloud_notes(self.library, self.vault, self.lid, **args)


class ClaudeClientTests(CloudNotesCase):
    def test_claude_key_is_checked_without_lecture_text_and_notes_use_one_request(self):
        with StandIn(claude_reply=self.reply) as stand_in:
            models = ClaudeAPIClient(stand_in.base).list_models(CLAUDE_KEY)
            self.assertEqual(models, (CLAUDE_MODEL, "claude-sonnet-5-6"))
            self.assertEqual([r["method"] for r in stand_in.requests], ["GET"])
            self.assertEqual(stand_in.requests[0]["headers"]["x-api-key"], CLAUDE_KEY)

            self.connect_claude()
            preview = self.approve("claude_api", "claude_api", CLAUDE_MODEL)
            saved = self.run_claude(stand_in)
            sends = stand_in.sends()
            self.assertEqual(len(sends), 1)
            body = sends[0]["body"]
            self.assertEqual(body["messages"], [{"role": "user", "content": preview.outgoing_text}])
            self.assertTrue(body["stream"])
            self.assertEqual(body["model"], CLAUDE_MODEL)
            self.assertEqual(saved["provider"], "claude_api")
            self.assertEqual(saved["document"]["version"], 2)
            self.assertEqual(saved["document"]["usage"]["input_tokens"], 1200)
            self.assertEqual(saved["document"]["usage"]["output_tokens"], 4000)
            # 1200 in at $4 and 4000 out at $20 per million tokens.
            self.assertAlmostEqual(saved["document"]["usage"]["spend_usd"], 0.0848, places=4)

    def test_refused_key_error_never_echoes_the_key(self):
        with StandIn(status=401) as stand_in:
            with self.assertRaises(ProviderError) as ctx:
                ClaudeAPIClient(stand_in.base).list_models(CLAUDE_KEY)
        self.assertNotIn(CLAUDE_KEY, str(ctx.exception))
        self.assertIn("401", str(ctx.exception))

    def test_cut_off_or_unfinished_reply_never_replaces_notes(self):
        self.connect_claude()
        for label, events in (
            ("limit", StandIn.claude_stream(self.reply, stop_reason="max_tokens")),
            ("paused", StandIn.claude_stream(self.reply, stop_reason="pause_turn")),
            ("no reason", StandIn.claude_stream(self.reply, stop_reason=None)),
            ("unfinished", StandIn.claude_stream(self.reply).replace('event: message_stop\ndata: {"type": "message_stop"}\n\n', "")),
        ):
            with self.subTest(label), StandIn(claude_events=events) as stand_in:
                with self.assertRaises(ProviderError):
                    self.run_claude(stand_in)
                self.assertIsNone(self.library.study_notes(self.lid))

    def test_claude_client_refuses_a_non_loopback_stand_in_address(self):
        with self.assertRaises(ValueError):
            ClaudeAPIClient("http://203.0.113.9:8080")


class SameDocumentTests(CloudNotesCase):
    def test_chatgpt_plan_and_claude_write_the_same_document_from_the_same_text(self):
        self.connect_chatgpt()
        self.connect_claude()
        with StandIn(chatgpt_reply=self.reply) as gpt, StandIn(claude_reply=self.reply) as claude:
            self.vault.select("chatgpt_plan")
            preview_gpt = self.approve("chatgpt_plan", "chatgpt_plan", "synthetic-gpt")
            via_gpt = run_cloud_notes(
                self.library, self.vault, self.lid, account_id="chatgpt_plan", redaction_options=None,
                approved_sha256=preview_gpt.sha256, expected_provider="chatgpt_plan", expected_model="synthetic-gpt",
                sharing_confirmed=True, chatgpt_config=ChatGPTAuthConfig(api_base=gpt.base),
            )
            self.vault.select("claude_api")
            via_claude = self.run_claude(claude)
        self.assertEqual(len(gpt.sends()), 1)
        self.assertEqual(gpt.sends()[0]["path"], "/v1/responses")
        self.assertEqual(
            gpt.sends()[0]["body"],
            {"model": "synthetic-gpt", "store": False, "stream": True, "input": [{"role": "user", "content": preview_gpt.outgoing_text}]},
        )
        self.assertEqual(gpt.sends()[0]["headers"]["authorization"], "Bearer synthetic-access-token")
        (claude_post,) = claude.sends()
        self.assertEqual(claude_post["headers"]["x-api-key"], CLAUDE_KEY)
        self.assertEqual(claude_post["body"]["messages"], [{"role": "user", "content": preview_gpt.outgoing_text}])
        self.assertEqual(preview_gpt.outgoing_text, self.approve("claude_api", "claude_api", CLAUDE_MODEL).outgoing_text)
        doc_gpt, doc_claude = via_gpt["document"], via_claude["document"]
        for key in ("source_note", "usage"):
            doc_gpt.pop(key, None)
            doc_claude.pop(key, None)
        self.assertEqual(doc_gpt, doc_claude)
        self.assertEqual(via_gpt["mode"], "notes_cloud")
        # The concept map comes from the same single document, never a second request.
        self.assertEqual([n["title"] for n in self.library.concept_map(self.lid)["nodes"]], ["Discrete quantities", "Continuous densities"])


class ConsentTests(CloudNotesCase):
    def test_redaction_binding_and_confirmation_gate_every_send(self):
        self.connect_claude()
        with self.library.connect() as db:
            db.execute("UPDATE passages SET text=? WHERE id=?", (self.passages[0]["text"] + " Write to prof.example@example.test.", self.passages[0]["id"]))
        with StandIn(claude_reply=self.reply) as stand_in:
            preview = self.approve("claude_api", "claude_api", CLAUDE_MODEL)
            self.assertNotIn("prof.example@example.test", preview.outgoing_text)
            self.assertIn("[email redacted]", preview.outgoing_text)
            self.run_claude(stand_in)
            (post,) = stand_in.sends()
            self.assertEqual(set(post["body"]), {"model", "max_tokens", "stream", "messages"})
            (message,) = post["body"]["messages"]
            self.assertIsInstance(message["content"], str)
            self.assertNotIn("prof.example@example.test", message["content"])
            self.assertEqual(message["content"], preview.outgoing_text)
            stand_in.requests.clear()

            with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
                self.run_claude(stand_in, redaction_options={"custom_terms": "weighted"})
            with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
                self.run_claude(stand_in, include_reconstruction=True)
            with self.assertRaisesRegex(ValueError, "permission to share"):
                self.run_claude(stand_in, sharing_confirmed=False)
            self.assertEqual(stand_in.requests, [])

    def test_selecting_another_account_after_the_preview_sends_nothing(self):
        self.connect_chatgpt()
        self.connect_claude()
        with StandIn(claude_reply=self.reply) as claude, StandIn(chatgpt_reply=self.reply) as gpt:
            preview = self.approve("claude_api", "claude_api", CLAUDE_MODEL)
            self.vault.select("chatgpt_plan")
            with self.assertRaisesRegex(ValueError, "selected AI account changed"):
                run_cloud_notes(
                    self.library, self.vault, self.lid, account_id="claude_api", redaction_options=None,
                    approved_sha256=preview.sha256, expected_provider="claude_api", expected_model=CLAUDE_MODEL,
                    sharing_confirmed=True, claude_base_url=claude.base,
                )
            self.assertEqual(claude.requests + gpt.requests, [])

    def test_retired_account_types_cannot_write_notes(self):
        for provider in ("local_gemma", "local_model", "offline", "prompt_pack"):
            with self.subTest(provider):
                self.vault.upsert_account(
                    AccountMeta(id=provider, provider=provider, label=provider, status="connected", billing_note="-", model="m"),
                    select=True,
                )
                preview = self.approve(provider, provider, "m")
                with self.assertRaisesRegex(ValueError, "can no longer write notes"):
                    run_cloud_notes(
                        self.library, self.vault, self.lid, account_id=provider, redaction_options=None,
                        approved_sha256=preview.sha256, expected_provider=provider, expected_model="m", sharing_confirmed=True,
                    )


class CapAndFailureTests(CloudNotesCase):
    def test_worst_case_above_the_cap_sends_nothing(self):
        self.connect_claude()
        with StandIn(claude_reply=self.reply) as stand_in:
            with self.assertRaisesRegex(ValueError, "above your \\$0.10 cap"):
                self.run_claude(stand_in, max_cost_usd="0.10")
            self.assertEqual(stand_in.requests, [])
            for bad in ("0", "-1", "abc", "nan"):
                with self.subTest(bad), self.assertRaisesRegex(ValueError, "cap"):
                    prepare_cloud_notes_preview(self.library, self.lid, None, account_id="claude_api", provider="claude_api", model=CLAUDE_MODEL, max_cost_usd=bad)
            self.run_claude(stand_in, max_cost_usd=str(DEFAULT_CAP_USD))
            self.assertEqual(len(stand_in.sends()), 1)

    def test_estimate_has_no_bill_for_chatgpt_plan_and_bounds_claude_cost_by_bytes(self):
        self.assertFalse(estimate_cost("chatgpt_plan", "x", "a" * 3000)["billable"])
        # A token is at least one byte: 3,000,000 input tokens at $4 plus 32,000 output tokens at $20 per million.
        self.assertAlmostEqual(estimate_cost("claude_api", CLAUDE_MODEL, "a" * 3_000_000)["worst_case_usd"], 12.64, places=6)
        # Two-byte characters count twice: 1,000 of them are 2,000 input tokens.
        self.assertAlmostEqual(estimate_cost("claude_api", CLAUDE_MODEL, "é" * 1000)["worst_case_usd"], 0.648, places=6)

    def test_a_model_without_a_verified_price_cannot_be_used(self):
        with self.assertRaisesRegex(ValueError, "No verified price for claude-fable-5-2"):
            estimate_cost("claude_api", "claude-fable-5-2", "text")

    def test_cap_equal_to_the_worst_case_minus_a_fraction_of_a_cent_still_refuses(self):
        self.connect_claude()
        preview = self.approve("claude_api", "claude_api", CLAUDE_MODEL)
        worst = estimate_cost("claude_api", CLAUDE_MODEL, preview.outgoing_text)["worst_case_usd"]
        with StandIn(claude_reply=self.reply) as stand_in:
            with self.assertRaisesRegex(ValueError, "above your"):
                self.run_claude(stand_in, max_cost_usd=repr(worst - 0.00001))
            self.assertEqual(stand_in.requests, [])
            self.run_claude(stand_in, max_cost_usd=repr(worst))

    def test_an_unusable_cap_never_blocks_the_unbilled_chatgpt_route(self):
        self.connect_chatgpt()
        with StandIn(chatgpt_reply=self.reply) as gpt:
            preview = self.approve("chatgpt_plan", "chatgpt_plan", "synthetic-gpt", max_cost_usd="0")
            run_cloud_notes(
                self.library, self.vault, self.lid, account_id="chatgpt_plan", redaction_options=None,
                approved_sha256=preview.sha256, expected_provider="chatgpt_plan", expected_model="synthetic-gpt",
                sharing_confirmed=True, max_cost_usd="0", chatgpt_config=ChatGPTAuthConfig(api_base=gpt.base),
            )
            self.assertEqual(len(gpt.sends()), 1)

    def test_provider_failure_keeps_previous_notes(self):
        self.connect_claude()
        with StandIn(claude_reply=self.reply) as ok:
            first = self.run_claude(ok)
        with StandIn(status=529) as down:
            with self.assertRaisesRegex(ProviderError, "overloaded"):
                self.run_claude(down)
            self.assertEqual(len(down.sends()), 1)
        self.assertEqual(self.library.study_notes(self.lid)["created_at"], first["created_at"])
        self.assertIn("overloaded", self.vault.get_account("claude_api").last_error)

    def test_a_failed_selected_request_never_falls_back_to_the_other_connected_provider(self):
        self.connect_chatgpt()
        self.connect_claude()
        self.vault.select("claude_api")
        with StandIn(status=529) as down, StandIn(chatgpt_reply=self.reply) as healthy:
            preview = self.approve("claude_api", "claude_api", CLAUDE_MODEL)
            with self.assertRaisesRegex(ProviderError, "overloaded"):
                run_cloud_notes(
                    self.library, self.vault, self.lid, account_id="claude_api", redaction_options=None,
                    approved_sha256=preview.sha256, expected_provider="claude_api", expected_model=CLAUDE_MODEL,
                    sharing_confirmed=True, claude_base_url=down.base, chatgpt_config=ChatGPTAuthConfig(api_base=healthy.base),
                )
            self.assertEqual(len(down.sends()), 1)
            self.assertEqual(healthy.requests, [])
        self.assertIsNone(self.library.study_notes(self.lid))
        self.assertEqual(self.vault.selected_id(), "claude_api")

    def test_an_overlong_lecture_is_refused_before_any_request(self):
        self.connect_claude()
        with self.library.connect() as db:
            db.execute("UPDATE passages SET text=? WHERE id=?", ("word " * (MAX_OUTGOING_CHARS // 4), self.passages[1]["id"]))
        with StandIn(claude_reply=self.reply) as untouched:
            with self.assertRaisesRegex(ValueError, "too long"):
                self.run_claude(untouched, max_cost_usd="1000")
            self.assertEqual(untouched.requests, [])


class DocumentStructureTests(CloudNotesCase):
    def validate(self, reply=None, **kw):
        return validate_cloud_notes(reply or self.reply, self.passages, self.library.get_lecture(self.lid), provider_label="Claude", model=CLAUDE_MODEL, **kw)

    def test_every_reference_section_is_present_and_computed_locally(self):
        doc, map_data = self.validate()
        self.assertEqual(doc["version"], 2)
        self.assertIn("No audio was sent", doc["source_note"])
        self.assertIn(CLAUDE_MODEL, doc["source_note"])
        self.assertEqual(doc["day"], sn.LECTURE["day"])
        # Timeline times come from the cited passages, covering the lecture in order with no gaps.
        starts = [row["range"]["start"] for row in doc["timeline"]]
        self.assertEqual(starts, [0.0, 20.5, 58.5, 115.5])
        self.assertEqual(doc["timeline"][0]["range"]["end"], 20.0)
        self.assertEqual(doc["timeline_gaps"], [])
        self.assertEqual([len(level["cards"]) for level in doc["map"]["levels"]], [1, 1, 3, 1])
        self.assertTrue(all(c["size"] == "small" for c in doc["map"]["levels"][2]["cards"]))
        types = {b["type"] for t in doc["topics"] for b in t["blocks"]}
        self.assertTrue({"paragraph", "main_idea", "formula", "bullets", "numbered", "table", "cards", "subheading", "note"} <= types)
        self.assertEqual([b["style"] for b in doc["topics"][1]["blocks"] if b["type"] == "numbered"], ["letters"])
        self.assertTrue(any(b.get("lines") and len(b["lines"]) == 1 for b in doc["topics"][0]["blocks"]))
        self.assertEqual([h["id"] for h in doc["highlights"]], ["h-key", "h-problems"])
        self.assertEqual(doc["highlights"][1]["time_note"], "Used throughout the problem set")
        self.assertEqual([len(t["revise"]) for t in doc["topics"]], [2, 1])
        self.assertEqual(len(doc["formula_sheet"]), 2)
        self.assertEqual(len(doc["learning_checklist"]), 2)
        self.assertEqual(len(map_data["nodes"]), 2)
        # sum and integral limits survive validation for display.
        mean = doc["formula_sheet"][0]["math"]["expr"]["items"][2]
        self.assertEqual(mean["type"], "sum")
        self.assertIn("lower", mean)
        self.assertIn("upper", mean)

    def test_unsupported_formula_clock_times_and_fake_quotes_never_reach_the_document(self):
        reply = json.loads(json.dumps(self.reply))
        invented = sn.math({"type": "mi", "value": "E"}, "E = mc^2")
        reply["topics"][0]["blocks"].append({"type": "formula", "math": invented, "sources": [{"passage_id": self.passages[3]["id"], "quote": self.passages[3]["text"]}]})
        reply["topics"][0]["blocks"].append({"type": "paragraph", "text": "Unquoted claim", "sources": [{"passage_id": self.passages[3]["id"], "quote": "never said in class"}]})
        reply["highlights"][1]["time_note"] = "Around 12:30 and 15:00 in class"
        reply["timeline"][0]["start_passage_id"] = 99999
        doc, _ = self.validate(reply)
        self.assertEqual(len(doc["topics"][0]["blocks"]), 8)
        self.assertEqual(doc["withheld"][0]["what"], "formula")
        self.assertFalse(doc["topics"][0]["blocks"][-1]["verified"])
        self.assertNotIn("12:30", doc["highlights"][1]["time_note"])
        self.assertEqual(len(doc["timeline"]), 3)
        self.assertEqual(doc["timeline_gaps"][0]["start"], 0.0)

    def test_a_lecture_without_equations_or_tables_needs_none(self):
        reply = {
            "title": "A talk with no equations",
            "overview": "A short plan.",
            "connections": ["The plan leads to the topic."],
            "map": {"levels": [{"cards": [{"title": "Plan"}]}]},
            "timeline": [{"title": "Everything", "start_passage_id": self.passages[0]["id"], "end_passage_id": self.passages[-1]["id"], "points": []}],
            "topics": [{"id": "only", "title": "One idea", "start_passage_id": self.passages[0]["id"], "end_passage_id": self.passages[0]["id"],
                        "blocks": [{"type": "paragraph", "text": "A plan.", "sources": [{"passage_id": self.passages[0]["id"], "quote": self.passages[0]["text"]}]}]}],
        }
        doc, _ = self.validate(reply)
        self.assertEqual(doc["highlights"], [])
        self.assertEqual(doc["formula_sheet"], [])
        self.assertEqual(doc["progression"], [])


class OfflineReadingTests(CloudNotesCase):
    def test_saved_document_reopens_from_disk_without_any_provider(self):
        self.connect_claude()
        with StandIn(claude_reply=self.reply) as stand_in:
            saved = self.run_claude(stand_in)
        reopened = Library(self.library.directory)
        again = reopened.study_notes(self.lid)
        self.assertEqual(again["document"], saved["document"])
        self.assertEqual(again["document"]["topics"][0]["blocks"][2]["lines"][0]["text"], "μ = Σ_{i=1}^{n} x_i p_i")
        self.assertIsNotNone(reopened.concept_map(self.lid))


class IncompleteAndCancelledRunTests(CloudNotesCase):
    def setUp(self):
        super().setUp()
        self.connect_claude()
        with StandIn(claude_reply=self.reply) as stand_in:
            self.first = self.run_claude(stand_in)
        self.tick_id = self.first["document"]["learning_checklist"][0]["id"]
        self.library.set_checklist_tick(self.lid, self.tick_id, True)
        self.map_before = self.library.concept_map(self.lid)

    def assert_previous_records_untouched(self):
        notes = self.library.study_notes(self.lid)
        self.assertEqual(notes["created_at"], self.first["created_at"])
        self.assertEqual(notes["document"]["topics"], self.first["document"]["topics"])
        self.assertEqual(self.library.concept_map(self.lid), self.map_before)
        self.assertEqual(notes["checklist_state"], {self.tick_id: True})

    def test_a_reply_with_only_a_title_and_one_timeline_row_replaces_nothing(self):
        partial = {
            "title": "Partial",
            "timeline": [{"title": "All", "start_passage_id": self.passages[0]["id"], "end_passage_id": self.passages[-1]["id"], "points": []}],
        }
        with StandIn(claude_reply=partial) as stand_in:
            with self.assertRaisesRegex(ValueError, "missing a usable topics, overview, concept map, connections"):
                self.run_claude(stand_in)
        self.assert_previous_records_untouched()

    def test_a_reply_whose_topics_have_no_content_replaces_nothing(self):
        hollow = json.loads(json.dumps(self.reply))
        for topic in hollow["topics"]:
            topic["blocks"] = []
        with StandIn(claude_reply=hollow) as stand_in:
            with self.assertRaisesRegex(ValueError, "missing a usable topics"):
                self.run_claude(stand_in)
        self.assert_previous_records_untouched()

    def test_cancelling_before_the_request_or_before_saving_keeps_everything(self):
        stopped = threading.Event()
        stopped.set()
        with StandIn(claude_reply=self.reply) as stand_in:
            with self.assertRaisesRegex(ValueError, "Cancelled before sending"):
                self.run_claude(stand_in, cancel_event=stopped)
            self.assertEqual(stand_in.requests, [])

            during = threading.Event()
            real = validate_cloud_notes

            def validate_then_cancel(*args, **kwargs):
                result = real(*args, **kwargs)
                during.set()
                return result

            with mock.patch("lecture_atlas.cloud_notes.validate_cloud_notes", side_effect=validate_then_cancel):
                with self.assertRaisesRegex(ValueError, "Cancelled before saving"):
                    self.run_claude(stand_in, cancel_event=during)
            self.assertEqual(len(stand_in.sends()), 1)
        self.assert_previous_records_untouched()

    def test_cancelling_while_the_chatgpt_token_is_refreshed_sends_no_transcript(self):
        self.connect_chatgpt()
        self.vault.select("chatgpt_plan")
        stopped = threading.Event()
        with StandIn(chatgpt_reply=self.reply) as gpt:
            preview = self.approve("chatgpt_plan", "chatgpt_plan", "synthetic-gpt")
            with mock.patch("lecture_atlas.mapper._ensure_chatgpt_token", side_effect=lambda *a, **k: (stopped.set(), "refreshed")[1]):
                with self.assertRaisesRegex(ValueError, "Cancelled before sending"):
                    run_cloud_notes(
                        self.library, self.vault, self.lid, account_id="chatgpt_plan", redaction_options=None,
                        approved_sha256=preview.sha256, expected_provider="chatgpt_plan", expected_model="synthetic-gpt",
                        sharing_confirmed=True, chatgpt_config=ChatGPTAuthConfig(api_base=gpt.base), cancel_event=stopped,
                    )
            self.assertEqual(gpt.requests, [])
        self.assert_previous_records_untouched()


class EquationEvidenceTests(CloudNotesCase):
    def validate(self, edit):
        reply = json.loads(json.dumps(self.reply))
        edit(reply)
        return validate_cloud_notes(reply, self.passages, self.library.get_lecture(self.lid), provider_label="Claude", model=CLAUDE_MODEL)

    def withheld(self, doc):
        return {(w["what"], w["reason"]) for w in doc["withheld"]}

    def test_an_inline_equation_the_cited_words_do_not_say_is_dropped_not_printed(self):
        unspoken = sn.math(sn._row(sn._num("E"), sn._mo("="), sn._num("m")), "E = mc^2", "e equals m c squared")
        doc, _ = self.validate(lambda r: r["topics"][0]["blocks"].append(
            {"type": "paragraph", "text": ["Energy: ", {"math": unspoken}, " follows."], "sources": [sn._src(self.passages[3])]}
        ))
        printed = json.dumps(doc["topics"])
        self.assertNotIn("mc^2", printed)
        self.assertIn(("inline equation", "no spoken support in the transcript"), self.withheld(doc))

    def test_a_card_a_map_card_and_a_sheet_entry_need_their_own_spoken_support(self):
        unspoken = sn.math(sn._row(sn._num("E"), sn._mo("="), sn._num("m")), "E = mc^2", "e equals m c squared")

        def edit(r):
            r["topics"][0]["blocks"].append({"type": "cards", "cards": [{"title": "Energy", "math": unspoken}], "sources": [sn._src(self.passages[3])]})
            r["map"]["levels"][0]["cards"][0]["math"] = unspoken
            r["map"]["levels"][0]["cards"][0]["sources"] = [sn._src(self.passages[3])]
            r["formula_sheet"].append({"label": "Energy", "math": unspoken, "sources": [sn._src(self.passages[3])]})

        doc, _ = self.validate(edit)
        self.assertEqual(
            {w["what"] for w in doc["withheld"]},
            {"card formula", "map card formula", "formula sheet entry"},
        )
        self.assertNotIn("mc^2", json.dumps([doc["topics"], doc["map"], doc["formula_sheet"]]))

    def test_a_repeat_must_match_the_supported_equation_exactly_including_case(self):
        supported = sn.NORM_STEP1
        shouted = sn.math(sn._row(sn._num("C"), sn._num("A"), sn._mo("="), sn._mn("1")), "C A = 1", "capital c capital a equals one")
        doc, _ = self.validate(lambda r: r["timeline"][0]["points"].extend([[{"math": supported}], [{"math": shouted}]]))
        points = json.dumps(doc["timeline"][0]["points"])
        self.assertIn("c a = 1", points)
        self.assertNotIn("C A = 1", points)

    def validate_with_words(self, words, quote, math_obj):
        passages = [dict(p) for p in self.passages]
        passages[3]["text"] = words
        reply = json.loads(json.dumps(self.reply))
        reply["topics"][0]["blocks"].append(
            {"type": "paragraph", "text": ["Check: ", {"math": math_obj}], "sources": [sn._src(passages[3], quote)]}
        )
        doc, _ = validate_cloud_notes(reply, passages, self.library.get_lecture(self.lid), provider_label="Claude", model=CLAUDE_MODEL)
        return doc

    def test_a_spoken_minus_does_not_support_a_printed_plus(self):
        def equation(op):
            return sn.math(sn._row(sn._num("x"), sn._mo(op), sn._num("y"), sn._mo("="), sn._num("z")), f"x {op} y = z", f"x {op} y = z")

        plus, minus = equation("+"), equation("-")
        words = "Write x - y = z here."
        self.assertIn(("inline equation", "no spoken support in the transcript"), self.withheld(self.validate_with_words(words, "x - y = z", plus)))
        self.assertEqual(self.withheld(self.validate_with_words(words, "x - y = z", minus)), set())

    def test_a_spoken_one_is_not_found_inside_ten(self):
        one = sn.math(sn._row(sn._num("x"), sn._mo("="), sn._mn("1")), "x = 1", "x equals 1")
        doc = self.validate_with_words("We found x equals 10 today.", "x equals 10", one)
        self.assertIn(("inline equation", "no spoken support in the transcript"), self.withheld(doc))

    def test_a_repeat_with_the_same_printed_text_but_another_expression_is_dropped(self):
        other = sn.math(sn._row(sn._num("c"), sn._num("a"), sn._mo("="), sn._mn("2")), "c a = 1", "c a equals two")
        doc, _ = self.validate(lambda r: r["timeline"][0]["points"].extend([[{"math": sn.NORM_STEP1}], [{"math": other}]]))
        self.assertIn(("inline equation", "no spoken support in the transcript"), self.withheld(doc))

    def test_a_malformed_expression_is_listed_instead_of_silently_disappearing(self):
        broken = {"expr": {"type": "not-a-node"}, "text": "x ?? y", "spoken": "x y"}
        doc, _ = self.validate(lambda r: r["topics"][0]["blocks"].append(
            {"type": "paragraph", "text": ["See ", {"math": broken}], "sources": [sn._src(self.passages[3])]}
        ))
        self.assertIn(("inline equation", "malformed equation"), self.withheld(doc))

    def test_a_map_summary_is_never_taken_from_an_unverified_paragraph(self):
        def edit(r):
            first = r["topics"][1]
            first["blocks"].insert(0, {"type": "paragraph", "text": ["A claim nobody said."], "sources": [{"passage_id": self.passages[5]["id"], "quote": "never said in class"}]})

        _, map_data = self.validate(edit)
        summaries = [n["summary"] for n in map_data["nodes"]]
        self.assertNotIn("A claim nobody said.", summaries)


class SampleTestTests(CloudNotesCase):
    def sample_reply(self):
        with _sample_library() as (library, lecture_id):
            passages = library.passages(lecture_id)
        first, last = passages[0], passages[-1]
        return {
            "title": "Sample chapter",
            "overview": "A bundled chapter.",
            "connections": ["One idea follows another."],
            "timeline": [{"title": "Whole chapter", "start_passage_id": first["id"], "end_passage_id": last["id"], "points": []}],
            "map": {"levels": [{"cards": [{"title": "Chapter"}]}]},
            "topics": [{
                "id": "t1", "title": "Chapter", "start_passage_id": first["id"], "end_passage_id": last["id"],
                "blocks": [{"type": "paragraph", "text": ["It opens the chapter."], "sources": [{"passage_id": first["id"], "quote": first["text"]}]}],
            }],
        }

    def test_sample_test_sends_only_the_bundled_chapter_and_saves_nothing(self):
        self.connect_claude()
        account = self.vault.get_account("claude_api")
        preview = prepare_sample_test(account)
        self.assertNotIn(self.passages[0]["text"], preview.outgoing_text)
        before = self.library.catalog()
        with StandIn(claude_reply=self.sample_reply()) as stand_in:
            result = run_sample_test(self.vault, "claude_api", approved_sha256=preview.sha256, claude_base_url=stand_in.base)
            (post,) = stand_in.sends()
            self.assertEqual(post["body"]["messages"][0]["content"], preview.outgoing_text)
        self.assertTrue(result["ok"])
        self.assertEqual(self.library.catalog(), before)
        self.assertIsNone(self.library.study_notes(self.lid))

    def test_sample_test_keeps_the_digest_selection_and_cost_guards(self):
        self.connect_claude()
        self.connect_chatgpt()
        self.vault.select("claude_api")
        preview = prepare_sample_test(self.vault.get_account("claude_api"))
        with StandIn(claude_reply=self.sample_reply()) as stand_in:
            kwargs = {"claude_base_url": stand_in.base}
            with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
                run_sample_test(self.vault, "claude_api", approved_sha256="0" * 64, **kwargs)
            with self.assertRaisesRegex(ValueError, "above your"):
                run_sample_test(self.vault, "claude_api", approved_sha256=preview.sha256, max_cost_usd="0.0001", **kwargs)
            self.vault.select("chatgpt_plan")
            with self.assertRaisesRegex(ValueError, "Select this account first"):
                run_sample_test(self.vault, "claude_api", approved_sha256=preview.sha256, **kwargs)
            self.assertEqual(stand_in.requests, [])


class DesktopJourneyTests(CloudNotesCase):
    """The app's own handlers, driven in the order a person uses them, against loopback stand-ins."""

    def setUp(self):
        super().setUp()
        from lecture_atlas.__main__ import Desktop

        self.events: list[tuple] = []
        self.desktop = object.__new__(Desktop)
        self.desktop.library = self.library
        self.desktop.vault = self.vault
        self.desktop.selection_epoch = 0
        self.desktop.notes_busy = False
        self.desktop._notes_cancel = threading.Event()
        self.desktop.notify = lambda event, value=None, **details: self.events.append((event, value, details))
        self.desktop._idle_notify = self.desktop.notify

    def last(self, name):
        return next(value for event, value, _ in reversed(self.events) if event == name)

    def notes_message(self, preview, **extra):
        message = {
            "lecture": self.lid, "account_id": "claude_api", "options": None, "approved_sha256": preview["sha256"],
            "expected_provider": "claude_api", "expected_model": CLAUDE_MODEL, "sharing_confirmed": True,
            "include_reconstruction": False, "max_cost_usd": "3", "request_id": 1,
        }
        message.update(extra)
        return message

    def test_connect_test_switch_review_save_and_reopen(self):
        sample_reply = SampleTestTests.sample_reply(self)
        with StandIn(claude_reply=sample_reply) as sample_claude, StandIn(chatgpt_reply=sample_reply) as sample_gpt:
            self.desktop.claude_base_url = sample_claude.base
            self.desktop._handle_connect_claude(f"  {CLAUDE_KEY} ", "")
            self.assertEqual(self.vault.selected_id(), "claude_api")
            self.assertEqual(self.vault.get_account("claude_api").available_models, (CLAUDE_MODEL, "claude-sonnet-5-6"))
            self.assertEqual([r["method"] for r in sample_claude.requests], ["GET"])

            self.desktop._handle_preview_sample_test({"account_id": "claude_api"})
            offer = self.last("sample_test_preview")
            self.assertTrue(offer["estimated_cost_short"].startswith("worst case $"))
            self.desktop._handle_run_sample_test({"account_id": "claude_api", "approved_sha256": offer["sha256"], "max_cost_usd": ""})
            self.assertIn("Sample test passed", self.last("account_notice"))
            self.assertEqual(len(sample_claude.sends()), 1)

            self.connect_chatgpt()
            self.desktop.chatgpt_config = ChatGPTAuthConfig(api_base=sample_gpt.base)
            self.desktop._handle_select_account("chatgpt_plan")
            self.desktop._handle_preview_sample_test({"account_id": "chatgpt_plan"})
            self.assertEqual(self.last("sample_test_preview")["estimated_cost_short"], "no separate bill")
            self.desktop._handle_run_sample_test({"account_id": "chatgpt_plan", "approved_sha256": self.last("sample_test_preview")["sha256"], "max_cost_usd": ""})
            self.assertEqual(len(sample_gpt.sends()), 1)
        self.assertIsNone(self.library.study_notes(self.lid))

        with StandIn(claude_reply=self.reply) as claude, StandIn(chatgpt_reply=self.reply) as gpt:
            self.desktop.claude_base_url = claude.base
            self.desktop._handle_select_account("claude_api")
            self.desktop._handle_preview_notes_consent({
                "lecture": self.lid, "options": None, "account_id": "claude_api", "provider": "claude_api",
                "model": CLAUDE_MODEL, "include_reconstruction": False, "max_cost_usd": "3", "request_id": 1,
            })
            preview = self.last("notes_consent_preview")

            self.desktop._handle_select_account("chatgpt_plan")
            self.desktop._handle_run_study_notes(self.notes_message(preview))
            self.assertIn("selected AI account changed", self.last("notes_error"))
            self.assertEqual(claude.requests + gpt.requests, [])
            self.assertIsNone(self.library.study_notes(self.lid))

            self.desktop._handle_select_account("claude_api")
            self.desktop._handle_run_study_notes(self.notes_message(preview))
            saved = self.last("notes_saved")
            self.assertEqual(saved["notes"]["document"]["version"], 2)
            self.assertEqual(len(claude.sends()), 1)
            self.assertEqual(gpt.requests, [])

        reopened = Library(self.library.directory)
        self.assertEqual(reopened.study_notes(self.lid)["document"], saved["notes"]["document"])
        self.assertEqual(len(reopened.concept_map(self.lid)["nodes"]), 2)

    def test_a_claude_key_is_not_kept_when_the_keyring_fails(self):
        def no_keyring():
            raise RuntimeError("no session keyring")

        self.desktop.vault = AccountVault(self.root / "plain", secret_store_factory=no_keyring)
        with StandIn() as stand_in:
            self.desktop.claude_base_url = stand_in.base
            self.desktop._handle_connect_claude(CLAUDE_KEY, "")
        self.assertIn("system keyring is not available", self.last("account_error"))
        self.assertNotIn(CLAUDE_KEY, json.dumps(self.events))
        self.assertFalse((self.root / "plain" / "credentials.vault.json").exists())


class CredentialStorageTests(unittest.TestCase):
    def test_a_claude_key_is_refused_rather_than_written_to_a_plain_file_when_the_keyring_fails(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        def no_keyring():
            raise RuntimeError("no session keyring")

        vault = AccountVault(root, secret_store_factory=no_keyring)
        meta = AccountMeta(id="claude_api", provider="claude_api", label="Claude", status="connected", billing_note="-", model=CLAUDE_MODEL)
        with self.assertRaisesRegex(ValueError, "system keyring is not available"):
            vault.upsert_account(meta, {"api_key": CLAUDE_KEY}, select=True, require_keyring=True)
        self.assertFalse((root / "credentials.vault.json").exists())
        self.assertIsNone(vault.get_account("claude_api"))

    def test_a_claude_key_goes_to_the_keyring_when_it_works(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))

        class Keyring(MemoryStore):
            backend_name = "secret-1"

        keyring = Keyring()
        vault = AccountVault(root, secret_store_factory=lambda: keyring)
        meta = AccountMeta(id="claude_api", provider="claude_api", label="Claude", status="connected", billing_note="-", model=CLAUDE_MODEL)
        vault.upsert_account(meta, {"api_key": CLAUDE_KEY}, select=True, require_keyring=True)
        self.assertEqual(json.loads(keyring.get("claude_api")), {"api_key": CLAUDE_KEY})
        self.assertFalse((root / "credentials.vault.json").exists())


class GemmaCleanupTests(unittest.TestCase):
    def test_gemma_files_are_removed_only_when_asked_and_links_are_not_followed(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        library_dir = root / "lib"
        model_dir = library_dir / "models" / "gemma-4" / "rev1"
        model_dir.mkdir(parents=True)
        (model_dir / "model.gguf").write_bytes(b"x" * 1000)
        (library_dir / "gemma_config.json").write_text("{}")
        outside = root / "elsewhere"
        outside.mkdir()
        (outside / "keep.txt").write_text("keep")
        os.symlink(outside, model_dir / "link-out")
        (library_dir / "library.sqlite").write_text("lecture data")

        status = gemma_files_status(library_dir)
        self.assertTrue(status["present"])
        self.assertEqual(status["bytes"], 1000 + len("{}"))
        self.assertTrue((model_dir / "model.gguf").exists(), "status check never deletes")

        self.assertEqual(delete_gemma_files(library_dir), 1002)
        self.assertFalse((library_dir / "models").exists())
        self.assertFalse((library_dir / "gemma_config.json").exists())
        self.assertEqual((outside / "keep.txt").read_text(), "keep")
        self.assertEqual((library_dir / "library.sqlite").read_text(), "lecture data")
        self.assertEqual(gemma_files_status(library_dir), {"present": False, "bytes": 0, "unexpected": []})
        self.assertEqual(delete_gemma_files(library_dir), 0)

    def test_a_linked_models_folder_or_a_folder_named_like_a_setting_stops_the_deletion(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        library_dir = root / "lib"
        library_dir.mkdir()
        outside = root / "elsewhere"
        (outside / "gemma-4").mkdir(parents=True)
        (outside / "gemma-4" / "keep.bin").write_bytes(b"keep")
        os.symlink(outside, library_dir / "models")
        (library_dir / "gemma_config.json").mkdir()
        (library_dir / "gemma_config.json" / "inner.txt").write_text("keep")
        (library_dir / "gemma_candidate.json").write_text("{}")

        status = gemma_files_status(library_dir)
        self.assertEqual(sorted(status["unexpected"]), ["gemma_config.json", "models"])
        with self.assertRaisesRegex(ValueError, "Nothing was deleted"):
            delete_gemma_files(library_dir)
        self.assertEqual((outside / "gemma-4" / "keep.bin").read_bytes(), b"keep")
        self.assertEqual((library_dir / "gemma_config.json" / "inner.txt").read_text(), "keep")
        self.assertTrue((library_dir / "gemma_candidate.json").exists())


if __name__ == "__main__":
    unittest.main()
