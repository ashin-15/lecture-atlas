"""LEA-53: one selected cloud provider writes the whole study document from approved transcript text.

Intent source: the captain's brief ("whatever AI provider is selected should do the task of the application",
transcript only, Claude and ChatGPT plan, no local generation, Gemma files removed only on click) and the nine
reference screenshots, recorded as sections R1-R14. Every lecture, quote and reply below is synthetic, and every
provider is a disposable loopback stand-in: no real send, credential or charge.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

sys.path.insert(0, str(Path(__file__).parent))

import synthetic_notes as sn

from lecture_atlas.cloud_notes import (
    DEFAULT_CAP_USD,
    MAX_OUTGOING_CHARS,
    estimate_cost,
    prepare_cloud_notes_preview,
    run_cloud_notes,
    validate_cloud_notes,
)
from lecture_atlas.gemma_cleanup import delete_gemma_files, gemma_files_status
from lecture_atlas.library import Library
from lecture_atlas.providers import (
    REQUIRED_CHATGPT_SCOPE,
    ChatGPTAuthConfig,
    ClaudeAPIClient,
    ProviderError,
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
                    events = claude_events if claude_events is not None else outer.claude_stream(claude_reply)
                else:
                    text = json.dumps(chatgpt_reply)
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
            {"type": "message_delta", "delta": {"stop_reason": stop_reason}, "usage": {"output_tokens": 4000}},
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
                        model="synthetic-gpt", expires_at=time.time() + 3600, client_id="synthetic-client"),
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
        # Intent: Claude is a standalone transcript writer through an API key; connecting sends no lecture text.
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
        # Intent: a refused credential stops with a plain message and never prints the key.
        with StandIn(status=401) as stand_in:
            with self.assertRaises(ProviderError) as ctx:
                ClaudeAPIClient(stand_in.base).list_models(CLAUDE_KEY)
        self.assertNotIn(CLAUDE_KEY, str(ctx.exception))
        self.assertIn("401", str(ctx.exception))

    def test_cut_off_or_unfinished_reply_never_replaces_notes(self):
        # Intent: truncated model output (output limit, or a stream with no message_stop) keeps existing notes.
        self.connect_claude()
        for label, events in (
            ("limit", StandIn.claude_stream(self.reply, stop_reason="max_tokens")),
            ("unfinished", StandIn.claude_stream(self.reply).replace('event: message_stop\ndata: {"type": "message_stop"}\n\n', "")),
        ):
            with self.subTest(label), StandIn(claude_events=events) as stand_in:
                with self.assertRaises(ProviderError):
                    self.run_claude(stand_in)
                self.assertIsNone(self.library.study_notes(self.lid))

    def test_claude_client_refuses_a_non_loopback_stand_in_address(self):
        # Intent: a key is only ever sent to Anthropic or to a loopback stand-in.
        with self.assertRaises(ValueError):
            ClaudeAPIClient("http://203.0.113.9:8080")


class SameDocumentTests(CloudNotesCase):
    def test_chatgpt_plan_and_claude_write_the_same_document_from_the_same_text(self):
        # Intent: whichever provider is selected does the whole task; the document pipeline is identical.
        self.connect_chatgpt()
        self.connect_claude()
        with StandIn(chatgpt_reply=self.reply) as gpt, StandIn(claude_reply=self.reply) as claude:
            preview_gpt = self.approve("chatgpt_plan", "chatgpt_plan", "synthetic-gpt")
            via_gpt = run_cloud_notes(
                self.library, self.vault, self.lid, account_id="chatgpt_plan", redaction_options=None,
                approved_sha256=preview_gpt.sha256, expected_provider="chatgpt_plan", expected_model="synthetic-gpt",
                sharing_confirmed=True, chatgpt_config=ChatGPTAuthConfig(api_base=gpt.base),
            )
            via_claude = self.run_claude(claude)
        self.assertEqual(len(gpt.sends()), 1)
        self.assertEqual(gpt.sends()[0]["path"], "/v1/responses")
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
        # Intent: exact text preview, redaction and consent digest bind each send; a stale approval sends nothing.
        self.connect_claude()
        with self.library.connect() as db:
            db.execute("UPDATE passages SET text=? WHERE id=?", (self.passages[0]["text"] + " Write to prof.example@example.test.", self.passages[0]["id"]))
        with StandIn(claude_reply=self.reply) as stand_in:
            preview = self.approve("claude_api", "claude_api", CLAUDE_MODEL)
            self.assertNotIn("prof.example@example.test", preview.outgoing_text)
            self.assertIn("[email redacted]", preview.outgoing_text)
            self.assertNotIn("audio", preview.to_dict()["outgoing_text"].lower().replace("audio-visual", ""), "no audio is part of the request")

            with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
                self.run_claude(stand_in, redaction_options={"custom_terms": "weighted"})
            with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
                self.run_claude(stand_in, include_reconstruction=True)
            with self.assertRaisesRegex(ValueError, "permission to share"):
                self.run_claude(stand_in, sharing_confirmed=False)
            with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
                self.run_claude(stand_in, expected_model="claude-sonnet-5-6")
            self.assertEqual(stand_in.requests, [])

    def test_retired_account_types_cannot_write_notes(self):
        # Intent: no local generation or offline notes; retired records stay listed but unusable.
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
        # Intent: no paid listener or surprise bill; the cap is checked before anything leaves.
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

    def test_estimate_has_no_bill_for_chatgpt_plan_and_known_rates_for_claude(self):
        # Intent: ChatGPT plan has no separate bill; Claude cost comes from published per-million rates.
        self.assertFalse(estimate_cost("chatgpt_plan", "x", "a" * 3000)["billable"])
        est = estimate_cost("claude_api", CLAUDE_MODEL, "a" * 3_000_000)
        # 1,000,000 input tokens at $4 plus 32,000 output tokens at $20.
        self.assertAlmostEqual(est["worst_case_usd"], 4.64, places=2)

    def test_provider_failure_and_overlong_lecture_keep_previous_notes(self):
        # Intent: a failed or refused run never alters saved notes and never switches provider.
        self.connect_claude()
        with StandIn(claude_reply=self.reply) as ok:
            first = self.run_claude(ok)
        with StandIn(status=529) as down:
            with self.assertRaisesRegex(ProviderError, "overloaded"):
                self.run_claude(down)
            self.assertEqual(len(down.sends()), 1)
        self.assertEqual(self.library.study_notes(self.lid)["created_at"], first["created_at"])
        self.assertIn("overloaded", self.vault.get_account("claude_api").last_error)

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
        # Intent: screenshots R1-R12 - title, chips data, honest note, timeline, map, topics, math, tables, highlights.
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
        # Intent: no board-only equations, no model-written clock times, every quote verbatim (LEA-51 checks).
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
        # Intent: structure follows each lecture dynamically; nothing is hard-coded.
        reply = {
            "title": "A talk with no equations",
            "timeline": [{"title": "Everything", "start_passage_id": self.passages[0]["id"], "end_passage_id": self.passages[-1]["id"], "points": []}],
            "topics": [{"id": "only", "title": "One idea", "start_passage_id": self.passages[0]["id"], "end_passage_id": self.passages[0]["id"],
                        "blocks": [{"type": "paragraph", "text": "A plan.", "sources": [{"passage_id": self.passages[0]["id"], "quote": self.passages[0]["text"]}]}]}],
        }
        doc, _ = self.validate(reply)
        self.assertEqual(doc["map"]["levels"], [])
        self.assertEqual(doc["highlights"], [])
        self.assertEqual(doc["formula_sheet"], [])
        self.assertEqual(doc["progression"], [])


class OfflineReadingTests(CloudNotesCase):
    def test_saved_document_reopens_from_disk_without_any_provider(self):
        # Intent: offline reading - saved notes need no network, key or provider once written.
        self.connect_claude()
        with StandIn(claude_reply=self.reply) as stand_in:
            saved = self.run_claude(stand_in)
        reopened = Library(self.library.directory)
        again = reopened.study_notes(self.lid)
        self.assertEqual(again["document"], saved["document"])
        self.assertEqual(again["document"]["topics"][0]["blocks"][2]["lines"][0]["text"], "μ = Σ_{i=1}^{n} x_i p_i")
        self.assertIsNotNone(reopened.concept_map(self.lid))


class GemmaCleanupTests(unittest.TestCase):
    def test_gemma_files_are_removed_only_when_asked_and_links_are_not_followed(self):
        # Intent: approved retirement - no automatic removal; the delete button removes the model and pair settings only.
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
        self.assertEqual(status["bytes"], 1002)
        self.assertTrue((model_dir / "model.gguf").exists(), "status check never deletes")

        self.assertEqual(delete_gemma_files(library_dir), 1002)
        self.assertFalse((library_dir / "models").exists())
        self.assertFalse((library_dir / "gemma_config.json").exists())
        self.assertEqual((outside / "keep.txt").read_text(), "keep")
        self.assertEqual((library_dir / "library.sqlite").read_text(), "lecture data")
        self.assertEqual(gemma_files_status(library_dir), {"present": False, "bytes": 0})
        self.assertEqual(delete_gemma_files(library_dir), 0)


if __name__ == "__main__":
    unittest.main()
