"""One selected cloud provider writes the whole study document from approved transcript text, in two requests.

Intent (the person's words): "Split generation into two passes. The first extracts topics, timestamps and claims. The
second writes the notes from that extraction", "Allow standard knowledge, but label it" and their study-note rules.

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

from lecture_atlas import redaction
from lecture_atlas.cloud_notes import (
    MAX_OUTGOING_CHARS,
    _sample_library,
    check_topic_list,
    follow_up_bytes,
    notes_estimate,
    notes_request_text,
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
    parse_model_json,
)
from lecture_atlas.redaction import RedactionOptions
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
        self.reply = sn.full_reply(self.passages)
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

    def assert_second_request(self, text, preview):
        """The second request is the shown instructions followed by the checked list, and nothing of the transcript's own layout."""
        head, _, listed = text.partition("\n\nEXTRACTED TOPICS:\n")
        self.assertEqual(head, preview.follow_up_instructions)
        self.assertEqual([t["title"] for t in json.loads(listed)["topics"]], ["Discrete quantities", "Continuous densities"])
        self.assertNotIn(self.passages[0]["text"], text, "a passage no claim quotes has no reason to be sent twice")


class ClaudeClientTests(CloudNotesCase):
    def test_claude_key_is_checked_without_lecture_text_and_notes_use_two_requests(self):
        with StandIn(claude_reply=self.reply) as stand_in:
            models = ClaudeAPIClient(stand_in.base).list_models(CLAUDE_KEY)
            self.assertEqual(models, (CLAUDE_MODEL, "claude-sonnet-5-6"))
            self.assertEqual([r["method"] for r in stand_in.requests], ["GET"])
            self.assertEqual(stand_in.requests[0]["headers"]["x-api-key"], CLAUDE_KEY)

            self.connect_claude()
            preview = self.approve("claude_api", "claude_api", CLAUDE_MODEL)
            saved = self.run_claude(stand_in)
            sends = stand_in.sends()
            self.assertEqual(len(sends), 2)
            self.assertEqual(sends[0]["body"]["messages"], [{"role": "user", "content": preview.outgoing_text}])
            self.assert_second_request(sends[1]["body"]["messages"][0]["content"], preview)
            for send in sends:
                self.assertTrue(send["body"]["stream"])
                self.assertEqual(send["body"]["model"], CLAUDE_MODEL)
            self.assertEqual(saved["provider"], "claude_api")
            self.assertEqual(saved["document"]["version"], 3)
            # Each reply reports 1200 in at $4 and 4000 out at $20 per million tokens.
            self.assertEqual(
                saved["document"]["usage"], {"input_tokens": 2400, "output_tokens": 8000, "requests": 2, "spend_usd": 0.1696}
            )

    def test_refused_key_error_never_echoes_the_key(self):
        with StandIn(status=401) as stand_in:
            with self.assertRaises(ProviderError) as ctx:
                ClaudeAPIClient(stand_in.base).list_models(CLAUDE_KEY)
        self.assertNotIn(CLAUDE_KEY, str(ctx.exception))
        self.assertIn("401", str(ctx.exception))

    def test_cut_off_or_unfinished_reply_never_replaces_notes(self):
        self.connect_claude()
        topics = sn.topic_reply(self.passages)
        for label, events in (
            ("limit", StandIn.claude_stream(topics, stop_reason="max_tokens")),
            ("paused", StandIn.claude_stream(topics, stop_reason="pause_turn")),
            ("no reason", StandIn.claude_stream(topics, stop_reason=None)),
            ("unfinished", StandIn.claude_stream(topics).replace('event: message_stop\ndata: {"type": "message_stop"}\n\n', "")),
        ):
            with self.subTest(label), StandIn(claude_events=events) as stand_in:
                with self.assertRaises(ProviderError):
                    self.run_claude(stand_in)
                self.assertEqual(len(stand_in.sends()), 1, "an unusable first reply stops the second request")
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
        self.assertEqual([r["path"] for r in gpt.sends()], ["/v1/responses"] * 2)
        self.assert_second_request(gpt.sends()[1]["body"]["input"][0]["content"], preview_gpt)
        self.assertEqual(
            gpt.sends()[0]["body"],
            {"model": "synthetic-gpt", "store": False, "stream": True, "input": [{"role": "user", "content": preview_gpt.outgoing_text}]},
        )
        self.assertEqual({r["headers"]["authorization"] for r in gpt.sends()}, {"Bearer synthetic-access-token"})
        self.assertEqual({r["headers"]["x-api-key"] for r in claude.sends()}, {CLAUDE_KEY})
        self.assertEqual(
            [r["body"]["messages"][0]["content"] for r in claude.sends()],
            [r["body"]["input"][0]["content"] for r in gpt.sends()],
        )
        self.assertEqual(preview_gpt.outgoing_text, self.approve("claude_api", "claude_api", CLAUDE_MODEL).outgoing_text)
        doc_gpt, doc_claude = via_gpt["document"], via_claude["document"]
        for key in ("source_note", "usage"):
            doc_gpt.pop(key, None)
            doc_claude.pop(key, None)
        self.assertEqual(doc_gpt, doc_claude)
        self.assertEqual(via_gpt["mode"], "notes_cloud")
        # The side map comes from the checked topic list, never a third request.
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
            for post in stand_in.sends():
                self.assertEqual(set(post["body"]), {"model", "max_tokens", "stream", "messages"})
                (message,) = post["body"]["messages"]
                self.assertIsInstance(message["content"], str)
                self.assertNotIn("prof.example@example.test", message["content"])
            self.assertEqual(stand_in.sends()[0]["body"]["messages"][0]["content"], preview.outgoing_text)
            stand_in.requests.clear()

            with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
                self.run_claude(stand_in, redaction_options={"custom_terms": "weighted"})
            with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
                self.run_claude(stand_in, include_reconstruction=True)
            with self.assertRaisesRegex(ValueError, "permission to share"):
                self.run_claude(stand_in, sharing_confirmed=False)
            self.assertEqual(stand_in.requests, [])

    def test_the_first_notes_request_lists_passages_without_clock_times(self):
        # Intent: "Request 1 also drops clock ranges, which the app never reads back."
        sent = self.approve("claude_api", "claude_api", CLAUDE_MODEL).outgoing_text
        lines = sent.partition("\n\nLECTURE PASSAGES:\n")[2].split("\n")
        self.assertEqual(lines, [f"[p:{p['id']}] [{p['tag']}] {p['text']}" for p in self.passages])

    def test_the_review_holds_both_requests_and_one_yes_covers_no_other_instructions(self):
        # Intent: "Consent, preview and cost must stay true for two requests."
        self.connect_claude()
        shown = self.approve("claude_api", "claude_api", CLAUDE_MODEL).to_dict()
        self.assertEqual(shown["follow_up_instructions"], redaction.NOTES_INSTRUCTIONS)
        self.assertTrue(shown["estimated_cost"].startswith("Two requests."))
        with StandIn(claude_reply=self.reply) as stand_in, \
                mock.patch("lecture_atlas.redaction.NOTES_INSTRUCTIONS", "Something nobody reviewed."):
            with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
                self.run_claude(stand_in, approved_sha256=shown["sha256"])
            self.assertEqual(stand_in.requests, [])

    def test_the_second_request_carries_no_private_word_the_first_reply_guessed(self):
        # Intent: redaction covers "each send"; the first reply is new text that no one reviewed.
        topics = sn.topic_reply(self.passages)
        topics["topics"][0]["claims"][0]["text"] = "Ask prof.example@example.test about the mean."
        topics["topics"][0]["summary"] = "Details at https://example.test/mean and from Dr Weighted."
        preview = self.approve("claude_api", "claude_api", CLAUDE_MODEL)
        options = RedactionOptions.from_dict({"custom_terms": "Weighted"})
        sent = notes_request_text(preview, check_topic_list(topics, self.passages, self.library.get_lecture(self.lid), options))
        for private in ("prof.example@example.test", "https://example.test/mean", "Dr Weighted"):
            self.assertNotIn(private, sent)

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
            self.assertEqual(len(stand_in.sends()), 2)

    def test_estimate_has_no_bill_for_chatgpt_plan_and_bounds_claude_cost_by_bytes(self):
        self.assertFalse(estimate_cost("chatgpt_plan", "x", "a" * 3000)["billable"])
        # A token is at least one byte: 3,000,000 input tokens at $4 plus 32,000 output tokens at $20 per million.
        self.assertAlmostEqual(estimate_cost("claude_api", CLAUDE_MODEL, "a" * 3_000_000)["worst_case_usd"], 12.64, places=6)
        # Two-byte characters count twice: 1,000 of them are 2,000 input tokens.
        self.assertAlmostEqual(estimate_cost("claude_api", CLAUDE_MODEL, "é" * 1000)["worst_case_usd"], 0.648, places=6)

    def test_the_worst_case_adds_the_longest_second_request_to_the_first(self):
        # Intent: "The spending cap covers both and refuses before the first."
        # 1,000 + 500,000 input tokens at $4 and twice 32,000 output tokens at $20 per million.
        both = estimate_cost("claude_api", CLAUDE_MODEL, "a" * 1000, follow_up_bytes=500_000)
        self.assertAlmostEqual(both["worst_case_usd"], 3.284, places=6)
        preview = self.approve("claude_api", "claude_api", CLAUDE_MODEL)
        listed = check_topic_list(sn.topic_reply(self.passages), self.passages, self.library.get_lecture(self.lid), RedactionOptions())
        self.assertLess(len(notes_request_text(preview, listed).encode()), follow_up_bytes(preview))
        listed["topics"][0]["claims"][0]["text"] = "é" * 60_000
        with self.assertRaisesRegex(ValueError, "too long for the second request"):
            notes_request_text(preview, listed)

    def test_a_model_without_a_verified_price_cannot_be_used(self):
        with self.assertRaisesRegex(ValueError, "No verified price for claude-fable-5-2"):
            estimate_cost("claude_api", "claude-fable-5-2", "text")

    def test_cap_equal_to_the_worst_case_minus_a_fraction_of_a_cent_still_refuses(self):
        self.connect_claude()
        preview = self.approve("claude_api", "claude_api", CLAUDE_MODEL)
        worst = notes_estimate(preview, "claude_api", CLAUDE_MODEL)["worst_case_usd"]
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
            self.assertEqual(len(gpt.sends()), 2)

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


