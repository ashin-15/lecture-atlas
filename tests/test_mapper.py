"""Mock-only checks for AI concept mapping: vault isolation, redaction, OAuth PKCE/JWKS,
Responses SSE (input array, store=false, response.completed), loopback local models,
Prompt Pack, GLib import/map dispatch, and strict source-link validation."""

from __future__ import annotations

import base64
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
from uuid import UUID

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
    make_pkce_pair,
    provider_info,
    validate_loopback_url,
)
from lecture_atlas.redaction import RedactionOptions, format_clock, redact_text
from lecture_atlas.vault import AccountMeta, AccountVault, FileStore, MemoryStore

_RFC7636_ENTROPY = base64.urlsafe_b64decode("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk=")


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


class _FakeSecret1Store:
    backend_name = "secret-1"

    def __init__(self, backing: dict[str, str]):
        self.backing = backing

    def get(self, key: str) -> str | None:
        return self.backing.get(key)

    def set(self, key: str, value: str) -> None:
        self.backing[key] = value

    def delete(self, key: str) -> bool:
        self.backing.pop(key, None)
        return True


class _FakeView:
    def __init__(self):
        self.scripts: list[str] = []

    def evaluate_javascript(self, script: str, length: int = -1):
        self.scripts.append(script)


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
                {"local_gemma", "chatgpt_plan", "local_model", "prompt_pack", "offline"},
            )
            self.assertEqual(DEFAULT_CHATGPT_USAGE_URL, "https://chatgpt.com/settings/usage")
            self.assertIn("enabled credits", provider_info("chatgpt_plan")["billing_note"])

    def test_host_id_uses_urn_uuid_and_migrates_legacy_la_prefix(self):
        """Ensure generated and migrated host IDs follow OpenAI's documented URI format."""
        from lecture_atlas.__main__ import Desktop

        first_dir = self.root / "host-first"
        first_vault = AccountVault(first_dir, store=MemoryStore())
        first_id = first_vault.host_id()
        self.assertTrue(first_id.startswith("urn:uuid:"))
        parsed_first = UUID(first_id)
        self.assertEqual(parsed_first.version, 4)
        self.assertEqual(first_id, parsed_first.urn)

        reopened_id = AccountVault(first_dir, store=MemoryStore()).host_id()
        self.assertEqual(reopened_id, first_id)

        second_id = AccountVault(self.root / "host-second", store=MemoryStore()).host_id()
        self.assertTrue(second_id.startswith("urn:uuid:"))
        self.assertEqual(UUID(second_id).version, 4)
        self.assertNotEqual(second_id, first_id)

        from threading import Event

        desktop = object.__new__(Desktop)
        desktop.vault = first_vault
        desktop.login_busy = False
        desktop._closing = False
        desktop._signin_lock = __import__("threading").Lock()
        desktop._signin_seq = 0
        desktop._pending_signin = None
        desktop._clipboard_owner = None
        desktop._idle_notify = lambda *args, **kwargs: None
        opened_first = Event()
        with (
            patch("webbrowser.open", side_effect=lambda _u: (opened_first.set(), False)[1]) as browser,
            patch.object(ChatGPTPlanClient, "wait_for_callback", side_effect=lambda *a, **k: (opened_first.wait(2.0), (_ for _ in ()).throw(ProviderError("stop wait")))),
            patch("socket.socket.connect", side_effect=AssertionError("network disabled")),
        ):
            desktop._handle_connect_chatgpt(0)
        self.assertTrue(opened_first.is_set())
        query = parse_qs(urlsplit(browser.call_args.args[0]).query)
        self.assertEqual(query["ext_agent_host_id"], [first_id])

        legacy_dir = self.root / "host-legacy"
        legacy_store = MemoryStore()
        legacy_vault = AccountVault(legacy_dir, store=legacy_store)
        legacy_account = AccountMeta(
            id="chatgpt:user-1:oaiapp_legacy",
            provider="chatgpt_plan",
            label="ChatGPT plan",
            status="connected",
            billing_note=provider_info("chatgpt_plan")["billing_note"],
            client_id="oaiapp_legacy",
        )
        legacy_vault.upsert_account(legacy_account, {"access_token": "tok_keep"}, select=True)
        legacy_hex = "cb1c6fc4532b4131a0395188281487d4"
        legacy_raw = f"la-{legacy_hex}"
        expected_migrated = UUID(hex=legacy_hex).urn
        meta = json.loads(legacy_vault.meta_path.read_text(encoding="utf-8"))
        meta["host_id"] = legacy_raw
        legacy_vault.meta_path.write_text(json.dumps(meta, indent=2, sort_keys=True), encoding="utf-8")
        os.chmod(legacy_vault.meta_path, 0o600)

        migrated_id = AccountVault(legacy_dir, store=legacy_store).host_id()
        self.assertEqual(migrated_id, expected_migrated)
        self.assertEqual(stat.S_IMODE(legacy_vault.meta_path.stat().st_mode), 0o600)
        persisted = json.loads(legacy_vault.meta_path.read_text(encoding="utf-8"))
        self.assertEqual(persisted["host_id"], expected_migrated)
        self.assertEqual(persisted["selected_id"], legacy_account.id)
        self.assertEqual(persisted["accounts"][0]["client_id"], "oaiapp_legacy")
        self.assertEqual(legacy_vault.get_secret(legacy_account.id), {"access_token": "tok_keep"})

        desktop_legacy = object.__new__(Desktop)
        desktop_legacy.vault = AccountVault(legacy_dir, store=legacy_store)
        desktop_legacy.login_busy = False
        desktop_legacy._closing = False
        desktop_legacy._signin_lock = __import__("threading").Lock()
        desktop_legacy._signin_seq = 0
        desktop_legacy._pending_signin = None
        desktop_legacy._clipboard_owner = None
        desktop_legacy._idle_notify = lambda *args, **kwargs: None
        opened_legacy = Event()
        with (
            patch("webbrowser.open", side_effect=lambda _u: (opened_legacy.set(), False)[1]) as browser,
            patch.object(ChatGPTPlanClient, "wait_for_callback", side_effect=lambda *a, **k: (opened_legacy.wait(2.0), (_ for _ in ()).throw(ProviderError("stop wait")))),
            patch("socket.socket.connect", side_effect=AssertionError("network disabled")),
        ):
            desktop_legacy._handle_connect_chatgpt(0)
        self.assertTrue(opened_legacy.is_set())
        legacy_query = parse_qs(urlsplit(browser.call_args.args[0]).query)
        self.assertEqual(legacy_query["ext_agent_host_id"], [expected_migrated])

        for idx, preserved in enumerate((
            "urn:uuid:11111111-2222-4333-8444-555555555555",
            "urn:ietf:params:oauth:jwk-thumbprint:sha-256:example",
            "did:key:z6Mkexample",
            "la-00000000000000000000000000000000",
            "la-host-1",
        )):
            case_dir = self.root / f"host-preserve-{idx}"
            case_vault = AccountVault(case_dir, store=MemoryStore())
            case_vault.meta_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            case_vault.meta_path.write_text(
                json.dumps({"host_id": preserved, "selected_id": None, "accounts": []}),
                encoding="utf-8",
            )
            os.chmod(case_vault.meta_path, 0o600)
            self.assertEqual(case_vault.host_id(), preserved)

    def test_vault_isolates_file_backed_chatgpt_mapping_rolls_back_and_checks_permissions(self):
        expected_json = json.dumps(self._valid_concepts_payload())
        captured_requests: list[dict] = []

        class ApiHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                captured_requests.append(
                    {"path": self.path, "auth": self.headers.get("Authorization"), "body": body}
                )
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
        acct_id = "chatgpt:sub-1:oaiapp_aaa111"
        vault.upsert_account(
            AccountMeta(
                id=acct_id,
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
        preview = prepare_consent_preview(
            self.library,
            self.lecture_id,
            {},
            account_id=acct_id,
            provider="chatgpt_plan",
            model="eligible-slug-1",
        )
        with _MockServer(ApiHandler) as mock:
            run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id=acct_id,
                redaction_options={},
                approved_sha256=preview.sha256,
                expected_provider="chatgpt_plan",
                expected_model="eligible-slug-1",
                sharing_confirmed=True,
                chatgpt_config=ChatGPTAuthConfig(auth_base=mock.base, api_base=mock.base),
            )
        req = captured_requests[0]
        self.assertEqual(req["path"], "/v1/responses")
        self.assertEqual(req["auth"], f"Bearer {token}")
        self.assertIs(req["body"]["store"], False)
        self.assertIs(req["body"]["stream"], True)
        self.assertEqual(req["body"]["model"], "eligible-slug-1")
        self.assertEqual(req["body"]["input"], [{"role": "user", "content": preview.outgoing_text}])

        self.assertNotIn(token, vault.meta_path.read_text(encoding="utf-8"))
        self.assertNotIn(token, json.dumps(vault.public_state()))
        self.assertNotIn(token.encode(), (self.library.directory / "library.sqlite3").read_bytes())

        os.chmod(secret_file, 0o644)
        with patch("lecture_atlas.vault.os.chmod", return_value=None):
            with self.assertRaisesRegex(ValueError, "0600"):
                store.get(acct_id)
        os.chmod(secret_file, 0o600)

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

        vault.disconnect(acct_id)
        self.assertIsNone(store.get(acct_id))
        self.assertEqual(vault.list_accounts(), [])

    def test_injected_secret_factory_covers_first_write_reopen_unavailable_and_removal(self):
        keyring_data: dict[str, str] = {}
        state = {"available": True}

        def factory():
            if not state["available"]:
                raise RuntimeError("keyring locked")
            return _FakeSecret1Store(keyring_data)

        vdir = self.root / "sec-vault"
        vault = AccountVault(vdir, secret_store_factory=factory)
        acct_id = "chatgpt:sub-s1:oaiapp_sec1"
        vault.upsert_account(
            AccountMeta(
                id=acct_id,
                provider="chatgpt_plan",
                label="ChatGPT plan (sec1)",
                status="connected",
                billing_note=provider_info("chatgpt_plan")["billing_note"],
                scopes=(REQUIRED_CHATGPT_SCOPE,),
            ),
            secret_payload={"access_token": "sec1_tok_888", "refresh_token": "sec1_ref_888"},
            select=True,
        )
        self.assertIn(acct_id, keyring_data)
        self.assertFalse((vdir / "credentials.vault.json").exists())

        reopened = AccountVault(vdir, secret_store_factory=factory)
        self.assertEqual(reopened.get_secret(acct_id)["access_token"], "sec1_tok_888")

        state["available"] = False
        with self.assertRaisesRegex(ValueError, "unavailable"):
            reopened.disconnect(acct_id)
        self.assertIsNotNone(reopened.get_account(acct_id))

        state["available"] = True
        reopened.disconnect(acct_id)
        self.assertNotIn(acct_id, keyring_data)
        self.assertEqual(reopened.list_accounts(), [])

        class _AlreadyGoneStore(_FakeSecret1Store):
            def delete(self, key: str) -> bool:
                self.backing.pop(key, None)
                return False

        gone_data: dict[str, str] = {}
        gone_vault = AccountVault(self.root / "gone-vault", secret_store_factory=lambda: _AlreadyGoneStore(gone_data))
        gone_vault.upsert_account(
            AccountMeta(
                id="chatgpt:sub-gone:cli-g",
                provider="chatgpt_plan",
                label="Gone",
                status="connected",
                billing_note="Shares plan allowance",
            ),
            secret_payload={"access_token": "gone_tok_1"},
            select=True,
        )
        gone_data.clear()
        gone_vault.disconnect("chatgpt:sub-gone:cli-g")
        self.assertIsNone(gone_vault.get_account("chatgpt:sub-gone:cli-g"))

        # File-owned credential written while Secret 1 is unavailable stays owned after Secret 1 returns.
        fallback_dir = self.root / "fallback-vault"
        avail = {"ok": False}
        sec_data: dict[str, str] = {}

        def toggling_factory():
            if not avail["ok"]:
                raise RuntimeError("keyring unavailable")
            return _FakeSecret1Store(sec_data)

        fb_vault = AccountVault(fallback_dir, secret_store_factory=toggling_factory)
        fb_vault.upsert_account(
            AccountMeta(
                id="chatgpt:sub-fb:cli-fb",
                provider="chatgpt_plan",
                label="Fallback",
                status="connected",
                billing_note="Shares plan allowance",
            ),
            secret_payload={"access_token": "fb_tok_123"},
            select=True,
        )
        self.assertEqual(sec_data, {})
        avail["ok"] = True
        reopened_fb = AccountVault(fallback_dir, secret_store_factory=toggling_factory)
        self.assertEqual(reopened_fb.get_secret("chatgpt:sub-fb:cli-fb")["access_token"], "fb_tok_123")
        reopened_fb.disconnect("chatgpt:sub-fb:cli-fb")
        self.assertEqual(sec_data, {})
        self.assertIsNone(reopened_fb.file_store.get("chatgpt:sub-fb:cli-fb"))

    def test_expired_chatgpt_account_refreshes_without_deadlock_and_disconnects(self):
        expected_json = json.dumps(self._valid_concepts_payload())
        seen: dict = {"refresh_forms": [], "infer_auth": None}

        class RefreshAndInferHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length).decode("utf-8")
                if self.path == "/api/accounts/oauth/token":
                    form = {k: v[0] for k, v in parse_qs(raw_body).items()}
                    seen["refresh_forms"].append(form)
                    payload = json.dumps(
                        {
                            "access_token": "rotated_access_tok_999",
                            "refresh_token": "rotated_refresh_tok_999",
                            "expires_in": 3600,
                            "scope": f"openid {REQUIRED_CHATGPT_SCOPE}",
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                seen["infer_auth"] = self.headers.get("Authorization")
                sse = (
                    f"event: response.output_text.delta\n"
                    f"data: {json.dumps({'type': 'response.output_text.delta', 'delta': expected_json})}\n\n"
                    f"event: response.completed\n"
                    f"data: {json.dumps({'type': 'response.completed'})}\n\n"
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse)))
                self.end_headers()
                self.wfile.write(sse)

        vault = AccountVault(self.root / "exp-vault", store=MemoryStore())
        acct_id = "chatgpt:sub-exp:oaiapp_exp1"
        vault.upsert_account(
            AccountMeta(
                id=acct_id,
                provider="chatgpt_plan",
                label="Expired ChatGPT",
                status="connected",
                billing_note=provider_info("chatgpt_plan")["billing_note"],
                client_id="oaiapp_exp1",
                scopes=(REQUIRED_CHATGPT_SCOPE,),
                available_models=("eligible-slug-1",),
                model="eligible-slug-1",
                expires_at=time.time() - 120,
            ),
            secret_payload={
                "access_token": "expired_tok_111",
                "refresh_token": "old_refresh_111",
                "client_id": "oaiapp_exp1",
                "scope": f"openid {REQUIRED_CHATGPT_SCOPE}",
            },
            select=True,
        )
        preview = prepare_consent_preview(
            self.library,
            self.lecture_id,
            {},
            account_id=acct_id,
            provider="chatgpt_plan",
            model="eligible-slug-1",
        )
        outcome: dict = {}
        with _MockServer(RefreshAndInferHandler) as mock:
            def worker():
                try:
                    outcome["saved"] = run_mapping(
                        self.library,
                        vault,
                        self.lecture_id,
                        account_id=acct_id,
                        redaction_options={},
                        approved_sha256=preview.sha256,
                        expected_provider="chatgpt_plan",
                        expected_model="eligible-slug-1",
                        sharing_confirmed=True,
                        chatgpt_config=ChatGPTAuthConfig(auth_base=mock.base, api_base=mock.base),
                    )
                except Exception as exc:
                    outcome["error"] = exc

            thread = Thread(target=worker, daemon=True)
            thread.start()
            thread.join(timeout=5.0)
            self.assertFalse(thread.is_alive(), "run_mapping deadlocked while refreshing expired token")
        self.assertNotIn("error", outcome)
        self.assertEqual(outcome["saved"]["verified_count"], 1)
        self.assertEqual(seen["refresh_forms"][0]["refresh_token"], "old_refresh_111")
        self.assertEqual(seen["infer_auth"], "Bearer rotated_access_tok_999")
        self.assertEqual(vault.get_secret(acct_id)["refresh_token"], "rotated_refresh_tok_999")
        vault.disconnect(acct_id)
        self.assertIsNone(vault.get_account(acct_id))

    def test_responses_sse_error_recovery_single_attempt_and_token_scrub(self):
        expected_json = json.dumps(self._valid_concepts_payload())
        token = "mock_secret_echo_token_919191"
        mode = {"kind": "completed", "requests": []}

        class ApiHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                mode["requests"].append(
                    {"path": self.path, "auth": self.headers.get("Authorization"), "body": body}
                )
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
                        f"event: response.incomplete\n"
                        f"data: {json.dumps({'type': 'response.incomplete'})}\n\n"
                    ).encode("utf-8")
                elif k == "midstream_limit":
                    raw = (
                        f"event: response.failed\n"
                        f"data: {json.dumps({'type': 'response.failed', 'response': {'error': {'code': 'subscription_sharing_usage_limit_exceeded'}}})}\n\n"
                    ).encode("utf-8")
                elif k == "echo_secret":
                    raw = (
                        f"event: response.failed\n"
                        f"data: {json.dumps({'type': 'response.failed', 'response': {'error': {'message': f'bad Bearer {token} raw {token}'}}})}\n\n"
                    ).encode("utf-8")
                else:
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

        vault = AccountVault(self.root / "vault", store=MemoryStore())
        acct_id = "chatgpt:sub-sse:cli-s"
        vault.upsert_account(
            AccountMeta(
                id=acct_id,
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
        preview = prepare_consent_preview(
            self.library,
            self.lecture_id,
            {},
            account_id=acct_id,
            provider="chatgpt_plan",
            model="eligible-slug-1",
        )
        with _MockServer(ApiHandler) as mock:
            cfg = ChatGPTAuthConfig(auth_base=mock.base, api_base=mock.base)
            saved = run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id=acct_id,
                redaction_options={},
                approved_sha256=preview.sha256,
                expected_provider="chatgpt_plan",
                expected_model="eligible-slug-1",
                sharing_confirmed=True,
                chatgpt_config=cfg,
            )
            self.assertEqual(saved["verified_count"], 1)

            before_map = self.library.concept_map(self.lecture_id)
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
                            account_id=acct_id,
                            redaction_options={},
                            approved_sha256=preview.sha256,
                            expected_provider="chatgpt_plan",
                            expected_model="eligible-slug-1",
                            sharing_confirmed=True,
                            chatgpt_config=cfg,
                        )
                    self.assertEqual(len(mode["requests"]), 1)
                    self.assertEqual(self.library.concept_map(self.lecture_id), before_map)

            mode["kind"] = "echo_secret"
            with self.assertRaises(ProviderError) as err:
                run_mapping(
                    self.library,
                    vault,
                    self.lecture_id,
                    account_id=acct_id,
                    redaction_options={},
                    approved_sha256=preview.sha256,
                    expected_provider="chatgpt_plan",
                    expected_model="eligible-slug-1",
                    sharing_confirmed=True,
                    chatgpt_config=cfg,
                )
            self.assertNotIn(token, str(err.exception))
            self.assertNotIn(token, json.dumps(vault.public_state()))
            self.assertIn("[redacted]", vault.selected_account().last_error)

            mode["kind"] = "completed"
            run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id=acct_id,
                redaction_options={},
                approved_sha256=preview.sha256,
                expected_provider="chatgpt_plan",
                expected_model="eligible-slug-1",
                sharing_confirmed=True,
                chatgpt_config=cfg,
            )
            self.assertEqual(vault.selected_account().status, "connected")
            self.assertEqual(vault.selected_account().last_error, "")

    def test_redaction_covers_qa_pairs_contiguous_phones_and_independent_toggles(self):
        cleaned, counts = redact_text(
            "Student 1: Question about slides.\nQ: What about freight?\nA: It fell in some regions.\nNormal lecture line.",
            RedactionOptions(redact_qa=True),
        )
        self.assertEqual(cleaned, "[Q&A redacted]\n[Q&A redacted]\n[Q&A redacted]\nNormal lecture line.")
        self.assertEqual(counts["qa"], 3)

        cleaned, counts = redact_text(
            "See https://example.edu/notes/42 for context.",
            RedactionOptions(redact_qa=False, redact_emails=False, redact_phones=False, redact_urls=True, redact_ids=False),
        )
        self.assertNotIn("https://example.edu/notes/42", cleaned)
        self.assertEqual(counts["urls"], 1)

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

        cleaned, counts = redact_text(
            "Call +14155550123 or +91 98765 43210; year 2026 has 10000 rows.",
            RedactionOptions(redact_qa=False, redact_emails=False, redact_phones=True, redact_urls=False, redact_ids=False),
        )
        self.assertNotIn("+14155550123", cleaned)
        self.assertNotIn("98765 43210", cleaned)
        self.assertIn("2026", cleaned)
        self.assertIn("10000", cleaned)
        self.assertEqual(counts["phones"], 2)

        cleaned, counts = redact_text(
            "Write to asha@example.edu today.",
            RedactionOptions(redact_qa=False, redact_emails=True, redact_phones=False, redact_urls=False, redact_ids=False),
        )
        self.assertNotIn("asha@example.edu", cleaned)
        self.assertEqual(counts["emails"], 1)

        cleaned, counts = redact_text(
            "The identity proof checks Student ID: STU-9981.",
            RedactionOptions(redact_qa=False, redact_emails=False, redact_phones=False, redact_urls=False, redact_ids=True),
        )
        self.assertIn("identity", cleaned)
        self.assertNotIn("STU-9981", cleaned)
        self.assertEqual(counts["ids"], 1)

        self.assertEqual(format_clock(4.8843125), "00:04.8843125")

        overlap = "See https://example.edu/asha@example.edu/private and Phone: 9876543210 and Phone: +9198765 43210."
        cleaned_all, counts_all = redact_text(overlap, RedactionOptions())
        self.assertNotIn("example.edu", cleaned_all)
        self.assertNotIn("private", cleaned_all)
        self.assertNotIn("9876543210", cleaned_all)
        self.assertNotIn("43210", cleaned_all)
        self.assertEqual(counts_all["urls"], 1)
        self.assertEqual(counts_all["phones"], 2)

        cleaned_phone, counts_phone = redact_text(
            "Phone: +9198765 43210",
            RedactionOptions(redact_qa=False, redact_emails=False, redact_phones=True, redact_urls=False, redact_ids=False),
        )
        self.assertEqual(cleaned_phone, "[phone redacted]")
        self.assertEqual(counts_phone["phones"], 1)

    def test_consent_binds_destination_and_sharing_confirmation(self):
        vault = AccountVault(self.root / "vault", store=MemoryStore())
        preview_offline = prepare_consent_preview(
            self.library, self.lecture_id, {}, account_id="offline", provider="offline"
        )
        preview_other_text = prepare_consent_preview(
            self.library, self.lecture_id, {"custom_terms": "railways"}, account_id="offline", provider="offline"
        )
        self.assertNotEqual(preview_offline.sha256, preview_other_text.sha256)

        with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
            run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id="offline",
                redaction_options={},
                approved_sha256=preview_other_text.sha256,
                expected_provider="offline",
            )

        with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
            run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id="offline",
                redaction_options={},
                approved_sha256=preview_offline.sha256,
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
        preview_pack = prepare_consent_preview(
            self.library, self.lecture_id, {}, account_id="prompt_pack", provider="prompt_pack"
        )
        with self.assertRaisesRegex(ValueError, "permission to share"):
            run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id="prompt_pack",
                redaction_options={},
                approved_sha256=preview_pack.sha256,
                expected_provider="prompt_pack",
                sharing_confirmed=False,
            )

    def test_pkce_generator_oauth_contract_rs256_es256_models_refresh_and_revoke(self):
        with patch("lecture_atlas.providers.secrets.token_bytes", return_value=_RFC7636_ENTROPY):
            verifier, challenge = make_pkce_pair()
        self.assertEqual(verifier, "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk")
        self.assertEqual(challenge, "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM")

        rsa_priv, rsa_jwk = _generate_rsa_jwk()
        ec_priv, ec_jwk = _generate_ec_jwk()
        jwks = {"keys": [rsa_jwk, ec_jwk]}
        seen: dict = {"token_forms": [], "revoked": [], "model_auth": None, "redirect_target_hits": 0}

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
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/redirect-target")
                    self.end_headers()
                elif self.path == "/redirect-target":
                    seen["redirect_target_hits"] += 1
                    self._json({"unexpected": True})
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
                                "expires_in": None,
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
            with self.assertRaisesRegex(ProviderError, "redirect"):
                client._get_json(f"{mock.base}/redirect-test")
            self.assertEqual(seen["redirect_target_hits"], 0)

            no_proxy = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            cb_bad, bad_uri, bad_res = _start_loopback_callback("expected-state")
            try:
                with self.assertRaises(urllib.error.HTTPError) as err:
                    no_proxy.open(f"{bad_uri}?state=wrong-state&code=c1&client_id=oaiapp_1")
                self.assertEqual(err.exception.code, 400)
                err.exception.close()
                with self.assertRaisesRegex(ProviderError, "state mismatch"):
                    client.wait_for_callback(bad_res, timeout=1.0)
            finally:
                cb_bad.shutdown()
                cb_bad.server_close()

            cb_noid, noid_uri, noid_res = _start_loopback_callback("s2")
            try:
                with no_proxy.open(f"{noid_uri}?state=s2&code=c2") as resp:
                    self.assertEqual(resp.status, 200)
                with self.assertRaisesRegex(ProviderError, "issued client_id"):
                    client.wait_for_callback(noid_res, timeout=1.0)
            finally:
                cb_noid.shutdown()
                cb_noid.server_close()

            cb_ok, redirect_uri, cb_res = _start_loopback_callback("good-state")
            try:
                auth_url = client.build_authorize_url(
                    redirect_uri=redirect_uri,
                    ext_agent_host_id="la-host-1",
                    state="good-state",
                    nonce="nonce-1",
                    code_challenge=challenge,
                )
                qs = parse_qs(urlsplit(auth_url).query)
                self.assertEqual(urlsplit(auth_url).path, "/api/accounts/authorize")
                self.assertEqual(qs["response_type"], ["code"])
                self.assertEqual(qs["redirect_uri"], [redirect_uri])
                self.assertEqual(REQUIRED_CHATGPT_SCOPE, "chatgpt.tokens.use.direct")
                self.assertEqual(qs["scope"], ["openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"])
                self.assertEqual(qs["state"], ["good-state"])
                self.assertEqual(qs["nonce"], ["nonce-1"])
                self.assertEqual(qs["code_challenge_method"], ["S256"])
                self.assertEqual(qs["code_challenge"], [challenge])
                self.assertEqual(qs["resource"], [f"{mock.base}/v1"])
                self.assertEqual(qs["ext_agent_host_id"], ["la-host-1"])
                self.assertEqual(qs["client_id"], ["dynamic_agent_client"])
                self.assertEqual(qs["agent_name_hint"], ["Lecture Atlas"])

                with no_proxy.open(f"{redirect_uri}?state=good-state&code=code-1&client_id=oaiapp_issued9") as resp:
                    self.assertEqual(resp.status, 200)
                with self.assertRaises(urllib.error.HTTPError) as err:
                    no_proxy.open(f"{redirect_uri}?state=good-state&code=code-dup&client_id=oaiapp_issued9")
                self.assertEqual(err.exception.code, 409)
                err.exception.close()

                code, issued_id, resource = client.wait_for_callback(cb_res, timeout=1.0)
                claims = {
                    "iss": mock.base,
                    "aud": "oaiapp_issued9",
                    "sub": "user-42",
                    "email": "learner@example.edu",
                    "exp": time.time() + 300,
                    "nonce": "nonce-1",
                }
                seen["grant_scope"] = "openid profile email"
                seen["next_id_token"] = _sign_jwt(rsa_priv, claims, kid="rsa-key-1", alg="RS256")
                with self.assertRaisesRegex(ProviderError, REQUIRED_CHATGPT_SCOPE):
                    client.exchange_code(
                        client_id=issued_id, code=code, redirect_uri=redirect_uri,
                        code_verifier=verifier, resource=resource, expected_nonce="nonce-1",
                    )

                seen["grant_scope"] = f"openid profile email {REQUIRED_CHATGPT_SCOPE}"
                seen["next_id_token"] = _sign_jwt(rsa_priv, claims, kid="rsa-key-1", alg="none")
                with self.assertRaisesRegex(ProviderError, "unsigned"):
                    client.exchange_code(
                        client_id=issued_id, code=code, redirect_uri=redirect_uri,
                        code_verifier=verifier, resource=resource, expected_nonce="nonce-1",
                    )

                seen["next_id_token"] = _sign_jwt(ec_priv, {**claims, "nonce": "wrong"}, kid="ec-key-1", alg="ES256")
                with self.assertRaisesRegex(ProviderError, "nonce mismatch"):
                    client.exchange_code(
                        client_id=issued_id, code=code, redirect_uri=redirect_uri,
                        code_verifier=verifier, resource=resource, expected_nonce="nonce-1",
                    )

                seen["next_id_token"] = _sign_jwt(ec_priv, claims, kid="ec-key-1", alg="ES256")
                secret_rec, identity = client.exchange_code(
                    client_id=issued_id, code=code, redirect_uri=redirect_uri,
                    code_verifier=verifier, resource=resource, expected_nonce="nonce-1",
                )
                self.assertEqual(identity["sub"], "user-42")
                self.assertEqual(
                    seen["token_forms"][-1],
                    {
                        "grant_type": "authorization_code",
                        "client_id": "oaiapp_issued9",
                        "code": "code-1",
                        "redirect_uri": redirect_uri,
                        "code_verifier": verifier,
                        "resource": f"{mock.base}/v1",
                    },
                )

                returning_url = client.build_authorize_url(
                    redirect_uri=redirect_uri,
                    ext_agent_host_id="la-host-1",
                    state="ret-state",
                    nonce="ret-nonce",
                    code_challenge=challenge,
                    existing_client_id="oaiapp_issued9",
                    id_token_hint=seen["next_id_token"],
                )
                rqs = parse_qs(urlsplit(returning_url).query)
                self.assertEqual(urlsplit(returning_url).path, "/api/accounts/authorize")
                self.assertEqual(rqs["response_type"], ["code"])
                self.assertEqual(rqs["redirect_uri"], [redirect_uri])
                self.assertEqual(rqs["scope"], ["openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"])
                self.assertEqual(rqs["state"], ["ret-state"])
                self.assertEqual(rqs["nonce"], ["ret-nonce"])
                self.assertEqual(rqs["code_challenge_method"], ["S256"])
                self.assertEqual(rqs["code_challenge"], [challenge])
                self.assertEqual(rqs["resource"], [f"{mock.base}/v1"])
                self.assertEqual(rqs["ext_agent_host_id"], ["la-host-1"])
                self.assertEqual(rqs["client_id"], ["oaiapp_issued9"])
                self.assertNotIn("agent_name_hint", rqs)
                self.assertEqual(rqs["id_token_hint"], [seen["next_id_token"]])

                tampered = seen["next_id_token"][:-2] + ("AA" if not seen["next_id_token"].endswith("AA") else "BB")
                seen["next_id_token"] = tampered
                with self.assertRaisesRegex(ProviderError, "signature verification failed"):
                    client.exchange_code(
                        client_id=issued_id, code=code, redirect_uri=redirect_uri,
                        code_verifier=verifier, resource=resource, expected_nonce="nonce-1",
                    )

                models = client.fetch_models(secret_rec["access_token"])
                self.assertEqual(models, ("gpt-eligible-first", "gpt-eligible-second"))
                self.assertEqual(seen["model_auth"], "Bearer mock_plan_token_111")

                refreshed, new_exp, new_scopes = client.refresh_tokens(
                    client_id="oaiapp_issued9", refresh_token="r0", resource=resource
                )
                self.assertEqual(
                    seen["token_forms"][-1],
                    {
                        "grant_type": "refresh_token",
                        "client_id": "oaiapp_issued9",
                        "refresh_token": "r0",
                        "resource": f"{mock.base}/v1",
                    },
                )
                self.assertEqual(refreshed["refresh_token"], "mock_refresh_rot_222")
                self.assertGreater(new_exp, time.time())
                self.assertIn(REQUIRED_CHATGPT_SCOPE, new_scopes)

                ok, msg = client.revoke_refresh_token(client_id="oaiapp_issued9", refresh_token="r1")
                self.assertTrue(ok)
                self.assertEqual(seen["revoked"][-1]["token"], "r1")
                self.assertEqual(seen["revoked"][-1]["token_type_hint"], "refresh_token")
                self.assertEqual(seen["revoked"][-1]["client_id"], "oaiapp_issued9")
                seen["revoke_status"] = 500
                ok, msg = client.revoke_refresh_token(client_id=issued_id, refresh_token="r2")
                self.assertFalse(ok)
                self.assertIn("locally only", msg.lower())
            finally:
                cb_ok.shutdown()
                cb_ok.server_close()

    def test_glib_dispatch_covers_import_file_and_map_events(self):
        from lecture_atlas.__main__ import Desktop, ImportJob
        from gi.repository import GLib

        fake = object.__new__(Desktop)
        fake.library = self.library
        fake.view = _FakeView()
        fake.job = ImportJob()
        fake.import_thread = None

        bad_path = self.root / "missing.txt"
        fake.import_file(
            bad_path,
            {"course": "HIST 204", "title": "Missing", "day": "2026-10-14"},
            fake.job,
        )
        ctx = GLib.MainContext.default()
        while ctx.pending():
            ctx.iteration(False)
        self.assertIsNone(fake.job)
        self.assertTrue(any('"event": "import_error"' in s for s in fake.view.scripts))

        good_path = self.root / "good.txt"
        good_path.write_text("Chronological note line.")
        fake.library = self.library
        fake.job = ImportJob()
        fake.import_file(
            good_path,
            {"course": "HIST 204", "title": "Good", "day": "2026-10-14"},
            fake.job,
        )
        while ctx.pending():
            ctx.iteration(False)
        self.assertIsNone(fake.job)
        self.assertTrue(any('"event": "imported"' in s for s in fake.view.scripts))

        fake.job = ImportJob()
        with patch.object(self.library, "import_file", side_effect=OSError("disk full")):
            fake.import_file(
                good_path,
                {"course": "HIST 204", "title": "IOFail", "day": "2026-10-14"},
                fake.job,
            )
        while ctx.pending():
            ctx.iteration(False)
        self.assertIsNone(fake.job)
        self.assertTrue(any("Cannot import this file" in s for s in fake.view.scripts))

        fake._idle_notify("mapped", {"verified_count": 1}, lecture=1, request_id=7)
        fake._idle_notify("prompt_pack_ready", {"prompt_text": "p", "pack_id": "abc"}, lecture=2, request_id=8)
        fake._idle_notify("map_error", "stopped", lecture=3, request_id=9)
        while ctx.pending():
            ctx.iteration(False)
        self.assertTrue(any('"event": "mapped"' in s and '"lecture": 1' in s and '"request_id": 7' in s for s in fake.view.scripts))
        self.assertTrue(any('"event": "prompt_pack_ready"' in s and '"lecture": 2' in s and '"request_id": 8' in s for s in fake.view.scripts))
        self.assertTrue(any('"event": "map_error"' in s and '"lecture": 3' in s and '"request_id": 9' in s for s in fake.view.scripts))

    def test_concurrent_session_lock_and_picker_write_do_not_deadlock(self):
        from threading import Event

        vault = AccountVault(self.root / "conc-vault", store=MemoryStore())
        acct_id = "chatgpt:sub-c:oaiapp_conc"
        vault.upsert_account(
            AccountMeta(
                id=acct_id,
                provider="chatgpt_plan",
                label="Concurrent ChatGPT",
                status="connected",
                billing_note=provider_info("chatgpt_plan")["billing_note"],
                scopes=(REQUIRED_CHATGPT_SCOPE,),
                available_models=("m1", "m2"),
                model="m1",
            ),
            secret_payload={"access_token": "tok_c", "refresh_token": "ref_c"},
            select=True,
        )
        import fcntl
        from threading import Event, current_thread

        real_flock = fcntl.flock
        entered = Event()
        picker_flock = Event()
        release = Event()
        errors: list[Exception] = []
        picker_thread_ref: dict = {}

        def traced_flock(fd, op):
            if current_thread() is picker_thread_ref.get("thread") and op == fcntl.LOCK_EX:
                picker_flock.set()
            return real_flock(fd, op)

        def session_worker():
            try:
                with vault.session_lock(acct_id):
                    entered.set()
                    if not release.wait(timeout=2.0):
                        raise TimeoutError("release event timed out")
                    vault.update_secret(acct_id, {"access_token": "tok_c2", "refresh_token": "ref_c2"})
            except Exception as exc:
                errors.append(exc)

        def picker_worker():
            try:
                if not entered.wait(timeout=2.0):
                    raise TimeoutError("entered event timed out")
                vault.update_model(acct_id, "m2")
                vault.select(acct_id)
            except Exception as exc:
                errors.append(exc)

        t1 = Thread(target=session_worker, daemon=True)
        t2 = Thread(target=picker_worker, daemon=True)
        picker_thread_ref["thread"] = t2
        with patch("lecture_atlas.vault.fcntl.flock", side_effect=traced_flock):
            t1.start()
            t2.start()
            self.assertTrue(picker_flock.wait(timeout=2.0), "picker worker did not attempt exclusive flock")
            release.set()
            t1.join(timeout=5.0)
            t2.join(timeout=5.0)
        self.assertFalse(t1.is_alive(), "session_worker deadlocked")
        self.assertFalse(t2.is_alive(), "picker_worker deadlocked")
        self.assertEqual(errors, [])
        self.assertEqual(vault.get_account(acct_id).model, "m2")
        self.assertEqual(vault.get_secret(acct_id)["access_token"], "tok_c2")

    def test_loopback_local_model_succeeds_and_refuses_redirects_and_remote_urls(self):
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
        state = {"redirect": False, "hits": [], "bodies": []}

        class LocalHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                state["hits"].append(self.path)
                state["bodies"].append(json.loads(self.rfile.read(length).decode("utf-8")))
                if state["redirect"]:
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/target")
                    self.end_headers()
                    return
                raw = json.dumps({"choices": [{"message": {"content": json.dumps(expected)}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        preview = prepare_consent_preview(self.library, self.lecture_id, {})
        with _MockServer(LocalHandler) as mock:
            result = LocalModelClient().map_text(f"{mock.base}/v1", "test-llm", preview)
            self.assertEqual(result["concepts"][0]["title"], "Freight costs")
            self.assertEqual(state["bodies"][0]["messages"][0]["content"], preview.outgoing_text)

            state["redirect"] = True
            state["hits"].clear()
            with self.assertRaisesRegex(ProviderError, "redirect"):
                LocalModelClient().map_text(f"{mock.base}/v1", "test-llm", preview)
            self.assertEqual(state["hits"], ["/v1/chat/completions"])

    def test_prompt_pack_and_offline_preserve_map_and_use_zero_sockets(self):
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
        preview = prepare_consent_preview(
            self.library, self.lecture_id, {}, account_id="prompt_pack", provider="prompt_pack"
        )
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

            before_pack = self.library.concept_map(self.lecture_id)
            for bad in (
                "not json",
                "[" * 2000 + "]" * 2000,
                json.dumps({"concepts": []}),
                json.dumps({"concepts": [{"title": "Empty", "spans": []}]}),
                json.dumps({"concepts": [{"title": "Unknown", "spans": [{"passage_id": 99999, "quote": "fake"}]}]}),
                json.dumps({"concepts": [{"title": "Invented", "spans": [{"passage_id": self.passages[1]["id"], "quote": "never said"}]}]}),
            ):
                with self.subTest(bad=bad[:25]), self.assertRaises((ProviderError, ValueError)):
                    import_prompt_pack(self.library, self.lecture_id, bad)
            self.assertEqual(self.library.concept_map(self.lecture_id), before_pack)

            off_preview = prepare_consent_preview(
                self.library, self.lecture_id, {}, account_id="offline", provider="offline"
            )
            offline_saved = run_mapping(
                self.library,
                vault,
                self.lecture_id,
                account_id="offline",
                redaction_options={},
                approved_sha256=off_preview.sha256,
                expected_provider="offline",
            )
            self.assertEqual(offline_saved["provider"], "offline")
            self.assertEqual(offline_saved["verified_count"], len(self.passages))
            self.assertEqual(offline_saved["flagged_count"], 0)
            self.assertEqual(
                [n["spans"][0]["passage_id"] for n in offline_saved["nodes"]],
                [p["id"] for p in self.passages],
            )
            self.assertEqual(offline_saved["nodes"][2]["kind"], "gap")

    def test_source_link_validator_flags_income_gap_unanchored_qual_and_huge_ints(self):
        note_path = self.root / "income.txt"
        note_path.write_text("The income gap widened during the decade.\n")
        lid = self.library.import_file(note_path, "HIST 204", "Income", "2026-10-21", None)
        income_passages = self.library.passages(lid)
        bad_gap = {
            "concepts": [
                {
                    "title": "Income gap",
                    "kind": "gap",
                    "spans": [{"passage_id": income_passages[0]["id"], "quote": "income gap"}],
                    "gaps": [{"passage_id": income_passages[0]["id"], "note": "not a missing material cue"}],
                }
            ]
        }
        flagged = validate_concept_map(bad_gap, income_passages, None)
        self.assertEqual(flagged["flagged_count"], 1)
        issues = " ".join(flagged["nodes"][0]["issues"])
        self.assertIn("no supported gap passage", issues)
        self.assertIn("no gap tag or missing-material cue", issues)

        seconds = self.library.get_lecture(self.lecture_id)["seconds"]
        unanchored = {
            "concepts": [
                {
                    "title": "Unanchored qual",
                    "kind": "claim",
                    "spans": [{"passage_id": self.passages[1]["id"], "start": 0, "end": 10**400, "quote": "bad"}],
                    "qualifications": [
                        {
                            "passage_id": self.passages[3]["id"],
                            "start": self.passages[3]["start"],
                            "end": self.passages[3]["end"],
                            "quote": self.passages[3]["text"],
                        }
                    ],
                }
            ]
        }
        res = validate_concept_map(unanchored, self.passages, seconds)
        self.assertFalse(res["nodes"][0]["qualifications"][0]["verified"])
        self.assertIn("no verified source passage to qualify", " ".join(res["nodes"][0]["issues"]))

        finite_oob = {
            "concepts": [
                {
                    "title": "Out of range",
                    "spans": [
                        {
                            "passage_id": self.passages[1]["id"],
                            "start": self.passages[1]["start"],
                            "end": self.passages[1]["end"] + 0.1,
                            "quote": "railways lowered freight costs",
                        }
                    ],
                }
            ]
        }
        self.assertIn("outside passage", " ".join(validate_concept_map(finite_oob, self.passages, seconds)["nodes"][0]["issues"]))

        missing_quote = {
            "concepts": [
                {
                    "title": "Missing quote",
                    "spans": [{"passage_id": self.passages[1]["id"], "start": self.passages[1]["start"], "end": self.passages[1]["end"], "quote": ""}],
                }
            ]
        }
        self.assertIn("missing a verbatim quote", " ".join(validate_concept_map(missing_quote, self.passages, seconds)["nodes"][0]["issues"]))

        earlier_qual = {
            "concepts": [
                {
                    "title": "Inverted qual",
                    "spans": [{"passage_id": self.passages[2]["id"], "start": self.passages[2]["start"], "end": self.passages[2]["end"], "quote": self.passages[2]["text"]}],
                    "qualifications": [{"passage_id": self.passages[0]["id"], "start": self.passages[0]["start"], "end": self.passages[0]["end"], "quote": self.passages[0]["text"]}],
                }
            ]
        }
        self.assertIn("before the concept's source passage", " ".join(validate_concept_map(earlier_qual, self.passages, seconds)["nodes"][0]["issues"]))

        self_link = {
            "concepts": [
                {
                    "title": "Self link",
                    "spans": [{"passage_id": self.passages[1]["id"], "start": self.passages[1]["start"], "end": self.passages[1]["end"], "quote": self.passages[1]["text"]}],
                    "qualifications": [{"passage_id": self.passages[1]["id"], "start": self.passages[1]["start"], "end": self.passages[1]["end"], "quote": self.passages[1]["text"]}],
                }
            ]
        }
        self.assertIn("later occurrence", " ".join(validate_concept_map(self_link, self.passages, seconds)["nodes"][0]["issues"]))

    def test_oauth_token_error_classification_is_bounded_and_distinguishes_refresh(self):
        """LEA-18: allowlisted RFC 6749 codes map to fixed messages without leaking bodies or secrets."""
        import io
        from unittest.mock import patch
        from urllib.request import HTTPSHandler
        from urllib.response import addinfourl

        secret_desc = "SECRET_DESCRIPTION_LEAK_TOKEN_987654321"
        secret_refresh = "refresh_secret_value_123456789"
        client = ChatGPTPlanClient(ChatGPTAuthConfig(auth_base="https://auth.openai.com"))

        def make_http_response(req, status, payload: bytes, content_type: str = "application/json"):
            reply = addinfourl(io.BytesIO(payload), {"Content-Type": content_type}, req.full_url, status)
            reply.msg = "Bad Request"
            return reply

        cases = (
            "invalid_request",
            "invalid_client",
            "invalid_grant",
            "unauthorized_client",
            "unsupported_grant_type",
            "invalid_scope",
        )
        exchange_messages = set()
        for code in cases:
            body = json.dumps(
                {
                    "error": code,
                    "error_description": secret_desc,
                    "error_uri": "https://example.invalid/leak?token=abc",
                }
            ).encode("utf-8")
            with patch.object(HTTPSHandler, "https_open", lambda _h, req, b=body: make_http_response(req, 400, b)):
                with self.assertRaises(ProviderError) as ex:
                    client.exchange_code(
                        client_id="oaiapp_test",
                        code="code-1",
                        redirect_uri="http://127.0.0.1:12345/callback",
                        code_verifier="v" * 43,
                        resource="https://api.openai.com/v1",
                        expected_nonce="n1",
                        jwks={"keys": []},
                    )
            msg = str(ex.exception)
            self.assertEqual(ex.exception.status, 400)
            self.assertEqual(ex.exception.error_code, code)
            self.assertIn(f"OAuth token exchange failed: {code} (HTTP 400).", msg)
            self.assertNotIn(secret_desc, msg)
            self.assertNotIn("example.invalid", msg)
            exchange_messages.add(msg)

            with patch.object(HTTPSHandler, "https_open", lambda _h, req, b=body: make_http_response(req, 400, b)):
                with self.assertRaises(ProviderError) as rf:
                    client.refresh_tokens(
                        client_id="oaiapp_test",
                        refresh_token=secret_refresh,
                        resource="https://api.openai.com/v1",
                    )
            rf_msg = str(rf.exception)
            self.assertEqual(rf.exception.status, 400)
            self.assertEqual(rf.exception.error_code, code)
            self.assertIn(f"OAuth token refresh failed: {code} (HTTP 400).", rf_msg)
            self.assertNotIn(secret_desc, rf_msg)
            self.assertNotIn(secret_refresh, rf_msg)
            self.assertNotEqual(rf_msg, msg)

        self.assertEqual(len(exchange_messages), len(cases))

        fallback_cases = (
            (json.dumps({"error": "unknown_code", "error_description": secret_desc}).encode("utf-8"), "application/json"),
            (json.dumps({"error": "INVALID_GRANT", "error_description": secret_desc}).encode("utf-8"), "application/json"),
            (b'{"error": "invalid_grant", "error_description": "' + b"x" * 5000 + b'"}', "application/json"),
            (b"<html>invalid_grant " + secret_desc.encode("utf-8") + b"</html>", "text/html"),
            (b"{not valid json " + secret_desc.encode("utf-8"), "application/json"),
            (json.dumps(["invalid_grant"]).encode("utf-8"), "application/json"),
            (json.dumps({"error": 123}).encode("utf-8"), "application/json"),
        )
        for payload, ctype in fallback_cases:
            with patch.object(
                HTTPSHandler,
                "https_open",
                lambda _h, req, b=payload, c=ctype: make_http_response(req, 400, b, c),
            ):
                with self.assertRaises(ProviderError) as ex:
                    client.exchange_code(
                        client_id="oaiapp_test",
                        code="code-1",
                        redirect_uri="http://127.0.0.1:12345/callback",
                        code_verifier="v" * 43,
                        resource="https://api.openai.com/v1",
                        expected_nonce="n1",
                        jwks={"keys": []},
                    )
            self.assertEqual(str(ex.exception), "OAuth token exchange failed (HTTP 400).")
            self.assertIsNone(ex.exception.error_code)

            with patch.object(
                HTTPSHandler,
                "https_open",
                lambda _h, req, b=payload, c=ctype: make_http_response(req, 400, b, c),
            ):
                with self.assertRaises(ProviderError) as rf:
                    client.refresh_tokens(
                        client_id="oaiapp_test",
                        refresh_token=secret_refresh,
                        resource="https://api.openai.com/v1",
                    )
            self.assertEqual(str(rf.exception), "OAuth token refresh failed (HTTP 400).")
            self.assertIsNone(rf.exception.error_code)

    def test_invalid_grant_retains_isolated_pending_registration_for_fresh_retry(self):
        """LEA-18: invalid_grant keeps only issued client_id outside verified accounts and replays no code."""
        import io
        import stat
        from concurrent.futures import ThreadPoolExecutor
        from http.client import HTTPConnection
        from unittest.mock import patch
        from urllib.parse import parse_qs, urlencode, urlsplit
        from urllib.request import HTTPSHandler
        from urllib.response import addinfourl

        from lecture_atlas.__main__ import Desktop

        ec_priv, ec_jwk = _generate_ec_jwk()
        issued = "oaiapp_pending_retry_123"
        issuer = "https://auth.openai.com"
        resource = "https://api.openai.com/v1"
        scopes = f"openid profile email offline_access resource.invoke {REQUIRED_CHATGPT_SCOPE}"

        vault_dir = self.root / "retry_vault"
        vault = AccountVault(vault_dir, store=MemoryStore())
        seen_auth = []
        seen_codes = []
        step = {"mode": "invalid_grant", "code": "code-first-1"}
        events = []

        def browser(url):
            parsed = urlsplit(url)
            qs = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=True).items()}
            seen_auth.append(qs)
            cb = urlsplit(qs["redirect_uri"])
            query = {"state": qs["state"], "scope": scopes, "code": step["code"]}
            if step["mode"] not in ("reconnect_invalid_grant",):
                query["client_id"] = issued
            conn = HTTPConnection(cb.hostname, cb.port, timeout=3)
            try:
                conn.request("GET", cb.path + "?" + urlencode(query))
                conn.getresponse().read()
            finally:
                conn.close()
            return True

        def https(_handler, req):
            def make_reply(status, obj):
                reply = addinfourl(io.BytesIO(json.dumps(obj).encode("utf-8")), {"Content-Type": "application/json"}, req.full_url, status)
                reply.msg = "OK" if status == 200 else "Bad Request"
                return reply

            qs = seen_auth[-1]
            if req.full_url == issuer + "/api/accounts/oauth/token":
                form = {k: v[0] for k, v in parse_qs(req.data.decode("ascii"), keep_blank_values=True).items()}
                seen_codes.append(form["code"])
                if step["mode"] in ("invalid_grant", "invalid_grant_again", "reconnect_invalid_grant"):
                    return make_reply(400, {"error": "invalid_grant", "error_description": "LEAK_ME_NOT"})
                if step["mode"] == "invalid_client":
                    return make_reply(400, {"error": "invalid_client", "error_description": "LEAK_ME_NOT"})
                id_token = _sign_jwt(
                    ec_priv,
                    {"iss": issuer, "aud": issued, "nonce": qs["nonce"], "sub": "user-retry", "exp": time.time() + 180},
                    kid=ec_jwk["kid"],
                    alg="ES256",
                )
                return make_reply(200, {"id_token": id_token, "access_token": "tok_retry_ok", "scope": scopes, "expires_in": 3600})
            if req.full_url == issuer + "/.well-known/openid-configuration":
                return make_reply(200, {"jwks_uri": issuer + "/.well-known/jwks.json"})
            if req.full_url == issuer + "/.well-known/jwks.json":
                return make_reply(200, {"keys": [ec_jwk]})
            return make_reply(200, {"models": [{"slug": "model-a", "visibility": "list"}]})

        with ThreadPoolExecutor(1) as pool, patch("webbrowser.open", browser), patch.object(HTTPSHandler, "https_open", https):
            desktop = object.__new__(Desktop)
            desktop.vault = vault
            desktop._account_executor = pool
            desktop._disconnect_epochs = {}
            desktop.selection_epoch = 0
            desktop._closing = False
            desktop._signin_lock = __import__("threading").Lock()
            desktop._signin_seq = 0
            desktop._pending_signin = None
            desktop._clipboard_owner = None
            desktop._sync_notify_clear = lambda *a, **k: True
            desktop._idle_notify_accounts = lambda: None
            desktop._idle_notify = lambda event, msg=None, **details: events.append((event, msg)) if event in ("account_error", "account_notice") else None

            # 1) Initial sign-in fails with invalid_grant: isolate pending client_id outside verified accounts.
            desktop.login_busy = True
            desktop._handle_connect_chatgpt(0, None)
            self.assertEqual(seen_auth[-1]["client_id"], "dynamic_agent_client")
            self.assertEqual(seen_auth[-1]["agent_name_hint"], "Lecture Atlas")
            self.assertEqual(vault.list_accounts(), [])
            self.assertEqual(vault.public_state()["accounts"], [])
            self.assertTrue(vault.pending_registration_path.exists())
            self.assertEqual(stat.S_IMODE(vault.pending_registration_path.stat().st_mode), 0o600)
            pending_data = json.loads(vault.pending_registration_path.read_text(encoding="utf-8"))
            self.assertEqual(set(pending_data.keys()), {"client_id", "host_id"})
            self.assertEqual(pending_data["client_id"], issued)
            self.assertIn("invalid_grant", events[0][1])
            self.assertNotIn("LEAK_ME_NOT", events[0][1])

            # 2) Repeated invalid_grant reuses issued client_id with fresh params and keeps pending registration.
            events.clear()
            step.update(mode="invalid_grant_again", code="code-second-2")
            desktop.login_busy = True
            desktop._handle_connect_chatgpt(0, None)
            self.assertEqual(seen_auth[-1]["client_id"], issued)
            self.assertNotIn("agent_name_hint", seen_auth[-1])
            self.assertNotIn("id_token_hint", seen_auth[-1])
            self.assertNotEqual(seen_auth[-1]["state"], seen_auth[-2]["state"])
            self.assertNotEqual(seen_auth[-1]["nonce"], seen_auth[-2]["nonce"])
            self.assertNotEqual(seen_auth[-1]["code_challenge"], seen_auth[-2]["code_challenge"])
            self.assertEqual(seen_codes, ["code-first-1", "code-second-2"])
            self.assertTrue(vault.pending_registration_path.exists())

            # 3) invalid_client on retry clears pending registration so next attempt starts fresh dynamically.
            events.clear()
            step.update(mode="invalid_client", code="code-third-3")
            desktop.login_busy = True
            desktop._handle_connect_chatgpt(0, None)
            self.assertEqual(seen_auth[-1]["client_id"], issued)
            self.assertFalse(vault.pending_registration_path.exists())
            self.assertIn("invalid_client", events[0][1])

            # 4) Next attempt uses dynamic registration again; invalid_grant saves pending registration, then success clears it.
            step.update(mode="invalid_grant", code="code-fourth-4")
            desktop.login_busy = True
            desktop._handle_connect_chatgpt(0, None)
            self.assertEqual(seen_auth[-1]["client_id"], "dynamic_agent_client")
            self.assertTrue(vault.pending_registration_path.exists())

            step.update(mode="success", code="code-fifth-5")
            desktop.login_busy = True
            desktop._handle_connect_chatgpt(0, None)
            self.assertEqual(seen_auth[-1]["client_id"], issued)
            self.assertFalse(vault.pending_registration_path.exists())
            self.assertEqual(len(vault.list_accounts()), 1)

            # 5) Reconnect invalid_grant must not create pending_registration.json.
            step.update(mode="reconnect_invalid_grant", code="code-sixth-6")
            desktop.login_busy = True
            desktop._handle_connect_chatgpt(0, vault.selected_account().id)
            self.assertFalse(vault.pending_registration_path.exists())

        # 6) Mismatched host_id in pending_registration.json is ignored and removed.
        vault.pending_registration_path.write_text(
            json.dumps({"client_id": "oaiapp_stale", "host_id": "urn:uuid:00000000-0000-4000-8000-000000000000"}),
            encoding="utf-8",
        )
        os.chmod(vault.pending_registration_path, 0o600)
        self.assertIsNone(vault.pop_pending_registration())
        self.assertFalse(vault.pending_registration_path.exists())

    def _make_bare_desktop(self, vault: AccountVault):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Lock
        from lecture_atlas.__main__ import Desktop

        class FakeClipboardOwner:
            def __init__(self):
                self.fail = False
                self.texts: list[str] = []
                self.cleared = 0
                self.destroyed = 0

            def copy_text(self, text: str) -> bool:
                if self.fail:
                    return False
                self.texts.append(text)
                return True

            def clear(self):
                self.cleared += 1

            def destroy(self):
                self.cleared += 1
                self.destroyed += 1

        desktop = object.__new__(Desktop)
        desktop.vault = vault
        desktop.login_busy = False
        desktop.selection_epoch = 0
        desktop._disconnect_epochs = {}
        desktop._closing = False
        desktop._signin_lock = Lock()
        desktop._signin_seq = 0
        desktop._pending_signin = None
        desktop._clipboard_owner = FakeClipboardOwner()
        desktop.job = None
        desktop.import_thread = None
        desktop._critical_threads = set()
        desktop._critical_lock = Lock()
        desktop._account_executor = ThreadPoolExecutor(max_workers=1)
        events: list[tuple] = []
        desktop._idle_notify = lambda event, value=None, **details: events.append((event, value, details))
        desktop._idle_notify_accounts = lambda: events.append(("accounts", None, {}))
        desktop.notify = lambda event, value=None, **details: events.append((event, value, details))
        desktop._sync_notify_clear = lambda *a, **k: True
        return desktop, events

    def _no_proxy_get(self, url: str, timeout: float = 3.0):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return opener.open(url, timeout=timeout)

    def _wait_until(self, predicate, timeout: float = 3.0):
        deadline = time.monotonic() + timeout
        while not predicate():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)

    def test_pending_signin_exact_url_single_deadline_failures_and_pre_exchange_cleanup(self):
        from threading import Event
        from gi.repository import GLib
        from lecture_atlas.__main__ import Desktop, _safe_pending_auth_url
        from lecture_atlas.providers import _start_loopback_callback as real_start

        vault = AccountVault(self.root / "pending-vault", store=MemoryStore())
        desktop, events = self._make_bare_desktop(vault)
        try:
            with self.assertRaises(ValueError):
                _safe_pending_auth_url("https://auth.openai.com/api/accounts/authorize?id_token_hint=secret.jwt.token")

            desktop._sync_notify_clear = Desktop._sync_notify_clear.__get__(desktop, Desktop)
            eval_started = Event()
            eval_finish_cb: dict = {}
            order: list[str] = []

            class ControlledView:
                def __init__(self, mode="ok"):
                    self.mode = mode
                    self.scripts: list[str] = []

                def evaluate_javascript(self, script, length, world=None, uri=None, cancel=None, cb=None, user_data=None):
                    self.scripts.append(script)
                    eval_started.set()
                    if self.mode == "submit_error":
                        raise RuntimeError("view destroyed")
                    if cb is not None:
                        eval_finish_cb["run"] = lambda: cb(self, object(), user_data)

                def evaluate_javascript_finish(self, _res):
                    if self.mode == "finish_error":
                        raise RuntimeError("eval failed")
                    order.append("clear_finished")
                    return None

            desktop.view = ControlledView("ok")

            opened_urls: list[str] = []
            first_launch_started = Event()
            release_first_launch = Event()

            def fake_browser_open(url):
                opened_urls.append(url)
                if len(opened_urls) == 1:
                    first_launch_started.set()
                    release_first_launch.wait(timeout=3.0)
                    raise OSError("launcher exited")
                return True

            def fake_exchange(self_client, **kwargs):
                order.append("exchange")
                return (
                    {"access_token": "tok_x", "refresh_token": "ref_x", "id_token": "id_x", "client_id": "oaiapp_1", "resource": "https://api.openai.com/v1", "token_type": "Bearer", "scope": REQUIRED_CHATGPT_SCOPE},
                    {"sub": "user-1", "client_id": "oaiapp_1", "email": "u@example.test", "name": "U", "scopes": (REQUIRED_CHATGPT_SCOPE,), "plan": "plan", "expires_at": time.time() + 3600},
                )

            callback_holder: dict = {}

            def capturing_start(state):
                srv, redir, res = real_start(state)
                callback_holder["server"] = srv
                callback_holder["redirect_uri"] = redir
                callback_holder["result"] = res
                callback_holder["state"] = state
                return srv, redir, res

            with (
                patch("lecture_atlas.__main__._start_loopback_callback", side_effect=capturing_start),
                patch("webbrowser.open", side_effect=fake_browser_open),
                patch.object(ChatGPTPlanClient, "exchange_code", new=fake_exchange),
                patch.object(ChatGPTPlanClient, "fetch_models", return_value=("m1",)),
            ):
                desktop.login_busy = True
                worker = Thread(target=desktop._handle_connect_chatgpt, args=(0, None, "attempt-1"), daemon=True)
                worker.start()
                self.assertTrue(first_launch_started.wait(timeout=3.0))

                self._wait_until(lambda: desktop._pending_signin_payload() is not None)
                payload = desktop._pending_signin_payload()
                original_deadline = desktop._pending_signin["deadline"]
                expected_url = opened_urls[0]
                self.assertEqual(payload["auth_url"], expected_url)

                release_first_launch.set()
                self._wait_until(
                    lambda: any(e[0] == "chatgpt_signin_status" and e[2].get("status") == "open_failed" for e in events)
                )
                self.assertTrue(desktop._pending_signin_payload()["open_failed"])

                desktop._handle_reopen_chatgpt_signin("wrong-id")
                desktop._handle_copy_chatgpt_signin("wrong-id")
                self.assertEqual(len(opened_urls), 1)
                self.assertEqual(desktop._clipboard_owner.texts, [])

                desktop._handle_reopen_chatgpt_signin("attempt-1")
                self._wait_until(lambda: len(opened_urls) == 2)
                self.assertEqual(opened_urls[1], expected_url)
                self.assertEqual(desktop._pending_signin["deadline"], original_deadline)

                desktop._handle_copy_chatgpt_signin("attempt-1")
                self.assertEqual(desktop._clipboard_owner.texts, [expected_url])

                desktop._clipboard_owner.fail = True
                desktop._handle_copy_chatgpt_signin("attempt-1")
                self.assertTrue(any(e[0] == "chatgpt_signin_status" and e[2].get("status") == "copy_failed" for e in events))
                self.assertIsNotNone(desktop._pending_signin_payload())

                cb = f"{callback_holder['redirect_uri']}?state={callback_holder['state']}&code=syn-code&client_id=oaiapp_1"
                with self._no_proxy_get(cb) as resp:
                    self.assertEqual(resp.status, 200)

                with patch.object(GLib.MainContext, "is_owner", return_value=False):
                    ctx = GLib.MainContext.default()
                    deadline = time.monotonic() + 3.0
                    while not eval_started.is_set() and time.monotonic() < deadline:
                        while ctx.pending():
                            ctx.iteration(False)
                        time.sleep(0.01)
                    self.assertTrue(eval_started.is_set())
                    self.assertNotIn("exchange", order)
                    eval_finish_cb["run"]()
                    worker.join(timeout=5.0)
                self.assertFalse(worker.is_alive())
                self.assertLess(order.index("clear_finished"), order.index("exchange"))
                self.assertIsNone(desktop._pending_signin_payload())
                self.assertFalse(desktop.login_busy)

            real_sync_clear = Desktop._sync_notify_clear.__get__(desktop, Desktop)
            for mode in ("submit_error", "finish_error", "timeout"):
                eval_started.clear()
                eval_finish_cb.clear()
                order.clear()
                events.clear()
                desktop.view = ControlledView(mode)
                desktop.login_busy = True
                desktop._sync_notify_clear = (
                    (lambda aid, seq, timeout=0.05: real_sync_clear(aid, seq, timeout=0.05))
                    if mode == "timeout"
                    else real_sync_clear
                )
                with (
                    patch("lecture_atlas.__main__._start_loopback_callback", side_effect=capturing_start),
                    patch("webbrowser.open", return_value=True),
                    patch.object(ChatGPTPlanClient, "exchange_code") as mock_exchange,
                    patch.object(GLib.MainContext, "is_owner", return_value=False),
                ):
                    w_fail = Thread(target=desktop._handle_connect_chatgpt, args=(0, None, f"clear-fail-{mode}"), daemon=True)
                    w_fail.start()
                    self._wait_until(lambda: desktop._pending_signin_payload(f"clear-fail-{mode}") is not None)
                    cb_fail = f"{callback_holder['redirect_uri']}?state={callback_holder['state']}&code=syn-code&client_id=oaiapp_1"
                    with self._no_proxy_get(cb_fail) as resp:
                        self.assertEqual(resp.status, 200)
                    ctx = GLib.MainContext.default()
                    deadline = time.monotonic() + 3.0
                    while w_fail.is_alive() and time.monotonic() < deadline:
                        while ctx.pending():
                            ctx.iteration(False)
                        if mode != "timeout" and "run" in eval_finish_cb:
                            fn = eval_finish_cb.pop("run")
                            fn()
                        time.sleep(0.01)
                    w_fail.join(timeout=3.0)
                    self.assertFalse(w_fail.is_alive())
                    mock_exchange.assert_not_called()
                    self.assertTrue(
                        any(
                            e[0] == "account_error" and "Could not clear the sign-in address" in str(e[1])
                            for e in events
                        ),
                        f"expected clearance error for mode={mode}, got {events}",
                    )
        finally:
            release_first_launch.set()
            desktop._account_executor.shutdown(wait=True)

    def test_pending_signin_early_setup_failure_closes_listener(self):
        from lecture_atlas.providers import _start_loopback_callback as real_start

        vault = AccountVault(self.root / "early-fail-vault", store=MemoryStore())
        desktop, _events = self._make_bare_desktop(vault)
        servers: list = []

        def capturing_start(state):
            srv, redir, res = real_start(state)
            servers.append(srv)
            return srv, redir, res

        try:
            with (
                patch("lecture_atlas.__main__._start_loopback_callback", side_effect=capturing_start),
                patch.object(vault, "host_id", side_effect=OSError("vault unreadable")),
                patch("webbrowser.open", side_effect=AssertionError("browser must not open on setup failure")),
            ):
                desktop._handle_connect_chatgpt(0, None, "early-fail")
            self.assertEqual(len(servers), 1)
            self._wait_until(lambda: servers[0].fileno() == -1)
        finally:
            desktop._account_executor.shutdown(wait=True)

    def test_pending_signin_retry_after_exchange_failure_ignores_stale_state(self):
        from gi.repository import GLib
        from lecture_atlas.providers import _start_loopback_callback as real_start

        vault = AccountVault(self.root / "retry-vault", store=MemoryStore())
        desktop, events = self._make_bare_desktop(vault)
        try:
            callbacks: list[dict] = []

            def capturing_start(state):
                srv, redir, res = real_start(state)
                callbacks.append({"redirect_uri": redir, "state": state})
                return srv, redir, res

            with (
                patch("lecture_atlas.__main__._start_loopback_callback", side_effect=capturing_start),
                patch("webbrowser.open", return_value=True),
                patch.object(ChatGPTPlanClient, "exchange_code", side_effect=ProviderError("OAuth token request failed (HTTP 400).", status=400)),
                patch.object(ChatGPTPlanClient, "fetch_models", side_effect=AssertionError("fetch_models must not run on exchange failure")),
            ):
                desktop.login_busy = True
                w1 = Thread(target=desktop._handle_connect_chatgpt, args=(0, None, "attempt-fail"), daemon=True)
                w1.start()
                self._wait_until(lambda: len(callbacks) == 1 and desktop._pending_signin_payload("attempt-fail") is not None)
                cb1 = f"{callbacks[0]['redirect_uri']}?state={callbacks[0]['state']}&code=code-1&client_id=oaiapp_1"
                with self._no_proxy_get(cb1) as resp:
                    self.assertEqual(resp.status, 200)
                w1.join(timeout=5.0)
                self.assertFalse(w1.is_alive())
                self.assertIsNone(desktop._pending_signin_payload())
                self.assertFalse(desktop.login_busy)

            ctx = GLib.MainContext.default()
            while ctx.pending():
                ctx.iteration(False)
            self.assertFalse(any(e[0] == "chatgpt_signin_state" and (e[1] or {}).get("attempt_id") == "attempt-fail" for e in events))

            def good_exchange(self_client, **kwargs):
                return (
                    {"access_token": "tok_2", "refresh_token": "ref_2", "id_token": "id_2", "client_id": "oaiapp_2", "resource": "https://api.openai.com/v1", "token_type": "Bearer", "scope": REQUIRED_CHATGPT_SCOPE},
                    {"sub": "user-2", "client_id": "oaiapp_2", "email": "u2@example.test", "name": "U2", "scopes": (REQUIRED_CHATGPT_SCOPE,), "plan": "plan", "expires_at": time.time() + 3600},
                )

            with (
                patch("lecture_atlas.__main__._start_loopback_callback", side_effect=capturing_start),
                patch("webbrowser.open", return_value=True),
                patch.object(ChatGPTPlanClient, "exchange_code", new=good_exchange),
                patch.object(ChatGPTPlanClient, "fetch_models", return_value=("m2",)),
            ):
                desktop.login_busy = True
                w2 = Thread(target=desktop._handle_connect_chatgpt, args=(0, None, "attempt-ok"), daemon=True)
                w2.start()
                self._wait_until(lambda: len(callbacks) == 2 and desktop._pending_signin_payload("attempt-ok") is not None)
                desktop._handle_reopen_chatgpt_signin("attempt-fail")
                desktop._handle_copy_chatgpt_signin("attempt-fail")
                self.assertEqual(desktop._clipboard_owner.texts, [])
                self.assertIsNotNone(desktop._pending_signin_payload("attempt-ok"))
                cb2 = f"{callbacks[1]['redirect_uri']}?state={callbacks[1]['state']}&code=code-2&client_id=oaiapp_2"
                with self._no_proxy_get(cb2) as resp:
                    self.assertEqual(resp.status, 200)
                w2.join(timeout=5.0)
                self.assertFalse(w2.is_alive())
            self.assertEqual(vault.public_state()["selected_id"], "chatgpt:user-2:oaiapp_2")
        finally:
            desktop._account_executor.shutdown(wait=True)

    def test_pending_signin_reconnect_omits_id_token_hint_and_rejects_mismatched_client_or_subject(self):
        from lecture_atlas.providers import _start_loopback_callback as real_start

        vault = AccountVault(self.root / "recon-vault", store=MemoryStore())
        acct_id = "chatgpt:user-orig:oaiapp_orig"
        vault.upsert_account(
            AccountMeta(
                id=acct_id,
                provider="chatgpt_plan",
                label="ChatGPT plan (orig@example.test)",
                status="connected",
                billing_note=provider_info("chatgpt_plan")["billing_note"],
                client_id="oaiapp_orig",
                scopes=(REQUIRED_CHATGPT_SCOPE,),
            ),
            secret_payload={"access_token": "tok_orig", "id_token": "secret.id.token.hint"},
            select=True,
        )
        desktop, events = self._make_bare_desktop(vault)
        try:
            callbacks: list[dict] = []

            def capturing_start(state):
                srv, redir, res = real_start(state)
                callbacks.append({"redirect_uri": redir, "state": state})
                return srv, redir, res

            with (
                patch("lecture_atlas.__main__._start_loopback_callback", side_effect=capturing_start),
                patch("webbrowser.open", return_value=True),
                patch.object(ChatGPTPlanClient, "exchange_code", side_effect=AssertionError("exchange_code must not run on client_id mismatch")),
                patch.object(ChatGPTPlanClient, "fetch_models", side_effect=AssertionError("fetch_models must not run on client_id mismatch")),
            ):
                desktop.login_busy = True
                w_client = Thread(target=desktop._handle_connect_chatgpt, args=(0, acct_id, "recon-client"), daemon=True)
                w_client.start()
                self._wait_until(lambda: len(callbacks) == 1 and desktop._pending_signin_payload("recon-client") is not None)
                shown = desktop._pending_signin_payload("recon-client")["auth_url"]
                desktop._handle_copy_chatgpt_signin("recon-client")
                self.assertEqual(desktop._clipboard_owner.texts, [shown])
                query = parse_qs(urlsplit(shown).query)
                self.assertNotIn("id_token_hint", query)
                self.assertEqual(query["client_id"], ["oaiapp_orig"])
                self.assertEqual(query["ext_agent_host_id"], [vault.host_id()])
                bad_client_cb = f"{callbacks[0]['redirect_uri']}?state={callbacks[0]['state']}&code=syn-code&client_id=oaiapp_WRONG"
                with self._no_proxy_get(bad_client_cb) as resp:
                    self.assertEqual(resp.status, 200)
                w_client.join(timeout=5.0)
                self.assertFalse(w_client.is_alive())
                self.assertTrue(any(e[0] == "account_error" and "different client_id" in str(e[1]) for e in events))

            def wrong_sub_exchange(self_client, **kwargs):
                return (
                    {"access_token": "tok_new", "refresh_token": "ref_new", "id_token": "id_new", "client_id": "oaiapp_orig", "resource": "https://api.openai.com/v1", "token_type": "Bearer", "scope": REQUIRED_CHATGPT_SCOPE},
                    {"sub": "user-WRONG", "client_id": "oaiapp_orig", "email": "other@example.test", "name": "Other", "scopes": (REQUIRED_CHATGPT_SCOPE,), "plan": "plan", "expires_at": time.time() + 3600},
                )

            with (
                patch("lecture_atlas.__main__._start_loopback_callback", side_effect=capturing_start),
                patch("webbrowser.open", return_value=True),
                patch.object(ChatGPTPlanClient, "exchange_code", new=wrong_sub_exchange),
                patch.object(ChatGPTPlanClient, "fetch_models", side_effect=AssertionError("fetch_models must not run on identity mismatch")),
            ):
                desktop.login_busy = True
                w_sub = Thread(target=desktop._handle_connect_chatgpt, args=(0, acct_id, "recon-sub"), daemon=True)
                w_sub.start()
                self._wait_until(lambda: len(callbacks) == 2 and desktop._pending_signin_payload("recon-sub") is not None)
                ok_client_cb = f"{callbacks[1]['redirect_uri']}?state={callbacks[1]['state']}&code=syn-code&client_id=oaiapp_orig"
                with self._no_proxy_get(ok_client_cb) as resp:
                    self.assertEqual(resp.status, 200)
                w_sub.join(timeout=5.0)
                self.assertFalse(w_sub.is_alive())
                self.assertTrue(any(e[0] == "account_error" and "does not match the saved account" in str(e[1]) for e in events))
            self.assertIsNone(desktop._pending_signin_payload())
        finally:
            desktop._account_executor.shutdown(wait=True)

    def test_pending_signin_close_cancels_wait_immediately(self):
        vault = AccountVault(self.root / "close-vault", store=MemoryStore())
        desktop, _events = self._make_bare_desktop(vault)

        with (
            patch("webbrowser.open", return_value=True),
            patch("lecture_atlas.__main__.Gtk.main_quit"),
        ):
            worker = Thread(target=desktop._handle_connect_chatgpt, args=(0, None, "close-1"), daemon=True)
            worker.start()
            self._wait_until(lambda: desktop._pending_signin_payload("close-1") is not None)
            desktop.close()
            worker.join(timeout=3.0)
        self.assertFalse(worker.is_alive())
        self.assertIsNone(desktop._pending_signin_payload())
        self.assertEqual(desktop._clipboard_owner.destroyed, 1)
