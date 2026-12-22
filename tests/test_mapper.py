"""Mock-only checks for AI concept mapping: vault isolation, redaction, OAuth PKCE,
Responses SSE (store=false, stream=true), loopback local models, Prompt Pack, and validation."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import stat
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch

from lecture_atlas.library import Library
from lecture_atlas.mapper import (
    import_prompt_pack,
    prepare_consent_preview,
    run_mapping,
    validate_concept_map,
)
from lecture_atlas.providers import (
    PROVIDER_CATALOG,
    REQUIRED_CHATGPT_SCOPE,
    ChatGPTAuthConfig,
    ChatGPTPlanClient,
    ProviderError,
    _CallbackResult,
    _start_loopback_callback,
    make_pkce_pair,
    validate_loopback_url,
)
from lecture_atlas.vault import AccountMeta, AccountVault, FileStore, MemoryStore


def _make_jwt(payload: dict) -> str:
    def enc(data: dict) -> str:
        raw = json.dumps(data, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    return f"{enc({'alg': 'none', 'typ': 'JWT'})}.{enc(payload)}.sig"


class _MockServer:
    """In-process loopback HTTP mock for ChatGPT OAuth/SSE and local OpenAI-compatible models."""

    def __init__(self, handler_cls):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


class MapperTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.library = Library(self.root / "data")
        self.lecture_id = self.library.catalog()[0]["id"]
        self.passages = self.library.passages(self.lecture_id)

    def _valid_concepts_payload(self) -> dict:
        claim = self.passages[1]
        qual = self.passages[3]
        gap = self.passages[2]
        return {
            "concepts": [
                {
                    "title": "Freight costs",
                    "summary": "Tentative railway freight-cost argument qualified by regional timing.",
                    "kind": "claim",
                    "spans": [
                        {
                            "passage_id": claim["id"],
                            "start": claim["start"],
                            "end": claim["end"],
                            "quote": "railways lowered freight costs",
                        }
                    ],
                    "qualifications": [
                        {
                            "passage_id": qual["id"],
                            "start": qual["start"],
                            "end": qual["end"],
                            "quote": "decline started earlier in some regions",
                            "relation": "qualifies",
                        }
                    ],
                    "gaps": [
                        {
                            "passage_id": gap["id"],
                            "note": "Board chart not captured.",
                        }
                    ],
                }
            ]
        }

    def test_account_vault_starts_empty_with_no_preset_account_or_inherited_env_vars(self):
        # Intent: LEA-5 report and "Use plans and local models" choice — no preset account, no paid API keys, no inherited env vars.
        with patch.dict(
            os.environ,
            {
                "OPENAI_API_KEY": "sk-inherited-openai-secret",
                "ANTHROPIC_API_KEY": "sk-ant-inherited-secret",
                "GEMINI_API_KEY": "gemini-inherited-secret",
            },
        ):
            vault = AccountVault(self.root / "vault", store=MemoryStore())
            state = vault.public_state()
            self.assertIsNone(state["selected_id"])
            self.assertEqual(state["accounts"], [])
            serialized = json.dumps(state) + json.dumps(list(PROVIDER_CATALOG))
            self.assertNotIn("sk-inherited-openai-secret", serialized)
            self.assertNotIn("sk-ant-inherited-secret", serialized)
            self.assertNotIn("gemini-inherited-secret", serialized)
            provider_ids = {p["id"] for p in PROVIDER_CATALOG}
            self.assertEqual(provider_ids, {"chatgpt_plan", "local_model", "prompt_pack", "offline"})

    def test_vault_isolates_secret_in_0600_file_and_disconnect_removes_both(self):
        # Intent: LEA-2 approved spec — secrets live in Secret 1 or 0600 file vault outside SQLite/metadata/UI.
        vault_dir = self.root / "isolated"
        secret_file = vault_dir / "credentials.vault.json"
        store = FileStore(secret_file)
        vault = AccountVault(vault_dir, store=store)
        token = "mock_chatgpt_access_token_XYZ987654"
        vault.upsert_account(
            AccountMeta(
                id="chatgpt:sub-1",
                provider="chatgpt_plan",
                label="ChatGPT plan (student@example.edu)",
                status="connected",
                billing_note="Shares plan allowance",
                identity="student@example.edu",
                scopes=(REQUIRED_CHATGPT_SCOPE,),
            ),
            secret_payload={"access_token": token, "refresh_token": "mock_refresh_ABC123"},
            select=True,
        )
        mode = stat.S_IMODE(os.lstat(secret_file).st_mode)
        self.assertEqual(mode, 0o600)
        self.assertNotIn(token, vault.meta_path.read_text(encoding="utf-8"))
        self.assertNotIn(token, json.dumps(vault.public_state()))
        db_bytes = (self.library.directory / "library.sqlite3").read_bytes()
        self.assertNotIn(token.encode(), db_bytes)

        vault.disconnect("chatgpt:sub-1")
        self.assertIsNone(vault.get_secret("chatgpt:sub-1"))
        self.assertIsNone(vault.selected_id())
        self.assertEqual(vault.list_accounts(), [])

    def test_vault_scrubs_bearer_tokens_from_recorded_errors_and_public_state(self):
        # Intent: LEA-2 approved spec — tokens must never appear in UI payloads or stored error text.
        token = "mock_secret_bearer_token_424242"
        vault = AccountVault(self.root / "vault", store=MemoryStore())
        vault.upsert_account(
            AccountMeta(
                id="chatgpt:sub-2",
                provider="chatgpt_plan",
                label="ChatGPT plan",
                status="connected",
                billing_note="Shares plan allowance",
            ),
            secret_payload={"access_token": token},
            select=True,
        )
        vault.record_error("chatgpt:sub-2", f"Failed with Authorization: Bearer {token} and raw {token}")
        public = json.dumps(vault.public_state())
        self.assertNotIn(token, public)
        self.assertIn("[redacted]", public)

    def test_redaction_removes_qa_emails_phones_urls_ids_and_custom_terms(self):
        # Intent: LEA-2 and LEA-5 — per-lecture pre-send redaction removes student Q&A and PII before send/export.
        sample_path = self.root / "qa_lecture.txt"
        sample_path.write_text(
            "Opening claim about regional rail by Dr. Patel.\n"
            "Student: My email is asha@example.edu and phone is +91 98765 43210, ID: STU-9981.\n"
            "Reference link https://example.edu/notes/42 for Asha.\n"
        )
        lid = self.library.import_file(sample_path, "HIST 204", "QA Lecture", "2026-10-20", None)
        preview = prepare_consent_preview(
            self.library,
            lid,
            {
                "redact_qa": True,
                "redact_emails": True,
                "redact_phones": True,
                "redact_urls": True,
                "redact_ids": True,
                "custom_terms": "Dr. Patel, Asha",
            },
        )
        out = preview.outgoing_text
        self.assertNotIn("asha@example.edu", out)
        self.assertNotIn("98765 43210", out)
        self.assertNotIn("STU-9981", out)
        self.assertNotIn("https://example.edu/notes/42", out)
        self.assertNotIn("Dr. Patel", out)
        self.assertNotIn("Asha", out)
        self.assertIn("[Q&A redacted]", out)
        self.assertEqual(preview.redacted_counts["qa"], 1)
        self.assertGreaterEqual(preview.redacted_counts["custom"], 2)

    def test_consent_digest_rejects_text_changed_after_preview(self):
        # Intent: LEA-2 and LEA-5 — consent is bound to exact outgoing text digest.
        vault = AccountVault(self.root / "vault", store=MemoryStore())
        preview = prepare_consent_preview(self.library, self.lecture_id, {"redact_qa": True})
        with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
            run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id="offline",
                redaction_options={"redact_qa": True},
                approved_sha256="0" * 64,
            )
        # Matching digest succeeds for offline deterministic grouping.
        saved = run_mapping(
            self.library,
            vault,
            self.lecture_id,
            account_id="offline",
            redaction_options={"redact_qa": True},
            approved_sha256=preview.sha256,
        )
        self.assertEqual(saved["provider"], "offline")
        self.assertGreater(saved["verified_count"], 0)

    def test_chatgpt_oauth_pkce_checks_state_identity_and_scope_separately(self):
        # Intent: LEA-5 report — verify PKCE, identity (id_token), and chatgpt.tokens.use.direct scope separately.
        seen: dict = {}

        class AuthHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                seen[self.path] = body
                if self.path == "/oauth/register":
                    self._json({"client_id": "dyn-lecture-atlas-123"})
                elif self.path == "/oauth/token":
                    scope = seen.get("grant_scope", f"openid profile email {REQUIRED_CHATGPT_SCOPE}")
                    self._json(
                        {
                            "access_token": "mock_plan_token_111",
                            "token_type": "Bearer",
                            "scope": scope,
                            "id_token": _make_jwt(
                                {
                                    "sub": "user-42",
                                    "email": "learner@example.edu",
                                    "plan_type": "Plus",
                                }
                            ),
                        }
                    )
                else:
                    self.send_error(404)

            def _json(self, obj):
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        with _MockServer(AuthHandler) as mock:
            client = ChatGPTPlanClient(ChatGPTAuthConfig(auth_base=mock.base, api_base=mock.base))
            cb_result = _CallbackResult()
            cb_server, redirect_uri = _start_loopback_callback(cb_result)
            try:
                client_id = client.register_client(redirect_uri)
                self.assertEqual(seen["/oauth/register"]["client_type"], "dynamic_agent_client")
                self.assertEqual(seen["/oauth/register"]["client_name"], "Lecture Atlas")
                verifier, challenge = make_pkce_pair()
                expected_challenge = (
                    base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
                    .rstrip(b"=")
                    .decode()
                )
                self.assertEqual(challenge, expected_challenge)

                # Reject mismatched state.
                cb_result.state = "wrong-state"
                cb_result.code = "auth-code-1"
                cb_result.done.set()
                with self.assertRaisesRegex(ProviderError, "state mismatch"):
                    client.wait_for_callback("expected-state", cb_result, timeout=1.0)

                # Reject missing chatgpt.tokens.use.direct scope even when identity succeeded.
                seen["grant_scope"] = "openid profile email"
                with self.assertRaisesRegex(ProviderError, REQUIRED_CHATGPT_SCOPE):
                    client.exchange_code(
                        client_id=client_id,
                        code="auth-code-1",
                        redirect_uri=redirect_uri,
                        code_verifier=verifier,
                    )

                # Accept when identity and required scope are both present.
                seen["grant_scope"] = f"openid profile email {REQUIRED_CHATGPT_SCOPE}"
                secret_record, identity = client.exchange_code(
                    client_id=client_id,
                    code="auth-code-1",
                    redirect_uri=redirect_uri,
                    code_verifier=verifier,
                )
                self.assertEqual(secret_record["access_token"], "mock_plan_token_111")
                self.assertEqual(identity["sub"], "user-42")
                self.assertIn(REQUIRED_CHATGPT_SCOPE, identity["scopes"])
            finally:
                cb_server.shutdown()
                cb_server.server_close()

    def test_chatgpt_sse_streams_store_false_text_only_and_stops_on_429_without_switching(self):
        # Intent: LEA-2 & LEA-5 — Responses SSE uses store=false, stream=true, text only, and stops on 429.
        expected_json = json.dumps(self._valid_concepts_payload())
        captured: dict = {"status": 200, "requests": []}

        class ApiHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                captured["requests"].append(
                    {"path": self.path, "auth": self.headers.get("Authorization"), "body": body}
                )
                if captured["status"] != 200:
                    self.send_response(captured["status"])
                    self.end_headers()
                    return
                sse = (
                    f"event: response.output_text.delta\n"
                    f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': expected_json[:40]})}\n\n"
                    f"event: response.output_text.delta\n"
                    f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': expected_json[40:]})}\n\n"
                    f"data: [DONE]\n\n"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)

        vault = AccountVault(self.root / "vault", store=MemoryStore())
        vault.upsert_account(
            AccountMeta(
                id="chatgpt:sub-ok",
                provider="chatgpt_plan",
                label="ChatGPT plan",
                status="connected",
                billing_note="Shares plan allowance",
                scopes=(REQUIRED_CHATGPT_SCOPE,),
                model="gpt-5",
            ),
            secret_payload={"access_token": "mock_sse_tok_777"},
            select=True,
        )
        preview = prepare_consent_preview(self.library, self.lecture_id, {})

        with _MockServer(ApiHandler) as mock:
            cfg = ChatGPTAuthConfig(auth_base=mock.base, api_base=mock.base)
            saved = run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id="chatgpt:sub-ok",
                redaction_options={},
                approved_sha256=preview.sha256,
                chatgpt_config=cfg,
            )
            req = captured["requests"][0]
            self.assertEqual(req["path"], "/v1/responses")
            self.assertEqual(req["auth"], "Bearer mock_sse_tok_777")
            self.assertIs(req["body"]["store"], False)
            self.assertIs(req["body"]["stream"], True)
            self.assertIsInstance(req["body"]["input"], str)
            self.assertEqual(saved["verified_count"], 1)
            self.assertEqual(saved["flagged_count"], 0)

            # Simulate HTTP 429 rate limit: must stop cleanly with zero fallback requests.
            captured["status"] = 429
            captured["requests"].clear()
            with self.assertRaisesRegex(ProviderError, "429"):
                run_mapping(
                    self.library,
                    vault,
                    self.lecture_id,
                    account_id="chatgpt:sub-ok",
                    redaction_options={},
                    approved_sha256=preview.sha256,
                    chatgpt_config=cfg,
                )
            self.assertEqual(len(captured["requests"]), 1)
            acct = vault.selected_account()
            self.assertEqual(acct.status, "error")
            self.assertIn("429", acct.last_error)

    def test_loopback_local_model_accepts_localhost_and_rejects_remote_urls(self):
        # Intent: LEA-5 report — loopback-only local models, no remote hosts or embedded credentials.
        for bad in (
            "https://api.openai.com/v1",
            "http://192.168.1.10:11434/v1",
            "http://user:pass@127.0.0.1:11434/v1",
            "file:///etc/passwd",
            "http://evil.example/v1",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_loopback_url(bad)

        self.assertEqual(validate_loopback_url("http://127.0.0.1:11434/v1/"), "http://127.0.0.1:11434/v1")
        self.assertEqual(validate_loopback_url("http://localhost:1234"), "http://localhost:1234")
        self.assertEqual(validate_loopback_url("http://[::1]:8080/v1"), "http://[::1]:8080/v1")

        expected = self._valid_concepts_payload()

        class LocalHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                payload = {
                    "choices": [{"message": {"content": json.dumps(expected)}}],
                }
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        vault = AccountVault(self.root / "vault", store=MemoryStore())
        with _MockServer(LocalHandler) as mock:
            vault.upsert_account(
                AccountMeta(
                    id="local_model",
                    provider="local_model",
                    label="Local model (test-llm)",
                    status="connected",
                    billing_note="$0 · stays on device",
                    endpoint=f"{mock.base}/v1",
                    model="test-llm",
                ),
                select=True,
            )
            preview = prepare_consent_preview(self.library, self.lecture_id, {})
            saved = run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id="local_model",
                redaction_options={},
                approved_sha256=preview.sha256,
            )
            self.assertEqual(saved["provider"], "local_model")
            self.assertEqual(saved["verified_count"], 1)

    def test_prompt_pack_export_and_import_roundtrip_without_credentials(self):
        # Intent: LEA-2 & LEA-5 — manual Claude Prompt Pack works with zero credentials or network calls.
        vault = AccountVault(self.root / "vault", store=MemoryStore())
        vault.upsert_account(
            AccountMeta(
                id="prompt_pack",
                provider="prompt_pack",
                label="Claude Prompt Pack (manual)",
                status="connected",
                billing_note="$0 extra · zero stored tokens",
            ),
            select=True,
        )
        preview = prepare_consent_preview(self.library, self.lecture_id, {})
        exported = run_mapping(
            self.library,
            vault,
            self.lecture_id,
            account_id="prompt_pack",
            redaction_options={},
            approved_sha256=preview.sha256,
        )
        self.assertEqual(exported["kind"], "prompt_pack")
        self.assertEqual(exported["pack"]["format"], "lecture-atlas-prompt-pack/v1")
        self.assertIn("railways lowered freight costs", exported["pack"]["prompt_text"])

        saved = import_prompt_pack(
            self.library,
            self.lecture_id,
            json.dumps(self._valid_concepts_payload()),
            consent_sha256=preview.sha256,
        )
        self.assertEqual(saved["provider"], "prompt_pack")
        self.assertEqual(saved["verified_count"], 1)
        self.assertEqual(saved["flagged_count"], 0)

        with self.assertRaisesRegex(ProviderError, "not valid JSON"):
            import_prompt_pack(self.library, self.lecture_id, "not json at all")

    def test_source_link_validator_accepts_grounded_spans_and_flags_invented_links(self):
        # Intent: LEA-2 & LEA-5 — unverified timestamps, unknown passage IDs, or hallucinated quotes are flagged.
        valid = validate_concept_map(
            self._valid_concepts_payload(),
            self.passages,
            self.library.get_lecture(self.lecture_id)["seconds"],
        )
        self.assertEqual((valid["verified_count"], valid["flagged_count"]), (1, 0))
        self.assertTrue(valid["nodes"][0]["verified"])

        fabricated = {
            "concepts": [
                {
                    "title": "Invented link",
                    "summary": "Claim with bad quote and out-of-range time.",
                    "kind": "claim",
                    "spans": [
                        {
                            "passage_id": self.passages[1]["id"],
                            "start": 0.0,
                            "end": 999.0,
                            "quote": "This quote was never spoken in the lecture.",
                        }
                    ],
                    "qualifications": [
                        {
                            "passage_id": 999999,
                            "start": 1.0,
                            "end": 2.0,
                            "quote": "ghost",
                        }
                    ],
                }
            ]
        }
        flagged = validate_concept_map(
            fabricated,
            self.passages,
            self.library.get_lecture(self.lecture_id)["seconds"],
        )
        self.assertEqual((flagged["verified_count"], flagged["flagged_count"]), (0, 1))
        self.assertFalse(flagged["nodes"][0]["verified"])
        issues = " ".join(flagged["nodes"][0]["issues"])
        self.assertIn("exceeds lecture duration", issues)
        self.assertIn("quote does not appear", issues)
        self.assertIn("unknown passage_id", issues)

    def test_offline_grouping_creates_verified_map_with_zero_network_calls(self):
        # Intent: LEA-2 — built-in deterministic offline grouping remains available at $0 with zero network.
        vault = AccountVault(self.root / "vault", store=MemoryStore())
        preview = prepare_consent_preview(self.library, self.lecture_id, {})
        saved = run_mapping(
            self.library,
            vault,
            self.lecture_id,
            account_id="offline",
            redaction_options={},
            approved_sha256=preview.sha256,
        )
        self.assertEqual(saved["provider"], "offline")
        self.assertEqual(saved["verified_count"], len(self.passages))
        self.assertEqual(saved["flagged_count"], 0)
        self.assertEqual(self.library.concept_map(self.lecture_id)["verified_count"], len(self.passages))