class ReplyCase(CloudNotesCase):
    """Checks one edited pair of replies directly; no provider is involved."""

    def validate(self, edit=None, *, topics=None, passages=None, **kw):
        passages = passages or self.passages
        lecture = self.library.get_lecture(self.lid)
        listed = check_topic_list(topics or sn.topic_reply(passages), passages, lecture, RedactionOptions())
        notes = sn.notes_reply()
        if edit:
            edit(notes)
        return validate_cloud_notes(notes, listed, passages, lecture, provider_label="Claude", model=CLAUDE_MODEL, **kw)


class DocumentStructureTests(ReplyCase):
    def test_every_reference_section_is_present_and_computed_locally(self):
        doc, map_data = self.validate()
        self.assertEqual(doc["version"], 3)
        self.assertIn("No audio was sent", doc["source_note"])
        self.assertIn(CLAUDE_MODEL, doc["source_note"])
        self.assertEqual(doc["day"], sn.LECTURE["day"])
        # Topic times come from the cited passages; the opening passage no topic covers is reported.
        self.assertEqual([(t["range"]["start"], t["range"]["end"]) for t in doc["topics"]], [(8.5, 58.0), (58.5, 126.0)])
        self.assertEqual([(g["start"], g["end"]) for g in doc["timeline_gaps"]], [(0.0, 8.0)])
        # The sheet is collected from the main formulas and key results, each once.
        self.assertEqual(
            [f["latex"] for f in doc["formula_sheet"]],
            [sn.MEAN, "\\sigma^2 = \\sum x_i^2 p_i - \\mu^2", sn.DENSITY, sn.CONSTANT],
        )
        self.assertEqual([f["origin"] for f in doc["formula_sheet"]], ["lecture", "standard", "lecture", "lecture"])
        self.assertEqual(len(doc["learning_checklist"]), 2)
        self.assertEqual(len(map_data["nodes"]), 2)
        self.assertEqual((doc["withheld"], doc["shortfalls"], doc["flagged_items"]), ([], [], 0))

    def test_unsupported_formula_clock_times_and_fake_quotes_never_pass_as_said_in_the_lecture(self):
        topics = sn.topic_reply(self.passages)
        topics["topics"][0]["claims"][2]["sources"][0]["quote"] = "never said in class"
        topics["topics"].append({"id": "x", "title": "Around 12:30", "start_passage_id": 99999, "end_passage_id": 99999,
                                 "claims": [{"kind": "statement", "text": "Nowhere", "sources": []}]})

        def edit(notes):
            notes["topics"][0]["meaning"] += [
                {"type": "formula", "name": "Energy", "latex": "E = mc^2", "spoken": "e equals m c squared", "conditions": None,
                 "key_result": True, "origin": "lecture", "claims": ["c1"]},
                {"type": "paragraph", "text": "Unquoted claim", "origin": "lecture", "claims": ["c3"]},
            ]

        doc, _ = self.validate(edit, topics=topics)
        self.assertEqual(len(doc["topics"]), 2)
        energy, unquoted = doc["topics"][0]["meaning"][-2:]
        self.assertEqual((energy["matched"], energy["key_result"]), (False, False))
        self.assertFalse(unquoted["matched"])
        self.assertNotIn("E = mc^2", json.dumps(doc["formula_sheet"]))
        self.assertEqual(doc["flagged_items"], 2)

    def test_a_lecture_without_equations_or_tables_needs_none(self):
        topics = {"title": "A talk with no equations", "main_topic": "A plan.", "topics": [
            {"id": "only", "title": "One idea", "start_passage_id": self.passages[0]["id"], "end_passage_id": self.passages[0]["id"],
             "summary": "A plan.", "claims": [sn._claim("statement", "A plan.", self.passages[0])]}]}

        def edit(notes):
            notes.update(
                central_formula=None, learning_checklist=[], map={"nodes": [{"id": "plan", "title": "Plan"}], "links": []},
                topics=[{"id": "t1", "idea": {"text": "A plan.", "origin": "lecture", "claims": ["c1"]}, "main_formula": None}],
            )

        doc, _ = self.validate(edit, topics=topics)
        self.assertEqual(doc["formula_sheet"], [])
        self.assertIsNone(doc["topics"][0]["main_formula"])

    def test_a_real_reply_for_the_bundled_chapter_passes_every_check(self):
        with _sample_library() as (library, _):
            lecture = next(lec for lec in library.catalog() if "Symmetric matrix" in lec["title"])
            passages = library.passages(lecture["id"])
            listed = check_topic_list(sn.SAMPLE_REPLIES["topics"], passages, lecture, RedactionOptions())
            doc, _ = validate_cloud_notes(sn.SAMPLE_REPLIES["notes"], listed, passages, lecture)
        self.assertEqual((doc["withheld"], doc["shortfalls"], doc["flagged_items"]), ([], [], 0))
        # The chapter says its board proof was missed; the notes supply the bound and say it is added.
        bound = doc["topics"][1]["main_formula"]
        self.assertEqual((bound["latex"], bound["origin"]), (r"\frac{x^{T}Ax}{x^{T}x} \ge \lambda_{\min}(A)", "standard"))


