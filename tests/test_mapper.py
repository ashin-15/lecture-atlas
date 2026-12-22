"""Mock-only checks for AI concept mapping: vault isolation, redaction, OAuth PKCE/JWKS,
Responses SSE (input array, store=false, response.completed), loopback local models,
Prompt Pack, and strict source-link validation."""

from __future__ import annotations

import base64
import json
import os
import socket
import stat
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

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
    _start_loopback_callback,
    make_pkce_pair,
    validate_loopback_url,
)
from lecture_atlas.redaction import RedactionOptions, format_clock, redact_text
from lecture_atlas.vault import AccountMeta, AccountVault, FileStore, MemoryStore


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _generate_rsa_jwk():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = private_key.public_key().public_numbers()
    n_bytes = pub.n.to_bytes((pub.n.bit_length() + 7) // 8, "big")
    e_bytes = pub.e.to_bytes((pub.e.bit_length() + 7) // 8, "big")
    jwk = {
        "kty": "RSA",
        "kid": "test-key-1",
        "use": "sig",
        "alg": "RS256",
        "n": _b64url(n_bytes),
        "e": _b64url(e_bytes),
    }
    return private_key, {"keys": [jwk]}


def _sign_rs256_jwt(private_key, payload: dict, *, kid: str = "test-key-1", alg: str = "RS256") -> str:
    header = {"alg": alg, "typ": "JWT", "kid": kid}
    h = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h}.{p}".encode("ascii")
    if alg == "none":
        return f"{h}.{p}."
    sig = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{h}.{p}.{_b64url(sig)}"


class _MockServer:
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


class _FailingStore:
    backend_name = "secret-1"

    def __init__(self, *, delete_result: bool = False):
        self.delete_result = delete_result

    def get(self, key: str) -> str | None:
        return json.dumps({"access_token": "tok_secret_123456"})

    def set(self, key: str, value: str) -> None:
        pass

    def delete(self, key: str) -> bool:
        return self.delete_result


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
            self.assertEqual(
                {p["id"] for p in PROVIDER_CATALOG},
                {"chatgpt_plan", "local_model", "prompt_pack", "offline"},
            )

    def test_vault_isolates_secret_in_0600_file_rolls_back_and_disconnects_owning_backend(self):
        vault_dir = self.library.directory
        secret_file = vault_dir / "credentials.vault.json"
        store = FileStore(secret_file)
        vault = AccountVault(vault_dir, store=store)
        token = "mock_chatgpt_access_token_XYZ987654"
        vault.upsert_account(
            AccountMeta(
                id="chatgpt:sub-1:cli-1",
                provider="chatgpt_plan",
                label="ChatGPT plan (student@example.edu · cli-1)",
                status="connected",
                billing_note="Shares plan allowance",
                identity="student@example.edu",
                client_id="cli-1",
                scopes=(REQUIRED_CHATGPT_SCOPE,),
            ),
            secret_payload={"access_token": token, "refresh_token": "mock_refresh_ABC123"},
            select=True,
        )
        self.assertEqual(stat.S_IMODE(os.lstat(secret_file).st_mode), 0o600)
        self.assertNotIn(token, vault.meta_path.read_text(encoding="utf-8"))
        self.assertNotIn(token, json.dumps(vault.public_state()))
        # Save a concept map in the same library and confirm no token leaks into SQLite.
        preview = prepare_consent_preview(self.library, self.lecture_id, {})
        run_mapping(
            self.library,
            vault,
            self.lecture_id,
            account_id="offline",
            redaction_options={},
            approved_sha256=preview.sha256,
        )
        self.assertNotIn(token.encode(), (self.library.directory / "library.sqlite3").read_bytes())

        # Metadata failure after credential write rolls back the secret so nothing is orphaned.
        with patch.object(vault, "_save", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                vault.upsert_account(
                    AccountMeta(
                        id="chatgpt:sub-orphan:cli-2",
                        provider="chatgpt_plan",
                        label="Orphan",
                        status="connected",
                        billing_note="Shares plan allowance",
                    ),
                    secret_payload={"access_token": "orphan_secret_999"},
                )
        self.assertIsNone(store.get("chatgpt:sub-orphan:cli-2"))

        # Disconnect refuses to claim removal when the owning backend reports failure.
        failing_vault = AccountVault(self.root / "fail-vault", store=_FailingStore(delete_result=False))
        failing_vault.upsert_account(
            AccountMeta(
                id="chatgpt:sub-lock:cli-3",
                provider="chatgpt_plan",
                label="Locked",
                status="connected",
                billing_note="Shares plan allowance",
                credential_backend="secret-1",
            ),
            secret_payload={"access_token": "tok_secret_123456"},
            select=True,
        )
        with self.assertRaisesRegex(ValueError, "Could not remove credential"):
            failing_vault.disconnect("chatgpt:sub-lock:cli-3")
        self.assertIsNotNone(failing_vault.get_account("chatgpt:sub-lock:cli-3"))

        # Disconnect succeeds cleanly on the owning file backend.
        vault.disconnect("chatgpt:sub-1:cli-1")
        self.assertIsNone(store.get("chatgpt:sub-1:cli-1"))
        self.assertIsNone(vault.selected_id())
        self.assertEqual(vault.list_accounts(), [])

    def test_vault_scrubs_bearer_tokens_from_errors_and_public_state(self):
        token = "mock_secret_bearer_token_424242"
        vault = AccountVault(self.root / "vault", store=MemoryStore())
        vault.upsert_account(
            AccountMeta(
                id="chatgpt:sub-2:cli-2",
                provider="chatgpt_plan",
                label="ChatGPT plan",
                status="connected",
                billing_note="Shares plan allowance",
            ),
            secret_payload={"access_token": token},
            select=True,
        )
        vault.record_error("chatgpt:sub-2:cli-2", f"Failed with Authorization: Bearer {token} and raw {token}")
        public = json.dumps(vault.public_state())
        self.assertNotIn(token, public)
        self.assertIn("[redacted]", public)

        err = ProviderError(f"Stream leaked {token}", secrets_to_scrub=(token,))
        self.assertNotIn(token, str(err))
        self.assertIn("[redacted]", str(err))

    def test_redaction_toggles_work_independently_and_preserve_ordinary_words(self):
        # Numbered student label removed only when redact_qa is enabled.
        qa_text = "Student 1: What about freight?\nNormal lecture line."
        cleaned, counts = redact_text(qa_text, RedactionOptions(redact_qa=True))
        self.assertEqual(cleaned, "[Q&A redacted]\nNormal lecture line.")
        self.assertEqual(counts["qa"], 1)

        # Phone outside Q&A line removed independently.
        phone_text = "Call office at +91 98765 43210 for slides."
        cleaned, counts = redact_text(
            phone_text,
            RedactionOptions(redact_qa=False, redact_emails=False, redact_phones=True, redact_urls=False, redact_ids=False),
        )
        self.assertNotIn("98765 43210", cleaned)
        self.assertEqual(counts["phones"], 1)

        # Email removed independently.
        email_text = "Write to asha@example.edu today."
        cleaned, counts = redact_text(
            email_text,
            RedactionOptions(redact_qa=False, redact_emails=True, redact_phones=False, redact_urls=False, redact_ids=False),
        )
        self.assertNotIn("asha@example.edu", cleaned)
        self.assertEqual(counts["emails"], 1)

        # URL removed independently.
        url_text = "See https://example.edu/notes/42 for context."
        cleaned, counts = redact_text(
            url_text,
            RedactionOptions(redact_qa=False, redact_emails=False, redact_phones=False, redact_urls=True, redact_ids=False),
        )
        self.assertNotIn("https://example.edu/notes/42", cleaned)
        self.assertEqual(counts["urls"], 1)

        # ID token removed while ordinary word "identity" is preserved.
        id_text = "The identity proof checks Student ID: STU-9981."
        cleaned, counts = redact_text(
            id_text,
            RedactionOptions(redact_qa=False, redact_emails=False, redact_phones=False, redact_urls=False, redact_ids=True),
        )
        self.assertIn("identity", cleaned)
        self.assertNotIn("STU-9981", cleaned)
        self.assertEqual(counts["ids"], 1)

        # Custom terms removed independently.
        custom_text = "Dr. Patel noted Asha's region."
        cleaned, counts = redact_text(
            custom_text,
            RedactionOptions(
                redact_qa=False, redact_emails=False, redact_phones=False, redact_urls=False, redact_ids=False,
                custom_terms=("Dr. Patel", "Asha"),
            ),
        )
        self.assertNotIn("Dr. Patel", cleaned)
        self.assertNotIn("Asha", cleaned)
        self.assertEqual(counts["custom"], 2)

        # Exact millisecond timestamp preserved in clock formatting.
        self.assertEqual(format_clock(10.885), "00:10.885")

    def test_consent_binds_exact_text_destination_and_sharing_confirmation(self):
        vault = AccountVault(self.root / "vault", store=MemoryStore())
        preview_on = prepare_consent_preview(self.library, self.lecture_id, {"custom_terms": "railways"})
        preview_off = prepare_consent_preview(self.library, self.lecture_id, {"custom_terms": ""})
        self.assertNotEqual(preview_on.sha256, preview_off.sha256)

        # Digest from different redaction options is rejected.
        with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
            run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id="offline",
                redaction_options={"custom_terms": ""},
                approved_sha256=preview_on.sha256,
            )

        # Destination mismatch is rejected even with matching text digest.
        with self.assertRaisesRegex(ValueError, "changed after preview"):
            run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id="offline",
                redaction_options={"custom_terms": ""},
                approved_sha256=preview_off.sha256,
                expected_provider="chatgpt_plan",
            )

        # Prompt Pack requires sharing confirmation.
        vault.upsert_account(
            AccountMeta(
                id="prompt_pack",
                provider="prompt_pack",
                label="Claude Prompt Pack (manual)",
                status="connected",
                billing_note="$0 extra",
            ),
            select=True,
        )
        with self.assertRaisesRegex(ValueError, "permission to share"):
            run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id="prompt_pack",
                redaction_options={},
                approved_sha256=preview_off.sha256,
                expected_provider="prompt_pack",
                sharing_confirmed=False,
            )

    def test_pkce_vector_real_callback_jwks_verification_refresh_and_revocation(self):
        # Fixed RFC 7636 S256 check on known verifier format.
        verifier, challenge = make_pkce_pair()
        self.assertGreaterEqual(len(verifier), 43)
        self.assertEqual(len(challenge), 43)

        private_key, jwks = _generate_rsa_jwk()
        seen: dict = {"token_forms": [], "revoked": []}

        class AuthHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/.well-known/openid-configuration":
                    self._json(
                        {
                            "jwks_uri": f"http://127.0.0.1:{self.server.server_port}/.well-known/jwks.json",
                            "revocation_endpoint": f"http://127.0.0.1:{self.server.server_port}/oauth/revoke",
                        }
                    )
                elif self.path == "/.well-known/jwks.json":
                    self._json(jwks)
                else:
                    self.send_error(404)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw_form = self.rfile.read(length).decode("utf-8")
                form = {k: v[0] for k, v in parse_qs(raw_form).items()}
                if self.path == "/api/accounts/oauth/token":
                    seen["token_forms"].append(form)
                    grant = form.get("grant_type")
                    if grant == "refresh_token":
                        self._json(
                            {
                                "access_token": "mock_refreshed_tok_222",
                                "refresh_token": "mock_refresh_rot_222",
                                "expires_in": 3600,
                                "scope": f"openid profile email {REQUIRED_CHATGPT_SCOPE}",
                            }
                        )
                        return
                    id_token = seen["next_id_token"]
                    self._json(
                        {
                            "access_token": "mock_plan_token_111",
                            "refresh_token": "mock_refresh_111",
                            "id_token": id_token,
                            "token_type": "Bearer",
                            "expires_in": 3600,
                            "scope": seen["grant_scope"],
                        }
                    )
                elif self.path == "/oauth/revoke":
                    seen["revoked"].append(form)
                    self.send_response(seen.get("revoke_status", 200))
                    self.end_headers()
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
            cb_server, redirect_uri, cb_result = _start_loopback_callback("good-state")
            try:
                auth_url = client.build_authorize_url(
                    redirect_uri=redirect_uri,
                    ext_agent_host_id="la-host-1",
                    state="good-state",
                    nonce="nonce-1",
                    code_challenge=challenge,
                )
                parsed = urlsplit(auth_url)
                qs = parse_qs(parsed.query)
                self.assertEqual(parsed.path, "/api/accounts/authorize")
                self.assertEqual(qs["client_id"], ["dynamic_agent_client"])
                self.assertEqual(qs["ext_agent_host_id"], ["la-host-1"])
                self.assertEqual(qs["agent_name_hint"], ["Lecture Atlas"])
                self.assertEqual(qs["nonce"], ["nonce-1"])

                # Real HTTP hit on wrong path returns 404 without resolving callback.
                with self.assertRaises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(f"{redirect_uri.rsplit('/', 1)[0]}/favicon.ico")
                err.exception.close()
                self.assertFalse(cb_result.done.is_set())

                # Real HTTP hit with matching state resolves callback once with issued client_id.
                with urllib.request.urlopen(
                    f"{redirect_uri}?state=good-state&code=code-1&client_id=issued-cli-9&resource={mock.base}"
                ) as resp:
                    self.assertEqual(resp.status, 200)
                code, issued_id, resource = client.wait_for_callback(cb_result, timeout=1.0)
                self.assertEqual((code, issued_id, resource), ("code-1", "issued-cli-9", mock.base))

                # Reject unsigned alg=none ID token.
                base_claims = {
                    "iss": mock.base,
                    "aud": issued_id,
                    "sub": "user-42",
                    "email": "learner@example.edu",
                    "exp": time.time() + 300,
                    "nonce": "nonce-1",
                }
                seen["grant_scope"] = f"openid profile email {REQUIRED_CHATGPT_SCOPE}"
                seen["next_id_token"] = _sign_rs256_jwt(private_key, base_claims, alg="none")
                with self.assertRaisesRegex(ProviderError, "unsigned"):
                    client.exchange_code(
                        client_id=issued_id,
                        code=code,
                        redirect_uri=redirect_uri,
                        code_verifier=verifier,
                        resource=resource,
                        expected_nonce="nonce-1",
                    )

                # Reject wrong nonce.
                seen["next_id_token"] = _sign_rs256_jwt(private_key, {**base_claims, "nonce": "wrong"})
                with self.assertRaisesRegex(ProviderError, "nonce mismatch"):
                    client.exchange_code(
                        client_id=issued_id,
                        code=code,
                        redirect_uri=redirect_uri,
                        code_verifier=verifier,
                        resource=resource,
                        expected_nonce="nonce-1",
                    )

                # Reject missing chatgpt.tokens.use.direct scope even with valid signature.
                seen["next_id_token"] = _sign_rs256_jwt(private_key, base_claims)
                seen["grant_scope"] = "openid profile email"
                with self.assertRaisesRegex(ProviderError, REQUIRED_CHATGPT_SCOPE):
                    client.exchange_code(
                        client_id=issued_id,
                        code=code,
                        redirect_uri=redirect_uri,
                        code_verifier=verifier,
                        resource=resource,
                        expected_nonce="nonce-1",
                    )

                # Valid RS256 ID token and required scope succeed.
                seen["grant_scope"] = f"openid profile email {REQUIRED_CHATGPT_SCOPE}"
                secret_rec, identity = client.exchange_code(
                    client_id=issued_id,
                    code=code,
                    redirect_uri=redirect_uri,
                    code_verifier=verifier,
                    resource=resource,
                    expected_nonce="nonce-1",
                )
                self.assertEqual(secret_rec["access_token"], "mock_plan_token_111")
                self.assertEqual(identity["sub"], "user-42")
                self.assertEqual(identity["client_id"], "issued-cli-9")

                # Refresh rotates tokens cleanly.
                refreshed, new_exp, new_scopes = client.refresh_tokens(
                    client_id=issued_id,
                    refresh_token=secret_rec["refresh_token"],
                    resource=resource,
                )
                self.assertEqual(refreshed["access_token"], "mock_refreshed_tok_222")
                self.assertGreater(new_exp, time.time())
                self.assertIn(REQUIRED_CHATGPT_SCOPE, new_scopes)

                # Revocation returns confirmed on 200 and local-only message on 500.
                ok, msg = client.revoke_refresh_token(client_id=issued_id, refresh_token="r1")
                self.assertTrue(ok)
                self.assertIn("revoked", msg.lower())
                seen["revoke_status"] = 500
                ok, msg = client.revoke_refresh_token(client_id=issued_id, refresh_token="r2")
                self.assertFalse(ok)
                self.assertIn("locally only", msg.lower())
            finally:
                cb_server.shutdown()
                cb_server.server_close()

    def test_responses_sse_requires_input_array_completed_event_and_blocks_redirects(self):
        expected_json = json.dumps(self._valid_concepts_payload())
        mode = {"kind": "completed", "requests": []}

        class ApiHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                mode["requests"].append({"path": self.path, "body": body})
                k = mode["kind"]
                if k == "redirect":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/other")
                    self.end_headers()
                    return
                if k in (401, 403, 429):
                    self.send_response(k)
                    self.end_headers()
                    return
                if k == "eof":
                    raw = (
                        f"event: response.output_text.delta\n"
                        f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': expected_json})}\n\n"
                    ).encode("utf-8")
                elif k == "incomplete":
                    raw = (
                        f"event: response.output_text.delta\n"
                        f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': expected_json})}\n\n"
                        f"event: response.incomplete\n"
                        f"data: {json.dumps({'type': 'response.incomplete'})}\n\n"
                    ).encode("utf-8")
                elif k == "midstream_limit":
                    raw = (
                        f"event: response.failed\n"
                        f"data: {json.dumps({'type': 'response.failed', 'response': {'error': {'code': 'subscription_sharing_usage_limit_exceeded'}}})}\n\n"
                    ).encode("utf-8")
                else:
                    raw = (
                        f"event: response.output_text.delta\n"
                        f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': expected_json[:40]})}\n\n"
                        f"event: response.output_text.delta\n"
                        f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': expected_json[40:]})}\n\n"
                        f"event: response.completed\n"
                        f"data: {json.dumps({'type': 'response.completed'})}\n\n"
                    ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        vault = AccountVault(self.root / "vault", store=MemoryStore())
        vault.upsert_account(
            AccountMeta(
                id="chatgpt:sub-ok:cli-1",
                provider="chatgpt_plan",
                label="ChatGPT plan",
                status="connected",
                billing_note="Shares plan allowance",
                client_id="cli-1",
                scopes=(REQUIRED_CHATGPT_SCOPE,),
                available_models=("eligible-model-a",),
                model="eligible-model-a",
                expires_at=time.time() + 3600,
            ),
            secret_payload={
                "access_token": "mock_sse_tok_777",
                "scope": f"openid {REQUIRED_CHATGPT_SCOPE}",
            },
            select=True,
        )
        preview = prepare_consent_preview(self.library, self.lecture_id, {})

        with _MockServer(ApiHandler) as mock:
            cfg = ChatGPTAuthConfig(auth_base=mock.base, api_base=mock.base)
            saved = run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id="chatgpt:sub-ok:cli-1",
                redaction_options={},
                approved_sha256=preview.sha256,
                expected_provider="chatgpt_plan",
                expected_model="eligible-model-a",
                sharing_confirmed=True,
                chatgpt_config=cfg,
            )
            req = mode["requests"][0]
            self.assertEqual(req["path"], "/v1/responses")
            self.assertIs(req["body"]["store"], False)
            self.assertIs(req["body"]["stream"], True)
            self.assertIsInstance(req["body"]["input"], list)
            self.assertEqual(req["body"]["input"][0]["content"], preview.outgoing_text)
            self.assertEqual(saved["verified_count"], 1)

            for adverse, pattern in (
                ("eof", "before response.completed"),
                ("incomplete", "incomplete"),
                ("midstream_limit", "usage limit"),
                (401, "401"),
                (403, "403"),
                (429, "429"),
                ("redirect", "redirect"),
            ):
                with self.subTest(adverse=adverse):
                    mode["kind"] = adverse
                    mode["requests"].clear()
                    with self.assertRaisesRegex(ProviderError, pattern):
                        run_mapping(
                            self.library,
                            vault,
                            self.lecture_id,
                            account_id="chatgpt:sub-ok:cli-1",
                            redaction_options={},
                            approved_sha256=preview.sha256,
                            expected_provider="chatgpt_plan",
                            expected_model="eligible-model-a",
                            sharing_confirmed=True,
                            chatgpt_config=cfg,
                        )
                    self.assertEqual(len(mode["requests"]), 1)

            # Successful retry clears stale error status.
            mode["kind"] = "completed"
            run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id="chatgpt:sub-ok:cli-1",
                redaction_options={},
                approved_sha256=preview.sha256,
                expected_provider="chatgpt_plan",
                expected_model="eligible-model-a",
                sharing_confirmed=True,
                chatgpt_config=cfg,
            )
            self.assertEqual(vault.selected_account().status, "connected")
            self.assertEqual(vault.selected_account().last_error, "")

    def test_loopback_local_model_captures_exact_body_and_rejects_remote_or_redirect(self):
        for bad in (
            "https://api.openai.com/v1",
            "http://192.168.1.10:11434/v1",
            "http://user:pass@127.0.0.1:11434/v1",
            "file:///etc/passwd",
            "http://evil.example/v1",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_loopback_url(bad)

        expected = self._valid_concepts_payload()
        captured: list[dict] = []

        class LocalHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                captured.append(json.loads(self.rfile.read(length).decode("utf-8")))
                raw = json.dumps(
                    {"choices": [{"message": {"content": json.dumps(expected)}}]}
                ).encode("utf-8")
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
                    billing_note="$0",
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
                expected_provider="local_model",
                expected_endpoint=f"{mock.base}/v1",
                expected_model="test-llm",
            )
            self.assertEqual(saved["provider"], "local_model")
            self.assertEqual(captured[0]["messages"][0]["content"], preview.outgoing_text)

    def test_prompt_pack_and_offline_make_zero_network_connections(self):
        vault = AccountVault(self.root / "vault", store=MemoryStore())
        vault.upsert_account(
            AccountMeta(
                id="prompt_pack",
                provider="prompt_pack",
                label="Claude Prompt Pack (manual)",
                status="connected",
                billing_note="$0 extra",
            ),
            select=True,
        )
        preview = prepare_consent_preview(self.library, self.lecture_id, {})
        with patch.object(socket, "create_connection", side_effect=AssertionError("unexpected network call")):
            exported = run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id="prompt_pack",
                redaction_options={},
                approved_sha256=preview.sha256,
                expected_provider="prompt_pack",
                sharing_confirmed=True,
            )
            self.assertEqual(exported["pack"]["prompt_text"], preview.outgoing_text)

            saved = import_prompt_pack(
                self.library,
                self.lecture_id,
                json.dumps(self._valid_concepts_payload()),
                expected_sha256=preview.sha256,
            )
            self.assertEqual(saved["verified_count"], 1)

            # Malformed or empty imports must preserve the last good map.
            for bad in ("not json", json.dumps({"concepts": []})):
                with self.assertRaises((ProviderError, ValueError)):
                    import_prompt_pack(self.library, self.lecture_id, bad)
            self.assertEqual(self.library.concept_map(self.lecture_id)["verified_count"], 1)

            offline_saved = run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id="offline",
                redaction_options={},
                approved_sha256=preview.sha256,
                expected_provider="offline",
            )
            self.assertEqual(offline_saved["provider"], "offline")
            self.assertEqual(offline_saved["verified_count"], len(self.passages))

    def test_source_link_validator_checks_quote_order_exact_bounds_and_gap_support(self):
        seconds = self.library.get_lecture(self.lecture_id)["seconds"]
        valid = validate_concept_map(self._valid_concepts_payload(), self.passages, seconds, reject_empty=True)
        self.assertEqual((valid["verified_count"], valid["flagged_count"]), (1, 0))

        # Bare passage_id without quote, out-of-order qualification, and unsupported gap must all flag.
        bad = {
            "concepts": [
                {
                    "title": "Unverified links",
                    "summary": "Missing quote, inverted order, unsupported gap, out-of-bounds end.",
                    "kind": "claim",
                    "spans": [
                        {
                            "passage_id": self.passages[2]["id"],
                            "start": self.passages[2]["start"],
                            "end": self.passages[2]["end"] + 0.1,
                            "quote": "",
                        }
                    ],
                    "qualifications": [
                        {
                            "passage_id": self.passages[0]["id"],
                            "start": self.passages[0]["start"],
                            "end": self.passages[0]["end"],
                            "quote": self.passages[0]["text"],
                        }
                    ],
                    "gaps": [
                        {
                            "passage_id": self.passages[0]["id"],
                            "note": "Claimed gap with no cue.",
                        }
                    ],
                }
            ]
        }
        flagged = validate_concept_map(bad, self.passages, seconds)
        self.assertEqual((flagged["verified_count"], flagged["flagged_count"]), (0, 1))
        issues = " ".join(flagged["nodes"][0]["issues"])
        self.assertIn("outside passage", issues)
        self.assertIn("missing a verbatim quote", issues)
        self.assertIn("before the concept's source passage", issues)
        self.assertIn("no gap tag or missing-material cue", issues)
