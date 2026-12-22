"""Mock-only checks for AI concept mapping: vault isolation, redaction, OAuth PKCE/JWKS,
Responses SSE (input array, store=false, response.completed), loopback local models,
Prompt Pack, GLib dispatch, and strict source-link validation."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import stat
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from lecture_atlas.library import Library
from lecture_atlas.mapper import (
    import_prompt_pack,
    prepare_consent_preview,
    run_mapping,
    validate_concept_map,
)
from lecture_atlas.providers import (
    DEFAULT_CHATGPT_USAGE_URL,
    PROVIDER_CATALOG,
    REQUIRED_CHATGPT_SCOPE,
    ChatGPTAuthConfig,
    ChatGPTPlanClient,
    LocalModelClient,
    ProviderError,
    _start_loopback_callback,
    provider_info,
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
        "kid": "rsa-key-1",
        "use": "sig",
        "alg": "RS256",
        "n": _b64url(n_bytes),
        "e": _b64url(e_bytes),
    }
    return private_key, jwk


def _generate_ec_jwk():
    private_key = ec.generate_private_key(ec.SECP256R1())
    pub = private_key.public_key().public_numbers()
    jwk = {
        "kty": "EC",
        "kid": "ec-key-1",
        "crv": "P-256",
        "use": "sig",
        "alg": "ES256",
        "x": _b64url(pub.x.to_bytes(32, "big")),
        "y": _b64url(pub.y.to_bytes(32, "big")),
    }
    return private_key, jwk


def _sign_jwt(private_key, payload: dict, *, kid: str, alg: str) -> str:
    header = {"alg": alg, "typ": "JWT", "kid": kid}
    h = _b64url(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    p = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{h}.{p}".encode("ascii")
    if alg == "none":
        return f"{h}.{p}."
    if alg == "RS256":
        sig = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    else:
        der = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
        r, s = decode_dss_signature(der)
        sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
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


class _FailingDeleteStore:
    backend_name = "secret-1"

    def get(self, key: str) -> str | None:
        return json.dumps({"access_token": "tok_secret_123456"})

    def set(self, key: str, value: str) -> None:
        pass

    def delete(self, key: str) -> bool:
        return False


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
            self.assertEqual(DEFAULT_CHATGPT_USAGE_URL, "https://chatgpt.com/settings/usage")
            self.assertIn("enabled credits", provider_info("chatgpt_plan")["billing_note"])

    def test_vault_isolates_file_backed_chatgpt_mapping_rolls_back_and_checks_permissions(self):
        expected_json = json.dumps(self._valid_concepts_payload())

        class ApiHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                raw = (
                    f"event: response.output_text.delta\n"
                    f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': expected_json})}\n\n"
                    f"event: response.completed\n"
                    f"data: {json.dumps({'type': 'response.completed'})}\n\n"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        vault_dir = self.library.directory
        secret_file = vault_dir / "credentials.vault.json"
        store = FileStore(secret_file)
        vault = AccountVault(vault_dir, store=store)
        token = "mock_chatgpt_access_token_XYZ987654"
        vault.upsert_account(
            AccountMeta(
                id="chatgpt:sub-1:oaiapp_aaa111",
                provider="chatgpt_plan",
                label="ChatGPT plan (student@example.edu · a1)",
                status="connected",
                billing_note=provider_info("chatgpt_plan")["billing_note"],
                identity="student@example.edu",
                client_id="oaiapp_aaa111",
                scopes=(REQUIRED_CHATGPT_SCOPE,),
                available_models=("eligible-slug-1",),
                model="eligible-slug-1",
                expires_at=time.time() + 3600,
            ),
            secret_payload={
                "access_token": token,
                "refresh_token": "mock_refresh_ABC123",
                "scope": f"openid {REQUIRED_CHATGPT_SCOPE}",
            },
            select=True,
        )
        self.assertEqual(stat.S_IMODE(os.lstat(secret_file).st_mode), 0o600)
        preview = prepare_consent_preview(self.library, self.lecture_id, {})
        with _MockServer(ApiHandler) as mock:
            run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id="chatgpt:sub-1:oaiapp_aaa111",
                redaction_options={},
                approved_sha256=preview.sha256,
                expected_provider="chatgpt_plan",
                expected_model="eligible-slug-1",
                sharing_confirmed=True,
                chatgpt_config=ChatGPTAuthConfig(auth_base=mock.base, api_base=mock.base),
            )
        self.assertNotIn(token, vault.meta_path.read_text(encoding="utf-8"))
        self.assertNotIn(token, json.dumps(vault.public_state()))
        self.assertNotIn(token.encode(), (self.library.directory / "library.sqlite3").read_bytes())

        # Simulate failed permission tightening on a permissive file.
        os.chmod(secret_file, 0o644)
        with patch("lecture_atlas.vault.os.chmod", return_value=None):
            with self.assertRaisesRegex(ValueError, "0600"):
                store.get("chatgpt:sub-1:oaiapp_aaa111")
        os.chmod(secret_file, 0o600)

        # Metadata failure after credential write rolls back the secret.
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
        failing_vault = AccountVault(self.root / "fail-vault", store=_FailingDeleteStore())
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

        vault.disconnect("chatgpt:sub-1:oaiapp_aaa111")
        self.assertIsNone(store.get("chatgpt:sub-1:oaiapp_aaa111"))
        self.assertEqual(vault.list_accounts(), [])

    def test_echoed_token_is_scrubbed_through_real_stream_error_and_vault_metadata(self):
        token = "mock_secret_echo_token_919191"

        class EchoErrorHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                raw = (
                    f"event: response.failed\n"
                    f"data: {json.dumps({'type': 'response.failed', 'response': {'error': {'message': f'bad Bearer {token} raw {token}'}}})}\n\n"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        vault = AccountVault(self.root / "vault", store=MemoryStore())
        vault.upsert_account(
            AccountMeta(
                id="chatgpt:sub-echo:cli-e",
                provider="chatgpt_plan",
                label="ChatGPT plan",
                status="connected",
                billing_note=provider_info("chatgpt_plan")["billing_note"],
                scopes=(REQUIRED_CHATGPT_SCOPE,),
                available_models=("eligible-slug-1",),
                model="eligible-slug-1",
                expires_at=time.time() + 3600,
            ),
            secret_payload={"access_token": token, "scope": f"openid {REQUIRED_CHATGPT_SCOPE}"},
            select=True,
        )
        preview = prepare_consent_preview(self.library, self.lecture_id, {})
        with _MockServer(EchoErrorHandler) as mock:
            with self.assertRaises(ProviderError) as err:
                run_mapping(
                    self.library,
                    vault,
                    self.lecture_id,
                    account_id="chatgpt:sub-echo:cli-e",
                    redaction_options={},
                    approved_sha256=preview.sha256,
                    expected_provider="chatgpt_plan",
                    expected_model="eligible-slug-1",
                    sharing_confirmed=True,
                    chatgpt_config=ChatGPTAuthConfig(auth_base=mock.base, api_base=mock.base),
                )
        self.assertNotIn(token, str(err.exception))
        self.assertNotIn(token, json.dumps(vault.public_state()))
        self.assertIn("[redacted]", vault.selected_account().last_error)

    def test_redaction_toggles_work_independently_and_preserve_math_precision(self):
        cleaned, counts = redact_text(
            "Student 1: What about freight?\nNormal lecture line.",
            RedactionOptions(redact_qa=True),
        )
        self.assertEqual(cleaned, "[Q&A redacted]\nNormal lecture line.")
        self.assertEqual(counts["qa"], 1)

        cleaned, counts = redact_text(
            "Call office at +91 98765 43210 for slides.",
            RedactionOptions(redact_qa=False, redact_emails=False, redact_phones=True, redact_urls=False, redact_ids=False),
        )
        self.assertNotIn("98765 43210", cleaned)
        self.assertEqual(counts["phones"], 1)

        cleaned, counts = redact_text(
            "Write to asha@example.edu today.",
            RedactionOptions(redact_qa=False, redact_emails=True, redact_phones=False, redact_urls=False, redact_ids=False),
        )
        self.assertNotIn("asha@example.edu", cleaned)
        self.assertEqual(counts["emails"], 1)

        cleaned, counts = redact_text(
            "See https://example.edu/notes/42 for context.",
            RedactionOptions(redact_qa=False, redact_emails=False, redact_phones=False, redact_urls=True, redact_ids=False),
        )
        self.assertNotIn("https://example.edu/notes/42", cleaned)
        self.assertEqual(counts["urls"], 1)

        cleaned, counts = redact_text(
            "The identity proof checks Student ID: STU-9981.",
            RedactionOptions(redact_qa=False, redact_emails=False, redact_phones=False, redact_urls=False, redact_ids=True),
        )
        self.assertIn("identity", cleaned)
        self.assertNotIn("STU-9981", cleaned)
        self.assertEqual(counts["ids"], 1)

        cleaned, counts = redact_text(
            "Dr. Patel noted Asha's region.",
            RedactionOptions(
                redact_qa=False, redact_emails=False, redact_phones=False, redact_urls=False, redact_ids=False,
                custom_terms=("Dr. Patel", "Asha"),
            ),
        )
        self.assertNotIn("Dr. Patel", cleaned)
        self.assertNotIn("Asha", cleaned)
        self.assertEqual(counts["custom"], 2)

        # Sub-millisecond math lecture timestamp stays exact.
        self.assertEqual(format_clock(4.8843125), "00:04.8843125")

    def test_consent_binds_exact_text_destination_and_sharing_confirmation(self):
        vault = AccountVault(self.root / "vault", store=MemoryStore())
        preview_on = prepare_consent_preview(self.library, self.lecture_id, {"custom_terms": "railways"})
        preview_off = prepare_consent_preview(self.library, self.lecture_id, {"custom_terms": ""})
        self.assertNotEqual(preview_on.sha256, preview_off.sha256)

        with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
            run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id="offline",
                redaction_options={"custom_terms": ""},
                approved_sha256=preview_on.sha256,
                expected_provider="offline",
            )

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

        vault.upsert_account(
            AccountMeta(
                id="prompt_pack",
                provider="prompt_pack",
                label="Claude Prompt Pack",
                status="connected",
                billing_note=provider_info("prompt_pack")["billing_note"],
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

    def test_rfc7636_pkce_oauth_contract_rs256_es256_models_refresh_and_revoke(self):
        # Fixed RFC 7636 Appendix B S256 test vector.
        verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
        expected_challenge = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
        self.assertEqual(
            _b64url(hashlib.sha256(verifier.encode("ascii")).digest()),
            expected_challenge,
        )

        rsa_priv, rsa_jwk = _generate_rsa_jwk()
        ec_priv, ec_jwk = _generate_ec_jwk()
        jwks = {"keys": [rsa_jwk, ec_jwk]}
        seen: dict = {"token_forms": [], "revoked": [], "model_auth": None}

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
                elif self.path == "/v1/models":
                    seen["model_auth"] = self.headers.get("Authorization")
                    self._json(
                        {
                            "models": [
                                {"slug": "hidden-internal", "display_name": "Hidden", "visibility": "hide"},
                                {"slug": "gpt-eligible-first", "display_name": "First", "visibility": "list"},
                                {"slug": "gpt-eligible-second", "display_name": "Second", "visibility": "list"},
                            ]
                        }
                    )
                elif self.path == "/redirect-test":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/v1/models")
                    self.end_headers()
                else:
                    self.send_error(404)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode("utf-8")).items()}
                if self.path == "/api/accounts/oauth/token":
                    seen["token_forms"].append(form)
                    if form.get("grant_type") == "refresh_token":
                        self._json(
                            {
                                "access_token": "mock_refreshed_tok_222",
                                "refresh_token": "mock_refresh_rot_222",
                                "expires_in": 3600,
                                "scope": f"openid profile email {REQUIRED_CHATGPT_SCOPE}",
                            }
                        )
                        return
                    self._json(
                        {
                            "access_token": "mock_plan_token_111",
                            "refresh_token": "mock_refresh_111",
                            "id_token": seen["next_id_token"],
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
            self.assertEqual(client.config.resource, f"{mock.base}/v1")

            # OAuth redirect is refused without making a second request.
            with self.assertRaisesRegex(ProviderError, "redirect"):
                client._get_json(f"{mock.base}/redirect-test")

            # Wrong state returns 400 and fails wait_for_callback.
            cb_bad, bad_uri, bad_res = _start_loopback_callback("expected-state")
            try:
                with self.assertRaises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(f"{bad_uri}?state=wrong-state&code=c1&client_id=oaiapp_1")
                self.assertEqual(err.exception.code, 400)
                err.exception.close()
                with self.assertRaisesRegex(ProviderError, "state mismatch"):
                    client.wait_for_callback(bad_res, timeout=1.0)
            finally:
                cb_bad.shutdown()
                cb_bad.server_close()

            # Missing initial client_id is rejected.
            cb_no_id, no_id_uri, no_id_res = _start_loopback_callback("s2")
            try:
                with urllib.request.urlopen(f"{no_id_uri}?state=s2&code=c2") as resp:
                    self.assertEqual(resp.status, 200)
                with self.assertRaisesRegex(ProviderError, "issued client_id"):
                    client.wait_for_callback(no_id_res, timeout=1.0)
            finally:
                cb_no_id.shutdown()
                cb_no_id.server_close()

            # Normal initial callback omits resource -> uses versioned /v1 resource; second hit returns 409.
            cb_ok, redirect_uri, cb_res = _start_loopback_callback("good-state")
            try:
                auth_url = client.build_authorize_url(
                    redirect_uri=redirect_uri,
                    ext_agent_host_id="la-host-1",
                    state="good-state",
                    nonce="nonce-1",
                    code_challenge=expected_challenge,
                )
                qs = parse_qs(urlsplit(auth_url).query)
                self.assertEqual(urlsplit(auth_url).path, "/api/accounts/authorize")
                self.assertEqual(qs["resource"], [f"{mock.base}/v1"])
                self.assertEqual(qs["client_id"], ["dynamic_agent_client"])
                self.assertEqual(qs["agent_name_hint"], ["Lecture Atlas"])

                with urllib.request.urlopen(f"{redirect_uri}?state=good-state&code=code-1&client_id=oaiapp_issued9") as resp:
                    self.assertEqual(resp.status, 200)
                with self.assertRaises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(f"{redirect_uri}?state=good-state&code=code-dup&client_id=oaiapp_issued9")
                self.assertEqual(err.exception.code, 409)
                err.exception.close()

                code, issued_id, resource = client.wait_for_callback(cb_res, timeout=1.0)
                self.assertEqual((code, issued_id, resource), ("code-1", "oaiapp_issued9", f"{mock.base}/v1"))

                claims = {
                    "iss": mock.base,
                    "aud": issued_id,
                    "sub": "user-42",
                    "email": "learner@example.edu",
                    "exp": time.time() + 300,
                    "nonce": "nonce-1",
                }
                seen["grant_scope"] = f"openid profile email {REQUIRED_CHATGPT_SCOPE}"

                # Unsigned alg=none rejected.
                seen["next_id_token"] = _sign_jwt(rsa_priv, claims, kid="rsa-key-1", alg="none")
                with self.assertRaisesRegex(ProviderError, "unsigned"):
                    client.exchange_code(
                        client_id=issued_id, code=code, redirect_uri=redirect_uri,
                        code_verifier=verifier, resource=resource, expected_nonce="nonce-1",
                    )

                # Valid ES256 JOSE signature succeeds.
                seen["next_id_token"] = _sign_jwt(ec_priv, claims, kid="ec-key-1", alg="ES256")
                secret_rec, identity = client.exchange_code(
                    client_id=issued_id, code=code, redirect_uri=redirect_uri,
                    code_verifier=verifier, resource=resource, expected_nonce="nonce-1",
                )
                self.assertEqual(identity["sub"], "user-42")
                self.assertEqual(seen["token_forms"][-1]["resource"], f"{mock.base}/v1")
                self.assertEqual(seen["token_forms"][-1]["client_id"], "oaiapp_issued9")

                # Invalid ES256 signature fails.
                tampered = seen["next_id_token"][:-2] + ("AA" if not seen["next_id_token"].endswith("AA") else "BB")
                seen["next_id_token"] = tampered
                with self.assertRaisesRegex(ProviderError, "signature verification failed"):
                    client.exchange_code(
                        client_id=issued_id, code=code, redirect_uri=redirect_uri,
                        code_verifier=verifier, resource=resource, expected_nonce="nonce-1",
                    )

                # Valid RS256 signature succeeds and fetch_models reads list-visible slugs in server order.
                seen["next_id_token"] = _sign_jwt(rsa_priv, claims, kid="rsa-key-1", alg="RS256")
                secret_rec, _ = client.exchange_code(
                    client_id=issued_id, code=code, redirect_uri=redirect_uri,
                    code_verifier=verifier, resource=resource, expected_nonce="nonce-1",
                )
                models = client.fetch_models(secret_rec["access_token"])
                self.assertEqual(models, ("gpt-eligible-first", "gpt-eligible-second"))
                self.assertEqual(seen["model_auth"], "Bearer mock_plan_token_111")

                # Refresh sends versioned /v1 resource and issued client_id.
                refreshed, new_exp, new_scopes = client.refresh_tokens(
                    client_id=issued_id,
                    refresh_token=secret_rec["refresh_token"],
                    resource=resource,
                )
                self.assertEqual(seen["token_forms"][-1]["grant_type"], "refresh_token")
                self.assertEqual(seen["token_forms"][-1]["resource"], f"{mock.base}/v1")
                self.assertEqual(refreshed["access_token"], "mock_refreshed_tok_222")
                self.assertGreater(new_exp, time.time())
                self.assertIn(REQUIRED_CHATGPT_SCOPE, new_scopes)

                # Revocation sends form fields and handles 200 vs 500 accurately.
                ok, msg = client.revoke_refresh_token(client_id=issued_id, refresh_token="r1")
                self.assertTrue(ok)
                self.assertEqual(seen["revoked"][-1]["token_type_hint"], "refresh_token")
                self.assertEqual(seen["revoked"][-1]["client_id"], issued_id)
                seen["revoke_status"] = 500
                ok, msg = client.revoke_refresh_token(client_id=issued_id, refresh_token="r2")
                self.assertFalse(ok)
                self.assertIn("locally only", msg.lower())
            finally:
                cb_ok.shutdown()
                cb_ok.server_close()

    def test_glib_idle_notify_dispatches_map_export_and_error_without_kwargs_error(self):
        from lecture_atlas.__main__ import Desktop
        from gi.repository import GLib

        delivered: list[tuple] = []
        fake = object.__new__(Desktop)
        fake.notify = lambda event, value=None, **details: delivered.append((event, value, details))

        fake._idle_notify("mapped", {"verified_count": 1}, lecture=1, request_id=7)
        fake._idle_notify("prompt_pack_ready", {"prompt_text": "p"}, lecture=2, request_id=8)
        fake._idle_notify("map_error", "stopped", lecture=3, request_id=9)

        ctx = GLib.MainContext.default()
        while ctx.pending():
            ctx.iteration(False)

        self.assertEqual(
            delivered,
            [
                ("mapped", {"verified_count": 1}, {"lecture": 1, "request_id": 7}),
                ("prompt_pack_ready", {"prompt_text": "p"}, {"lecture": 2, "request_id": 8}),
                ("map_error", "stopped", {"lecture": 3, "request_id": 9}),
            ],
        )

    def test_loopback_local_model_refuses_redirects_and_remote_urls(self):
        for bad in (
            "https://api.openai.com/v1",
            "http://192.168.1.10:11434/v1",
            "http://user:pass@127.0.0.1:11434/v1",
            "file:///etc/passwd",
            "http://evil.example/v1",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_loopback_url(bad)

        hits = []

        class RedirectLocalHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                hits.append(self.path)
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/target")
                self.end_headers()

        preview = prepare_consent_preview(self.library, self.lecture_id, {})
        with _MockServer(RedirectLocalHandler) as mock:
            with self.assertRaisesRegex(ProviderError, "redirect"):
                LocalModelClient().map_text(f"{mock.base}/v1", "test-llm", preview)
        self.assertEqual(hits, ["/v1/chat/completions"])

    def test_prompt_pack_rejects_unverified_maps_without_overwriting_and_uses_zero_sockets(self):
        vault = AccountVault(self.root / "vault", store=MemoryStore())
        vault.upsert_account(
            AccountMeta(
                id="prompt_pack",
                provider="prompt_pack",
                label="Claude Prompt Pack",
                status="connected",
                billing_note=provider_info("prompt_pack")["billing_note"],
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

            good = import_prompt_pack(
                self.library,
                self.lecture_id,
                json.dumps(self._valid_concepts_payload()),
                server_consent_sha256=preview.sha256,
            )
            self.assertEqual(good["verified_count"], 1)

            bad_payloads = [
                "not json",
                json.dumps({"concepts": []}),
                json.dumps({"concepts": [{"title": "Empty", "spans": []}]}),
                json.dumps({"concepts": [{"title": "Unknown", "spans": [{"passage_id": 99999, "quote": "fake"}]}]}),
                json.dumps({"concepts": [{"title": "Invented", "spans": [{"passage_id": self.passages[1]["id"], "quote": "never said"}]}]}),
            ]
            for bad in bad_payloads:
                with self.subTest(bad=bad[:30]), self.assertRaises((ProviderError, ValueError)):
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

    def test_source_link_validator_checks_gap_annotation_order_and_single_issue(self):
        seconds = self.library.get_lecture(self.lecture_id)["seconds"]
        bad = {
            "concepts": [
                {
                    "title": "Unverified gap",
                    "summary": "Ordinary phrase income gap must not verify a gap.",
                    "kind": "gap",
                    "spans": [
                        {
                            "passage_id": self.passages[0]["id"],
                            "start": self.passages[0]["start"],
                            "end": self.passages[0]["end"],
                            "quote": self.passages[0]["text"],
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
                            "note": "income gap mentioned",
                        }
                    ],
                }
            ]
        }
        flagged = validate_concept_map(bad, self.passages, seconds)
        self.assertEqual(flagged["flagged_count"], 1)
        issues = " ".join(flagged["nodes"][0]["issues"])
        self.assertIn("no supported gap passage", issues)
        self.assertIn("no gap tag or missing-material cue", issues)

        # Qualification ordering issue is recorded once (not duplicated).
        inverted = {
            "concepts": [
                {
                    "title": "Order check",
                    "kind": "claim",
                    "spans": [
                        {
                            "passage_id": self.passages[2]["id"],
                            "start": self.passages[2]["start"],
                            "end": self.passages[2]["end"],
                            "quote": self.passages[2]["text"],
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
                }
            ]
        }
        res = validate_concept_map(inverted, self.passages, seconds)
        order_issues = [i for i in res["nodes"][0]["issues"] if "before the concept's source passage" in i]
        self.assertEqual(len(order_issues), 1)