class StandardKnowledgeTests(ReplyCase):
    """Intent: the person's two examples of what the strict transcript rule cost, and "allow standard knowledge, but label it"."""

    def garbled(self, spoken, latex, text):
        passages = [dict(p) for p in self.passages]
        passages[2]["text"] = spoken
        topics = sn.topic_reply(passages)
        topics["topics"][0]["claims"][1] = sn._claim("formula", text, passages[2], latex, garbled=True)
        return passages, topics

    def test_cosine_even_and_sine_odd_survive_a_transcript_that_swaps_them(self):
        passages, topics = self.garbled("So one of these is even and the sign one is, uh, the cosign is odd.", None, "Garbled parity labels.")
        table = {"type": "table", "headers": ["Function", "Parity"], "rows": [["$\\cos x$", "even"], ["$\\sin x$", "odd"]],
                 "origin": "standard", "claims": ["c2"]}
        doc, _ = self.validate(lambda n: n["topics"][0]["meaning"].append(table), topics=topics, passages=passages)
        kept = doc["topics"][0]["meaning"][-1]
        self.assertEqual(
            [[cell[0]["math"]["latex"] if isinstance(cell[0], dict) else cell[0] for cell in row] for row in kept["rows"]],
            [[r"\cos x", "even"], [r"\sin x", "odd"]],
        )
        self.assertEqual((kept["origin"], kept["matched"]), ("standard", True))
        self.assertEqual(doc["withheld"], [])

    def test_the_third_taylor_term_heard_as_f_double_dash_keeps_its_correct_derivative(self):
        passages, topics = self.garbled("plus h cubed over three factorial F double dash of x naught", None, "Garbled third term.")
        taylor = r"f(x_0+h) = f(x_0) + h f'(x_0) + \frac{h^2}{2!} f''(x_0) + \frac{h^3}{3!} f'''(x_0) + \cdots"
        formula = {"type": "formula", "name": "Taylor series", "latex": taylor, "spoken": None, "conditions": None, "key_result": True,
                   "origin": "standard", "claims": ["c2"]}
        doc, _ = self.validate(lambda n: n["topics"][0].update(main_formula=formula), topics=topics, passages=passages)
        kept = doc["topics"][0]["main_formula"]
        self.assertEqual((kept["latex"], kept["origin"], kept["matched"], kept["key_result"]), (taylor, "standard", True, True))
        self.assertEqual((doc["formula_sheet"][0]["latex"], doc["formula_sheet"][0]["origin"]), (taylor, "standard"))
        self.assertEqual(doc["withheld"], [])

    def test_a_block_without_an_origin_is_never_presented_as_said_in_the_lecture(self):
        doc, _ = self.validate(lambda n: n["topics"][0]["idea"].pop("origin"))
        self.assertEqual(doc["topics"][0]["idea"]["origin"], "standard")

    def test_an_example_or_remark_the_lecture_never_gave_is_withheld(self):
        # Intent: "Never invent examples, numbers, applications or remarks and attribute them to the lecture."
        def edit(notes):
            notes["topics"][0]["working"].append({
                "type": "example", "title": "A loaded die", "steps": [{"why": "Weigh it.", "latex": "p_6 = 0.5"}],
                "key_result": False, "origin": "lecture", "claims": []})
            notes["topics"][0]["remarks"].append(
                {"type": "remark", "kind": "exam_hint", "text": "The lecturer says this is on the exam.", "origin": "lecture", "claims": []})

        doc, _ = self.validate(edit)
        self.assertEqual([w["what"] for w in doc["withheld"]], ["example", "remark"])
        self.assertNotIn("loaded die", json.dumps(doc["topics"]))
        self.assertNotIn("on the exam", json.dumps(doc["topics"]))


