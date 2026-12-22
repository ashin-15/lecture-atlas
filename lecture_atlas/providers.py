"""Supported text-only mapping providers: ChatGPT plan OAuth, loopback local model,
manual Claude Prompt Pack, and offline deterministic grouping.

Explicitly excluded per LEA-5 and captain's "Use plans and local models" choice:
- No paid API keys (Claude Console, OpenAI Platform, Gemini API).
- No inherited credentials from env vars or other apps.
- No claude.ai OAuth login or native agent wrapping.
- No automatic switching between providers, accounts, or billing.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Event, Thread

from .redaction import RedactedPreview
from .vault import scrub_secrets

CLIENT_NAME = "Lecture Atlas"
REQUIRED_CHATGPT_SCOPE = "chatgpt.tokens.use.direct"
DEFAULT_OPENAI_AUTH_BASE = "https://auth.openai.com"
DEFAULT_OPENAI_API_BASE = "https://api.openai.com"

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

PROVIDER_CATALOG = (
    {
        "id": "chatgpt_plan",
        "name": "ChatGPT plan",
        "auth_kind": "Sign in with ChatGPT (PKCE)",
        "cost": "$0 extra on eligible plan",
        "billing_note": "Shares ChatGPT plan allowance and may draw enabled credits. Text only (store=false).",
        "privacy_note": "Approved redacted text goes to OpenAI Responses API with store=false. Audio never leaves device.",
        "requires_credentials": True,
    },
    {
        "id": "local_model",
        "name": "Local model",
        "auth_kind": "Loopback URL only (no key)",
        "cost": "$0 · stays on device",
        "billing_note": "Runs on your loopback server (127.0.0.1 / localhost / ::1). Zero external fees.",
        "privacy_note": "Approved redacted text stays on this computer.",
        "requires_credentials": False,
    },
    {
        "id": "prompt_pack",
        "name": "Claude Prompt Pack",
        "auth_kind": "Manual copy-paste / JSON import",
        "cost": "$0 extra · zero stored tokens",
        "billing_note": "Uses your own Claude.ai or other chat outside this app. Lecture Atlas stores no Claude login.",
        "privacy_note": "Only text you explicitly approve and copy leaves Lecture Atlas.",
        "requires_credentials": False,
    },
    {
        "id": "offline",
        "name": "Offline grouping",
        "auth_kind": "Built-in rules (no network)",
        "cost": "$0 · 100% offline",
        "billing_note": "Local rule-based section grouping with zero AI calls or accounts.",
        "privacy_note": "Nothing leaves this computer.",
        "requires_credentials": False,
    },
)

MAPPER_INSTRUCTIONS = (
    "Return ONLY valid JSON matching the schema below. Stay strictly faithful to the lecture text. "
    "Do NOT invent claims, links, tutoring questions, or quizzes. Preserve lecturer caveats, "
    "uncertainty, and missing-material gaps. Every span and qualification MUST cite an existing "
    "passage_id and a verbatim quote substring from that passage.\n"
    'Schema: {"concepts": [{"title": str, "summary": str, '
    '"kind": "claim"|"definition"|"example"|"caveat"|"gap", '
    '"spans": [{"passage_id": int, "start": float|null, "end": float|null, "quote": str}], '
    '"qualifications": [{"passage_id": int, "start": float|null, "end": float|null, "quote": str, "relation": str}], '
    '"gaps": [{"passage_id": int, "note": str}]}]}'
)


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def validate_loopback_url(raw_url: str) -> str:
    """Allow only http(s) OpenAI-compatible URLs pointing to a literal loopback host."""
    url = raw_url.strip()
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Local model URL must use http:// or https://.")
    if parsed.username or parsed.password:
        raise ValueError("Local model URL must not include embedded credentials.")
    host = (parsed.hostname or "").lower()
    if host not in LOOPBACK_HOSTS:
        raise ValueError(
            "Local model URL must point to localhost, 127.0.0.1, or ::1. Remote hosts are blocked."
        )
    if not parsed.port:
        port_hint = ""
    else:
        port_hint = f":{parsed.port}"
    display_host = f"[{host}]" if ":" in host else host
    base = f"{parsed.scheme}://{display_host}{port_hint}{parsed.path}".rstrip("/")
    return base


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def make_pkce_pair() -> tuple[str, str]:
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def decode_jwt_payload(token: str) -> dict:
    """Decode JWT claims payload for identity inspection (signature checked at token endpoint)."""
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("OAuth id_token is not a valid JWT.")
    padded = parts[1] + "=" * (-len(parts[1]) % 4)
    data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("OAuth id_token payload must be an object.")
    return data


class _CallbackResult:
    def __init__(self):
        self.done = Event()
        self.code: str | None = None
        self.state: str | None = None
        self.error: str | None = None


def _start_loopback_callback(result: _CallbackResult) -> tuple[HTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            result.code = qs.get("code", [None])[0]
            result.state = qs.get("state", [None])[0]
            result.error = qs.get("error", [None])[0]
            body = b"Lecture Atlas received the sign-in response. You can close this window."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            result.done.set()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}/callback"


@dataclass(frozen=True)
class ChatGPTAuthConfig:
    auth_base: str = DEFAULT_OPENAI_AUTH_BASE
    api_base: str = DEFAULT_OPENAI_API_BASE
    model: str = "gpt-5"
    client_name: str = CLIENT_NAME


class ProviderError(RuntimeError):
    """Error raised without retrying or switching providers/accounts."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class ChatGPTPlanClient:
    """Independent Sign in with ChatGPT (OSS PKCE) client for text-only Responses SSE."""

    def __init__(self, config: ChatGPTAuthConfig | None = None):
        self.config = config or ChatGPTAuthConfig()
        self.opener = _no_proxy_opener()

    def register_client(self, redirect_uri: str) -> str:
        url = self.config.auth_base.rstrip("/") + "/oauth/register"
        payload = {
            "client_name": self.config.client_name,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "redirect_uris": [redirect_uri],
            "token_endpoint_auth_method": "none",
            "scope": f"openid profile email offline_access {REQUIRED_CHATGPT_SCOPE}",
            "client_type": "dynamic_agent_client",
        }
        data = self._post_json(url, payload)
        client_id = data.get("client_id")
        if not client_id or not isinstance(client_id, str):
            raise ProviderError("OAuth registration did not return a client_id.")
        return client_id

    def build_authorize_url(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        state: str,
        code_challenge: str,
    ) -> str:
        params = urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": f"openid profile email offline_access {REQUIRED_CHATGPT_SCOPE}",
                "state": state,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            }
        )
        return self.config.auth_base.rstrip("/") + f"/oauth/authorize?{params}"

    def wait_for_callback(
        self,
        expected_state: str,
        callback_result: _CallbackResult,
        timeout: float = 120.0,
    ) -> str:
        if not callback_result.done.wait(timeout):
            raise ProviderError("Sign-in timed out before the browser returned.")
        if callback_result.error:
            raise ProviderError(f"Sign-in was cancelled or refused: {callback_result.error}")
        if callback_result.state != expected_state:
            raise ProviderError("OAuth state mismatch. Sign-in was aborted for safety.")
        if not callback_result.code:
            raise ProviderError("OAuth callback did not include an authorization code.")
        return callback_result.code

    def exchange_code(
        self,
        *,
        client_id: str,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> tuple[dict, dict]:
        """Exchange PKCE code and verify identity & chatgpt.tokens.use.direct scope separately."""
        url = self.config.auth_base.rstrip("/") + "/oauth/token"
        payload = {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        }
        tokens = self._post_json(url, payload)
        access_token = tokens.get("access_token")
        id_token = tokens.get("id_token")
        if not access_token or not isinstance(access_token, str):
            raise ProviderError("Token response did not include an access_token.")

        # Step 1: Verify identity separately from plan token permission.
        if not id_token or not isinstance(id_token, str):
            raise ProviderError("Sign-in did not verify your account identity (missing id_token).")
        claims = decode_jwt_payload(id_token)
        subject = claims.get("sub")
        if not subject:
            raise ProviderError("Account identity token is missing a subject claim.")

        # Step 2: Verify direct plan usage scope separately from identity.
        raw_scope = str(tokens.get("scope", ""))
        scopes = tuple(s for s in raw_scope.split() if s)
        if REQUIRED_CHATGPT_SCOPE not in scopes:
            raise ProviderError(
                f"Signed in as {claims.get('email') or subject}, but this account did not grant "
                f"'{REQUIRED_CHATGPT_SCOPE}'. Plan mapping stays disabled."
            )

        secret_record = {
            "access_token": access_token,
            "refresh_token": tokens.get("refresh_token", ""),
            "client_id": client_id,
            "token_type": tokens.get("token_type", "Bearer"),
            "scope": raw_scope,
        }
        identity = {
            "sub": str(subject),
            "email": str(claims.get("email", "")),
            "name": str(claims.get("name", "")),
            "scopes": scopes,
            "plan": str(claims.get("plan_type", "eligible ChatGPT plan")),
        }
        return secret_record, identity

    def map_text_sse(
        self,
        access_token: str,
        preview: RedactedPreview,
        *,
        model: str | None = None,
    ) -> dict:
        """Call public Responses API with store=false and stream=true (text only)."""
        url = self.config.api_base.rstrip("/") + "/v1/responses"
        body = {
            "model": model or self.config.model,
            "store": False,
            "stream": True,
            "instructions": MAPPER_INSTRUCTIONS,
            "input": preview.outgoing_text,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "Authorization": f"Bearer {access_token}",
            },
        )
        try:
            with self.opener.open(req, timeout=60) as resp:
                raw_sse = resp.read().decode("utf-8")
        except urllib.error.HTTPError as err:
            code = err.code
            err.close()
            msg = scrub_secrets(f"ChatGPT plan request stopped (HTTP {code}). No fallback ran.", (access_token,))
            if code == 429:
                msg = "ChatGPT plan rate limit or allowance reached (HTTP 429). Stopped with no automatic switching."
            elif code in (401, 403):
                msg = f"ChatGPT plan access refused (HTTP {code}). Reconnect or pick another option."
            raise ProviderError(msg, status=code) from None
        except (urllib.error.URLError, TimeoutError, socket.error) as err:
            raise ProviderError(
                scrub_secrets(f"ChatGPT plan connection failed: {err}", (access_token,))
            ) from None

        text = parse_responses_sse(raw_sse)
        return _parse_json_object(text, "ChatGPT response")

    def _post_json(self, url: str, payload: dict) -> dict:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with self.opener.open(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            code = err.code
            err.close()
            raise ProviderError(f"OAuth request failed (HTTP {code}).", status=code) from None
        except (urllib.error.URLError, TimeoutError, socket.error) as err:
            raise ProviderError(f"OAuth connection failed: {err}") from None
        if not isinstance(data, dict):
            raise ProviderError("OAuth endpoint returned a non-object JSON payload.")
        return data


def parse_responses_sse(raw_sse: str) -> str:
    """Collect text deltas from OpenAI Responses SSE stream."""
    chunks: list[str] = []
    completed_text: str | None = None
    event_name = ""

    for line in raw_sse.splitlines():
        if not line.strip():
            event_name = ""
            continue
        if line.startswith("event:"):
            event_name = line.partition(":")[2].strip()
            continue
        if not line.startswith("data:"):
            continue
        raw = line.partition(":")[2].strip()
        if raw == "[DONE]":
            break
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ProviderError("Malformed JSON in SSE stream. Stopped cleanly.") from exc
        if event_name == "error" or data.get("type") == "error":
            err = data.get("error", {})
            detail = err.get("message") if isinstance(err, dict) else str(err)
            raise ProviderError(f"ChatGPT stream error: {detail or 'unknown error'}")
        if data.get("type") == "response.output_text.delta":
            delta = data.get("delta", "")
            if isinstance(delta, str):
                chunks.append(delta)
        elif data.get("type") == "response.output_text.done":
            text = data.get("text")
            if isinstance(text, str):
                completed_text = text

    final = completed_text if completed_text is not None else "".join(chunks)
    if not final.strip():
        raise ProviderError("ChatGPT stream ended without text output.")
    return final


class LocalModelClient:
    """OpenAI-compatible loopback-only local model client (no API key, no remote calls)."""

    def __init__(self):
        self.opener = _no_proxy_opener()

    def map_text(self, base_url: str, model: str, preview: RedactedPreview) -> dict:
        safe_base = validate_loopback_url(base_url)
        url = (
            safe_base
            if safe_base.endswith("/chat/completions")
            else f"{safe_base}/chat/completions"
            if safe_base.endswith("/v1")
            else f"{safe_base}/v1/chat/completions"
        )
        body = {
            "model": model.strip() or "local-model",
            "temperature": 0,
            "messages": [
                {"role": "system", "content": MAPPER_INSTRUCTIONS},
                {"role": "user", "content": preview.outgoing_text},
            ],
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with self.opener.open(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            code = err.code
            err.close()
            raise ProviderError(
                f"Local model returned HTTP {code}. No fallback provider ran.",
                status=code,
            ) from None
        except (urllib.error.URLError, TimeoutError, socket.error) as err:
            raise ProviderError(
                f"Cannot reach local model at {safe_base}. Start your loopback server and retry."
            ) from None

        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError("Local model reply did not include choices[0].message.content.") from exc
        if not isinstance(content, str):
            raise ProviderError("Local model reply content must be text.")
        return _parse_json_object(content, "Local model response")


def export_prompt_pack(preview: RedactedPreview) -> dict:
    """Build a manual Claude Prompt Pack from consented, redacted text only."""
    return {
        "format": "lecture-atlas-prompt-pack/v1",
        "lecture": {
            "id": preview.lecture_id,
            "course": preview.course,
            "title": preview.lecture_title,
            "day": preview.day,
            "seconds": preview.seconds,
            "consent_sha256": preview.sha256,
        },
        "instructions": MAPPER_INSTRUCTIONS,
        "passages": [p.to_dict() for p in preview.passages],
        "prompt_text": f"{MAPPER_INSTRUCTIONS}\n\nLECTURE ({preview.course} · {preview.lecture_title}):\n{preview.outgoing_text}",
    }


def parse_prompt_pack_reply(raw_json: str) -> dict:
    return _parse_json_object(raw_json, "Prompt Pack reply")


def _parse_json_object(text: str, label: str) -> dict:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ProviderError(f"{label} is not valid JSON.") from exc
    if not isinstance(data, dict) or not isinstance(data.get("concepts"), list):
        raise ProviderError(f"{label} must be a JSON object with a 'concepts' list.")
    return data