class StudyNoteRuleTests(ReplyCase):
    """Intent: the person's study-note rules, for the ones the app itself checks."""

    def test_an_idea_is_one_sentence_and_the_rest_opens_the_explanation(self):
        doc, _ = self.validate(lambda n: n["topics"][0]["idea"].update(text="Weights add to one. Each value counts by its weight."))
        self.assertEqual(doc["topics"][0]["idea"]["text"], ["Weights add to one."])
        self.assertEqual(doc["topics"][0]["meaning"][0]["text"], ["Each value counts by its weight."])

    def test_the_explanation_teaches_the_idea_and_keeps_its_origin(self):
        # The first pass describes the lecture ("the lecturer states"); the Explanation view must not repeat that.
        topics = sn.topic_reply(self.passages)
        topics["topics"][0]["summary"] = "The lecturer states the mean."
        _, map_data = self.validate(lambda n: n["topics"][0]["idea"].update(text="Weights add to one.", origin="standard"), topics=topics)
        self.assertEqual((map_data["nodes"][0]["summary"], map_data["nodes"][0]["origin"]), ("Weights add to one.", "standard"))

    def test_narration_missing_working_and_a_missing_principle_are_recorded(self):
        def edit(notes):
            notes["overview"] = "The lecturer says a distribution has a mean."
            notes["topics"][0]["working"] = []
            notes["topics"][0]["principle"] = None

        doc, _ = self.validate(edit)
        self.assertEqual(len(doc["shortfalls"]), 3)
        for part, message in zip(("neither a derivation", "principle", "describe the lecturer"), doc["shortfalls"], strict=True):
            self.assertIn(part, message)

    def test_a_result_that_closes_its_own_derivation_is_boxed_once(self):
        # Intent: "box only the key results".
        doc, _ = self.validate(lambda n: n["topics"][1]["working"][0]["steps"].append(
            {"why": "So the area is one.", "latex": sn.DENSITY, "spoken": sn.DENSITY_WORDS, "origin": "standard"}))
        topic = doc["topics"][1]
        self.assertEqual((topic["main_formula"]["key_result"], topic["working"][0]["key_result"]), (True, False))

    def test_map_rows_follow_dependencies_and_hold_the_central_formula(self):
        # Intent: "Build the concept map from dependencies between ideas, not lecture order. Include the central formula."
        def edit(notes):
            notes["map"]["links"].append({"from": "variance", "to": "weights", "why": "A circle."})
            notes["map"]["nodes"] = [n for n in notes["map"]["nodes"] if n["id"] != "density"]
            notes["central_formula"] = {"name": "Density condition", "latex": sn.DENSITY, "topic_id": "t2"}

        doc, _ = self.validate(edit)
        nodes = {n["id"]: n for n in doc["map"]["nodes"]}
        self.assertEqual({k: n["level"] for k, n in nodes.items()}, {"weights": 0, "mean": 1, "variance": 2, "central-formula": 0})
        self.assertEqual([n["id"] for n in doc["map"]["nodes"] if n["central"]], ["central-formula"])
        self.assertEqual(nodes["central-formula"]["latex"], sn.DENSITY)
        self.assertEqual([(link["from"], link["to"]) for link in doc["map"]["links"]], [("weights", "mean"), ("mean", "variance")])

    def test_a_central_formula_written_with_its_condition_is_not_added_to_the_map_twice(self):
        # Codex returned this for the bundled chapter: the map node carried no condition, the central formula did.
        doc, _ = self.validate(lambda n: n.update(central_formula={"name": "Mean", "latex": sn.MEAN + r"\qquad (n \ge 1)", "topic_id": "t1"}))
        self.assertEqual([(n["id"], n["central"]) for n in doc["map"]["nodes"] if n["title"] == "Mean"], [("mean", True)])


class OfflineReadingTests(CloudNotesCase):
    def test_saved_document_reopens_from_disk_without_any_provider(self):
        self.connect_claude()
        with StandIn(claude_reply=self.reply) as stand_in:
            saved = self.run_claude(stand_in)
        reopened = Library(self.library.directory)
        again = reopened.study_notes(self.lid)
        self.assertEqual(again["document"], saved["document"])
        self.assertEqual(again["document"]["topics"][0]["main_formula"]["latex"], r"\mu = \sum_{i=1}^{n} x_i p_i")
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

    def run_with_notes(self, notes):
        with StandIn(claude_reply=sn.two_requests(sn.topic_reply(self.passages), notes)) as stand_in:
            self.run_claude(stand_in)

    def test_a_reply_with_only_a_title_replaces_nothing(self):
        with self.assertRaisesRegex(ValueError, "missing a usable topics, overview, concept map"):
            self.run_with_notes({"title": "Partial"})
        self.assert_previous_records_untouched()

    def test_a_reply_whose_topics_have_no_content_replaces_nothing(self):
        hollow = sn.notes_reply()
        hollow["topics"] = [{"id": topic["id"]} for topic in hollow["topics"]]
        with self.assertRaisesRegex(ValueError, "missing a usable topics"):
            self.run_with_notes(hollow)
        self.assert_previous_records_untouched()

    def test_a_first_reply_without_topics_stops_before_the_second_request(self):
        with StandIn(claude_reply={"title": "Nothing", "topics": []}) as stand_in:
            with self.assertRaisesRegex(ValueError, "second request was not sent"):
                self.run_claude(stand_in)
            self.assertEqual(len(stand_in.sends()), 1)
        self.assert_previous_records_untouched()

    def test_cancelling_between_the_two_requests_sends_no_second(self):
        # Intent: "Cancel works between them."
        stop = threading.Event()

        def answer_then_cancel(body):
            stop.set()
            return self.reply(body)

        with StandIn(claude_reply=answer_then_cancel) as stand_in:
            with self.assertRaisesRegex(ValueError, "The second was not sent"):
                self.run_claude(stand_in, cancel_event=stop)
            self.assertEqual(len(stand_in.sends()), 1)
        self.assert_previous_records_untouched()

    def test_a_failed_second_request_leaves_saved_notes_and_map_unchanged(self):
        # Intent: "If the second pass fails, saved notes and map stay unchanged."
        def answer_first_only(body):
            reply = self.reply(body)
            return reply if "main_topic" in reply else {"unusable": True}

        with StandIn(claude_reply=answer_first_only) as stand_in:
            with self.assertRaisesRegex(ValueError, "Existing notes were kept"):
                self.run_claude(stand_in)
            self.assertEqual(len(stand_in.sends()), 2)
        self.assert_previous_records_untouched()

    def test_retrying_the_same_approval_after_a_failed_second_request_sends_only_that_request(self):
        # Intent: "When the second notes request fails, retrying with the identical approval sends only the second
        # request"; "the checked topic list is kept in memory until notes are saved."
        kept = {}
        with StandIn(claude_reply=sn.two_requests(sn.topic_reply(self.passages), {"title": "Partial"})) as stand_in:
            with self.assertRaisesRegex(ValueError, "Existing notes were kept"):
                self.run_claude(stand_in, kept=kept)
            failed = stand_in.sends()[1]["body"]["messages"][0]["content"]
        with StandIn(claude_reply=self.reply) as stand_in:
            saved = self.run_claude(stand_in, kept=kept)
            (retried,) = stand_in.sends()
            self.assertEqual(retried["body"]["messages"][0]["content"], failed)
            stand_in.requests.clear()
            self.run_claude(stand_in, kept=kept)
            self.assertEqual(len(stand_in.sends()), 2, "saved notes leave nothing held")
        # Each stand-in reply bills the same, so the retried notes count the first request like any two-request run.
        self.assertEqual(saved["document"]["usage"], self.first["document"]["usage"])

    def test_a_different_approval_sends_the_transcript_again(self):
        # Intent: the first reply is reused only for "the identical approval". A custom term the transcript lacks
        # leaves the outgoing text alone, but the held list was never checked against it.
        for change in ({"redaction_options": {"custom_terms": "Zebedee"}}, {"include_reconstruction": True}):
            with self.subTest(change=change):
                kept = {}
                with StandIn(claude_reply=sn.two_requests(sn.topic_reply(self.passages), {"title": "Partial"})) as stand_in:
                    with self.assertRaises(ValueError):
                        self.run_claude(stand_in, kept=kept)
                with StandIn(claude_reply=self.reply) as stand_in:
                    approved = self.approve(
                        "claude_api", "claude_api", CLAUDE_MODEL,
                        include_reconstruction=change.get("include_reconstruction", False),
                    )
                    self.run_claude(stand_in, kept=kept, approved_sha256=approved.sha256, **change)
                    self.assertEqual(len(stand_in.sends()), 2)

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
            self.assertEqual(len(stand_in.sends()), 2)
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


class EquationEvidenceTests(ReplyCase):
    """Intent: the check that "lecture" formulas were heard stays; it now marks them instead of dropping them."""

    def lecture_formula(self, latex, spoken, *, words=None, quote=None):
        """The checked form of one formula marked as the lecture's, resting on the passage about spread (claim c3)."""
        passages = [dict(p) for p in self.passages]
        if words:
            passages[3]["text"] = words
        topics = sn.topic_reply(passages)
        topics["topics"][0]["claims"][2]["sources"][0]["quote"] = quote or passages[3]["text"]
        formula = {"type": "formula", "name": "Check", "latex": latex, "spoken": spoken, "key_result": False,
                   "origin": "lecture", "claims": ["c3"]}
        doc, _ = self.validate(lambda n: n["topics"][0]["meaning"].append(formula), topics=topics, passages=passages)
        return doc["topics"][0]["meaning"][-1]

    def test_an_inline_equation_nobody_said_is_marked_in_lecture_text(self):
        def edit(notes):
            notes["topics"][0]["meaning"] += [
                {"type": "paragraph", "text": f"Energy: $E = mc^2$, unlike ${sn.MEAN}$.", "origin": origin, "claims": ["c3"]}
                for origin in ("lecture", "standard")
            ]

        doc, _ = self.validate(edit)
        said, added = ([r["math"].get("matched", True) for r in b["text"] if isinstance(r, dict)] for b in doc["topics"][0]["meaning"][-2:])
        self.assertEqual(said, [False, True])
        self.assertEqual(added, [True, True])

    def test_an_unheard_main_formula_stays_out_of_the_sheet_and_off_the_lectures_side_of_the_map(self):
        def edit(notes):
            notes["topics"][0]["main_formula"].update(latex="E = mc^2", spoken="e equals m c squared")
            notes["map"]["nodes"][2]["latex"] = "E = mc^2"

        doc, _ = self.validate(edit)
        self.assertNotIn("E = mc^2", json.dumps(doc["formula_sheet"]))
        self.assertEqual(next(n for n in doc["map"]["nodes"] if n["id"] == "mean")["origin"], "standard")

    def test_a_sentence_may_repeat_an_equation_a_later_topic_quotes(self):
        doc, _ = self.validate(lambda n: n["topics"][0]["meaning"].append(
            {"type": "paragraph", "text": f"Compare ${sn.DENSITY}$.", "origin": "lecture", "claims": ["c3"]}))
        self.assertNotIn("matched", doc["topics"][0]["meaning"][-1]["text"][1]["math"])

    def test_a_long_derivation_is_checked_against_every_quote_it_cites(self):
        # Intent: a lecture step whose words are in any quote its block cites is confirmed, and no other step is.
        # A recorded derivation cited 9 claims with 21 quotes; this one cites more claims than that, one quote each.
        topics = sn.topic_reply(self.passages)
        words = self.passages[7]["text"].split()
        fillers = [sn._claim("statement", f"Part {n}.", {**self.passages[7], "text": " ".join(words[:n])}) for n in range(1, 13)]
        topics["topics"][1]["claims"][2:2] = fillers
        cited = [f"c{n}" for n in range(7, 20)]

        # The bare variance would pass as a repeat of topic one's matched formula, so "+ 0" keeps it a formula of its own.
        def edit(notes):
            notes["topics"][1]["working"] = [{
                "type": "derivation", "title": "Normalising", "key_result": True, "origin": "lecture", "claims": cited,
                "steps": [
                    {"why": "Not said.", "latex": "c = 2a", "spoken": "c equals two a", "origin": None},
                    {"why": "Said, but not cited.", "latex": sn.VARIANCE + " + 0", "spoken": sn.VARIANCE_WORDS, "origin": None},
                    {"why": "Divide by $a$.", "latex": sn.CONSTANT, "spoken": sn.CONSTANT_WORDS, "origin": None},
                ]}]

        doc, _ = self.validate(edit, topics=topics)
        derivation = doc["topics"][1]["working"][0]
        self.assertEqual([s["matched"] for s in derivation["steps"]], [False, False, True])
        self.assertTrue(derivation["key_result"])
        self.assertIn(sn.CONSTANT, [f["latex"] for f in doc["formula_sheet"]])

    def test_a_repeat_must_match_the_supported_equation_exactly_including_case(self):
        self.assertTrue(self.lecture_formula(sn.MEAN, None)["matched"])
        self.assertFalse(self.lecture_formula(sn.MEAN.replace("p_i", "P_i"), None)["matched"])

    def test_a_spoken_minus_does_not_support_a_printed_plus(self):
        words = "Write x - y = z here."
        self.assertFalse(self.lecture_formula("x + y = z", "x + y = z", words=words, quote="x - y = z")["matched"])
        self.assertTrue(self.lecture_formula("x - y = z", "x - y = z", words=words, quote="x - y = z")["matched"])

    def test_a_spoken_one_is_not_found_inside_ten(self):
        self.assertFalse(self.lecture_formula("x = 1", "x equals 1", words="We found x equals 10 today.", quote="x equals 10")["matched"])

    def test_a_repeat_with_another_number_is_marked(self):
        self.assertFalse(self.lecture_formula(sn.DENSITY.replace("= 1", "= 2"), None)["matched"])

    def test_latex_a_model_forgot_to_escape_in_its_json_is_still_a_formula(self):
        # Intent: "State every key formula in full LaTeX." JSON reads an undoubled \f as a form feed and refuses an undoubled \p.
        reply = parse_model_json(
            r'{"type": "formula", "name": "Half", "latex": "\frac{1}{\pi} \theta", "origin": "standard", "claims": []}', "The reply", require_concepts=False)
        doc, _ = self.validate(lambda n: n["topics"][0].update(main_formula=reply))
        self.assertEqual(doc["topics"][0]["main_formula"]["latex"], r"\frac{1}{\pi} \theta")

    def test_a_formula_too_long_to_draw_is_listed_instead_of_silently_disappearing(self):
        doc, _ = self.validate(lambda n: n["topics"][0]["meaning"].append(
            {"type": "formula", "name": "Endless", "latex": "x + " * 600 + "x", "origin": "standard", "claims": []}))
        self.assertEqual([(w["what"], w["reason"]) for w in doc["withheld"]], [("formula", "too long to draw")])

    def test_an_added_paragraph_never_reaches_the_explanation_view(self):
        doc, map_data = self.validate(lambda n: n["topics"][1]["meaning"].insert(
            0, {"type": "paragraph", "text": "A claim nobody said.", "origin": "standard", "claims": []}))
        self.assertIn("A claim nobody said.", json.dumps(doc))
        self.assertNotIn("A claim nobody said.", json.dumps(map_data))
        self.assertEqual(map_data["nodes"][1]["summary"], "A density must enclose an area of one.")


class SampleTestTests(CloudNotesCase):
    def sample_reply(self):
        with _sample_library() as (library, lecture_id):
            passages = library.passages(lecture_id)
        first, last = passages[0], passages[-1]
        return sn.two_requests(
            {"title": "Sample chapter", "main_topic": "Freight.", "topics": [{
                "id": "a", "title": "Chapter", "start_passage_id": first["id"], "end_passage_id": last["id"],
                "summary": "It opens the chapter.", "claims": [sn._claim("statement", "It opens the chapter.", first)]}]},
            {"title": "Sample chapter", "overview": "A bundled chapter.", "map": {"nodes": [{"id": "n", "title": "Chapter"}]},
             "topics": [{"id": "t1", "idea": {"text": "It opens the chapter.", "origin": "lecture", "claims": ["c1"]}}]},
        )

    def test_sample_test_sends_only_the_bundled_chapter_and_saves_nothing(self):
        self.connect_claude()
        account = self.vault.get_account("claude_api")
        preview = prepare_sample_test(account)
        self.assertNotIn(self.passages[0]["text"], preview.outgoing_text)
        before = self.library.catalog()
        with StandIn(claude_reply=self.sample_reply()) as stand_in:
            result = run_sample_test(self.vault, "claude_api", approved_sha256=preview.sha256, claude_base_url=stand_in.base)
            first, second = (r["body"]["messages"][0]["content"] for r in stand_in.sends())
            self.assertEqual(first, preview.outgoing_text)
            self.assertTrue(second.startswith(preview.follow_up_instructions))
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
        self.desktop.first_replies = {}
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
            self.assertEqual(len(sample_claude.sends()), 2)

            self.connect_chatgpt()
            self.desktop.chatgpt_config = ChatGPTAuthConfig(api_base=sample_gpt.base)
            self.desktop._handle_select_account("chatgpt_plan")
            self.desktop._handle_preview_sample_test({"account_id": "chatgpt_plan"})
            self.assertEqual(self.last("sample_test_preview")["estimated_cost_short"], "no separate bill")
            self.desktop._handle_run_sample_test({"account_id": "chatgpt_plan", "approved_sha256": self.last("sample_test_preview")["sha256"], "max_cost_usd": ""})
            self.assertEqual(len(sample_gpt.sends()), 2)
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
            self.assertEqual(saved["notes"]["document"]["version"], 3)
            self.assertEqual(len(claude.sends()), 2)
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
