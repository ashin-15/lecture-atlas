"""Supported text-only cloud providers: their catalog and prices, ChatGPT plan OAuth and the Claude API.

Claude Code and Codex, which run as installed programs, are in local_cli.

No provider here generates locally or hears audio; the caller picks exactly one and nothing switches providers.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import ipaddress
import json
import math
import re
import secrets
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Event, Thread

from .redaction import RedactedPreview
from .vault import scrub_secrets

CLIENT_NAME = "Lecture Atlas"
DYNAMIC_CLIENT_ID = "dynamic_agent_client"
REQUIRED_CHATGPT_SCOPE = "chatgpt.tokens.use.direct"
CHATGPT_SCOPES = f"openid profile email offline_access resource.invoke {REQUIRED_CHATGPT_SCOPE}"
DEFAULT_OPENAI_AUTH_BASE = "https://auth.openai.com"
DEFAULT_OPENAI_API_BASE = "https://api.openai.com"
DEFAULT_CHATGPT_USAGE_URL = "https://chatgpt.com/settings/usage"

LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
CALLBACK_PATH = "/callback"

DEFAULT_ANTHROPIC_API_BASE = "https://api.anthropic.com"
ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_CLAUDE_MODEL = "claude-opus-5-6"
CLAUDE_MAX_OUTPUT_TOKENS = 32000
CLAUDE_USAGE_URL = "https://console.anthropic.com/settings/usage"
CLAUDE_PLAN_USAGE_URL = "https://claude.ai/settings/usage"
CLAUDE_PLAN_MODELS = {
    "claude-opus-5-6": "Opus 5.6",
    "claude-sonnet-5-6": "Sonnet 5.6",
    "claude-haiku-5-5": "Haiku 5.5",
}
# USD per million tokens, input then output. Only models listed here can be sent to with a key: a model with no
# verified price cannot be held to the spending cap, so it is refused instead of guessed.
CLAUDE_RATES = {"claude-opus-5-6": (4.0, 20.0), "claude-sonnet-5-6": (2.0, 10.0), "claude-haiku-5-5": (0.10, 0.50)}
# Above this many prompt tokens the whole request is billed at the second pair.
CLAUDE_LONG_PROMPT_RATES = {"claude-haiku-5-5": (100_000, (0.50, 2.50))}
TYPICAL_OUTPUT_TOKENS = 12_000
DEFAULT_CAP_USD = 3.0

PROVIDER_CATALOG = (
    {
        "id": "claude_code",
        "name": "Claude plan (Claude Code)",
        "title": "Claude plan",
        "via": "Claude Code",
        "cost": "plan limits",
        "needs": "Claude Code installed and signed in on this computer.",
        "cost_note": "Uses your Claude plan's limits. Extra usage is billed only if you turned it on.",
        "billing_note": "Lecture Atlas runs Claude Code, which you install and sign in to yourself. Extra usage is billed only if you turned it on. Transcript text is sent, and study notes also send the lecture's note photos; no audio is sent.",
        "privacy_note": "Anthropic keeps approved text 30 days, or 5 years if you allow model improvement. Claude Code also sends the date, your operating system and possibly your account email.",
        "usage_url": CLAUDE_PLAN_USAGE_URL,
        "requires_credentials": False,
    },
    {
        "id": "chatgpt_plan",
        "name": "ChatGPT plan",
        "title": "ChatGPT plan",
        "via": "Browser sign-in",
        "cost": "plan limits, may use credits",
        "cost_note": "Uses your ChatGPT plan and any credits you turned on. OpenAI decides which plans can connect.",
        "saved_note": "Your sign-in is saved in this computer's keyring, or in a private file if there is no keyring.",
        "billing_note": "Shares ChatGPT plan allowance and may draw enabled credits. OpenAI decides which accounts and plans may do this. Transcript text only (store=false); no audio is sent.",
        "privacy_note": "Sent with storage turned off. OpenAI may still keep abuse-monitoring logs.",
        "usage_url": DEFAULT_CHATGPT_USAGE_URL,
        "requires_credentials": True,
    },
    {
        "id": "codex",
        "name": "ChatGPT plan (Codex)",
        "title": "ChatGPT plan",
        "via": "Codex",
        "cost": "plan limits",
        "needs": "Codex installed and signed in on this computer.",
        "cost_note": "Uses your ChatGPT plan's Codex limits. OpenAI decides which plans and models work.",
        "billing_note": "Lecture Atlas runs Codex, which you install and sign in to yourself. OpenAI decides which plans and models work. Transcript text is sent, and study notes also send the lecture's note photos; no audio is sent.",
        "privacy_note": "OpenAI keeps approved text as your ChatGPT data controls say. Codex adds its own instructions, and your global AGENTS.md file if you have one.",
        "usage_url": DEFAULT_CHATGPT_USAGE_URL,
        "requires_credentials": False,
    },
    {
        "id": "claude_api",
        "name": "Claude (API key)",
        "title": "Claude",
        "via": "API key",
        "cost": "paid per use",
        "cost_note": "Anthropic bills you per use. You see an estimate before each send, and nothing is sent above your spending cap.",
        "saved_note": "Your key is saved in this computer's keyring.",
        "billing_note": "Billed per token to your Claude Console account. Atlas shows a worst-case estimate and stops above your per-lecture cap. Transcript text only; no audio is sent.",
        "privacy_note": "Approved text is kept under your Console organization's terms.",
        "usage_url": CLAUDE_USAGE_URL,
        "requires_credentials": True,
    },
)


def provider_info(provider_id: str) -> dict:
    for entry in PROVIDER_CATALOG:
        if entry["id"] == provider_id:
            return entry
    raise ValueError(f"Unknown provider '{provider_id}'.")


class ProviderError(RuntimeError):
    """Safe, bounded error raised without retrying or switching providers/accounts."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        error_code: str | None = None,
        secrets_to_scrub: tuple[str, ...] = (),
    ):
        super().__init__(scrub_secrets(message, secrets_to_scrub))
        self.status = status
        self.error_code = error_code


def parse_cap(raw: object) -> float:
    if raw in (None, ""):
        return DEFAULT_CAP_USD
    try:
        cap = float(raw)
    except (TypeError, ValueError):
        raise ValueError("Enter a per-lecture spending cap in dollars greater than zero.") from None
    if not math.isfinite(cap) or cap <= 0:
        raise ValueError("Enter a per-lecture spending cap in dollars greater than zero.")
    return cap


def claude_rates(model: str, prompt_tokens: int) -> tuple[float, float]:
    if model not in CLAUDE_RATES:
        raise ValueError(f"No verified price for {model or 'this model'}, so the spending cap cannot be enforced. Choose a priced Claude model.")
    if model in CLAUDE_LONG_PROMPT_RATES:
        threshold, long_rates = CLAUDE_LONG_PROMPT_RATES[model]
        if prompt_tokens > threshold:
            return long_rates
    return CLAUDE_RATES[model]


def estimate_cost(provider: str, model: str, outgoing_text: str, *, follow_up_bytes: int = 0) -> dict:
    """Worst-case and typical spend; only the API key route is billed per send.

    follow_up_bytes is the most a second request can send, for work that takes two. Both then count, so a cap
    refuses before the first one leaves.
    """
    # A token is at least one byte, so the UTF-8 byte count bounds the input tokens whatever the text is.
    requests = [len(outgoing_text.encode("utf-8")), *([follow_up_bytes] if follow_up_bytes else [])]
    count = "Two requests. " if follow_up_bytes else ""
    if provider != "claude_api":
        plan = {
            "claude_code": "Claude plan's usage limits",
            "codex": "ChatGPT plan's Codex limits",
        }.get(provider, "ChatGPT plan allowance")
        return {
            "billable": False,
            "input_tokens": sum(requests),
            "typical_usd": 0.0,
            "worst_case_usd": 0.0,
            "summary": f"{count}No separate bill: {'both use' if follow_up_bytes else 'uses'} your {plan}.",
        }
    # A topic list runs about as long as the transcript it came from.
    usual = [requests[0], *(min(requests[0], extra) for extra in requests[1:])]
    typical = worst = 0.0
    for input_tokens, usual_tokens in zip(requests, usual, strict=True):
        rate_in, rate_out = claude_rates(model, input_tokens)
        base = input_tokens * rate_in / 1e6
        typical += usual_tokens * rate_in / 1e6 + TYPICAL_OUTPUT_TOKENS * rate_out / 1e6
        worst += base + CLAUDE_MAX_OUTPUT_TOKENS * rate_out / 1e6
    reply = "both replies reach" if follow_up_bytes else "the reply reaches"
    return {
        "billable": True,
        "input_tokens": sum(requests),
        "typical_usd": typical,
        "worst_case_usd": worst,
        "summary": (
            f"{count}About ${typical:.2f} typical, at most ${worst:.2f} if {reply} the "
            f"{CLAUDE_MAX_OUTPUT_TOKENS:,}-token limit (estimated from published rates, billed by Anthropic)."
        ),
    }


def check_cap(provider: str, model: str, outgoing_text: str, max_cost_usd: object, *, follow_up_bytes: int = 0) -> None:
    estimate = estimate_cost(provider, model, outgoing_text, follow_up_bytes=follow_up_bytes)
    if not estimate["billable"]:
        return
    cap = parse_cap(max_cost_usd)
    if estimate["worst_case_usd"] > cap:
        raise ValueError(
            f"The worst-case cost ${estimate['worst_case_usd']:.2f} is above your ${cap:.2f} cap for this lecture. "
            "Raise the cap or redact text, then approve again. Nothing was sent."
        )


_ERROR_CODE_RE = re.compile(r"[a-z0-9_]{1,64}")
_MAX_API_ERROR_BYTES = 4096


def _safe_error_code(raw: object) -> str:
    """Keep only something shaped like a code, so no server text reaches the screen or the account record."""
    return raw if isinstance(raw, str) and _ERROR_CODE_RE.fullmatch(raw) else ""


def _read_api_error_code(err: urllib.error.HTTPError) -> str:
    try:
        raw = err.read(_MAX_API_ERROR_BYTES + 1)
        if len(raw) > _MAX_API_ERROR_BYTES:
            return ""
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, RecursionError, http.client.HTTPException):
        return ""
    finally:
        err.close()
    if not isinstance(data, dict):
        return ""
    error = data.get("error")
    if isinstance(error, dict):
        return _safe_error_code(error.get("code")) or _safe_error_code(error.get("type"))
    return _safe_error_code(error) or _safe_error_code(data.get("code"))


def chatgpt_refusal(status: int | None, code: str) -> str:
    """Plain words for a refused ChatGPT plan request. Says "may" where the reply does not prove the cause."""
    suffix = ", ".join(part for part in (f"HTTP {status}" if status else "", code) if part)
    if code == "subscription_sharing_user_not_eligible":
        return f"OpenAI did not let this account share its ChatGPT plan with another app; the account or its plan may not be eligible ({suffix})."
    if code in ("subscription_sharing_usage_limit_exceeded", "usage_limit_reached", "insufficient_quota"):
        return f"ChatGPT plan usage limit reached ({suffix}). Stopped with no automatic switching."
    if code == "subscription_sharing_usage_unavailable":
        return f"ChatGPT could not check this plan's usage allowance ({suffix}). Try again later."
    if code in ("model_not_found", "model_not_supported", "unsupported_model"):
        return f"This model is not available to this account ({suffix}). Refresh the model list and choose another."
    if code == "invalid_grant":
        return f"The ChatGPT sign-in is no longer valid ({suffix}). Reconnect your ChatGPT account."
    if code == "access_denied":
        return f"ChatGPT refused access ({suffix}). This account may not be allowed to share its plan with other apps."
    if status == 429:
        return f"ChatGPT plan rate limit or allowance reached ({suffix}). Stopped with no automatic switching."
    if status in (401, 403):
        return f"ChatGPT plan access refused ({suffix}). Reconnect; if it repeats, this account may not be eligible."
    detail = f" ({suffix})" if suffix else " without giving a reason"
    return f"ChatGPT plan request stopped{detail}. No fallback ran."


_MAX_OAUTH_ERROR_BYTES = 4096

_OAUTH_ERROR_CODES = frozenset(
    {
        "invalid_request",
        "invalid_client",
        "invalid_grant",
        "unauthorized_client",
        "unsupported_grant_type",
        "invalid_scope",
    }
)

_OAUTH_EXCHANGE_ERROR_MESSAGES = {
    "invalid_request": "OAuth token exchange failed: invalid_request (HTTP {status}). The sign-in request was rejected.",
    "invalid_client": "OAuth token exchange failed: invalid_client (HTTP {status}). The client registration was rejected.",
    "invalid_grant": "OAuth token exchange failed: invalid_grant (HTTP {status}). The authorization code was rejected; try signing in again with a fresh authorization.",
    "unauthorized_client": "OAuth token exchange failed: unauthorized_client (HTTP {status}). This client is not authorized for this sign-in method.",
    "unsupported_grant_type": "OAuth token exchange failed: unsupported_grant_type (HTTP {status}). This sign-in grant type is not supported.",
    "invalid_scope": "OAuth token exchange failed: invalid_scope (HTTP {status}). The requested sign-in scopes were rejected.",
}

_OAUTH_REFRESH_ERROR_MESSAGES = {
    "invalid_request": "OAuth token refresh failed: invalid_request (HTTP {status}). Reconnect your ChatGPT account.",
    "invalid_client": "OAuth token refresh failed: invalid_client (HTTP {status}). Reconnect your ChatGPT account.",
    "invalid_grant": "OAuth token refresh failed: invalid_grant (HTTP {status}). Reconnect your ChatGPT account.",
    "unauthorized_client": "OAuth token refresh failed: unauthorized_client (HTTP {status}). Reconnect your ChatGPT account.",
    "unsupported_grant_type": "OAuth token refresh failed: unsupported_grant_type (HTTP {status}). Reconnect your ChatGPT account.",
    "invalid_scope": "OAuth token refresh failed: invalid_scope (HTTP {status}). Reconnect your ChatGPT account.",
}


def _read_bounded_oauth_error_code(err: urllib.error.HTTPError) -> str | None:
    """Read a bounded JSON OAuth error body and return an exact allowlisted RFC 6749 code."""
    try:
        headers = getattr(err, "headers", None)
        if headers is not None:
            content_type = str(headers.get("Content-Type", "")).split(";", 1)[0].strip().lower()
            if content_type and content_type != "application/json" and not content_type.endswith("+json"):
                return None
        raw = err.read(_MAX_OAUTH_ERROR_BYTES + 1)
        if not raw or len(raw) > _MAX_OAUTH_ERROR_BYTES:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    code = data.get("error")
    if isinstance(code, str) and code in _OAUTH_ERROR_CODES:
        return code
    return None


def _oauth_token_http_error(
    err: urllib.error.HTTPError,
    *,
    operation: str,
    secrets_to_scrub: tuple[str, ...] = (),
) -> ProviderError:
    """Classify an OAuth token HTTPError with fixed allowlisted messages and status-only fallback."""
    status = err.code
    try:
        error_code = _read_bounded_oauth_error_code(err)
    finally:
        err.close()
    if operation == "refresh":
        messages = _OAUTH_REFRESH_ERROR_MESSAGES
        fallback = f"OAuth token refresh failed (HTTP {status})."
    else:
        messages = _OAUTH_EXCHANGE_ERROR_MESSAGES
        fallback = f"OAuth token exchange failed (HTTP {status})."
    message = messages[error_code].format(status=status) if error_code in messages else fallback
    return ProviderError(
        message,
        status=status,
        error_code=error_code,
        secrets_to_scrub=secrets_to_scrub,
    )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ProviderError(
            f"Refusing HTTP {code} redirect. Requests never follow redirects.",
            status=code,
        )


def _no_proxy_no_redirect_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


def _verify_resolves_to_loopback(host: str) -> None:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except OSError as exc:
            raise ValueError(f"Cannot resolve loopback host '{host}'.") from exc
        if not infos:
            raise ValueError(f"Loopback host '{host}' did not resolve to any address.")
        for info in infos:
            resolved = ipaddress.ip_address(info[4][0])
            if not resolved.is_loopback:
                raise ValueError(
                    f"Host '{host}' resolved to non-loopback address {resolved}. Remote hosts are blocked."
                )
        return
    if not ip.is_loopback:
        raise ValueError(f"Address {ip} is not a loopback address. Remote hosts are blocked.")


def validate_loopback_url(raw_url: str) -> str:
    """Allow only http(s) URLs whose literal host and DNS resolution stay strictly on loopback."""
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
    _verify_resolves_to_loopback(host)
    port_hint = f":{parsed.port}" if parsed.port else ""
    display_host = f"[{host}]" if ":" in host else host
    return f"{parsed.scheme}://{display_host}{port_hint}{parsed.path}".rstrip("/")


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padded = data + "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(padded.encode("ascii"))


def make_pkce_pair() -> tuple[str, str]:
    verifier = _b64url_encode(secrets.token_bytes(32))
    challenge = _b64url_encode(hashlib.sha256(verifier.encode("ascii")).digest())
    return verifier, challenge


def _jwk_to_public_key(jwk: dict, *, expected_alg: str):
    try:
        from cryptography.hazmat.primitives.asymmetric import ec, rsa
    except ImportError as exc:
        raise ProviderError(
            "ChatGPT sign-in requires the Python 'cryptography' package to verify ID tokens."
        ) from exc

    kty = jwk.get("kty")
    if expected_alg == "RS256" and kty == "RSA":
        n = int.from_bytes(_b64url_decode(jwk["n"]), "big")
        e = int.from_bytes(_b64url_decode(jwk["e"]), "big")
        return rsa.RSAPublicNumbers(e, n).public_key()
    if expected_alg == "ES256" and kty == "EC" and jwk.get("crv") == "P-256":
        x = int.from_bytes(_b64url_decode(jwk["x"]), "big")
        y = int.from_bytes(_b64url_decode(jwk["y"]), "big")
        return ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
    raise ProviderError(f"Signing key type {kty!r} is incompatible with algorithm {expected_alg!r}.")


def verify_id_token(
    id_token: str,
    *,
    jwks: dict,
    expected_issuer: str,
    expected_audience: str,
    expected_nonce: str,
    now: float | None = None,
    leeway: float = 60.0,
) -> dict:
    """Verify JWT signature (RS256/ES256), iss, aud, exp, nonce, and subject claim."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec, padding
        from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
    except ImportError as exc:
        raise ProviderError(
            "ChatGPT sign-in requires the Python 'cryptography' package to verify ID tokens."
        ) from exc

    parts = id_token.split(".")
    if len(parts) != 3:
        raise ProviderError("OAuth id_token is not a valid JWT.")
    header_b64, payload_b64, sig_b64 = parts
    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        signature = _b64url_decode(sig_b64)
    except Exception as exc:
        raise ProviderError("OAuth id_token could not be decoded.") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise ProviderError("OAuth id_token header and claims must be JSON objects.")

    alg = header.get("alg")
    if alg not in ("RS256", "ES256"):
        raise ProviderError(f"Unsupported or unsigned id_token algorithm: {alg!r}.")

    keys = jwks.get("keys") if isinstance(jwks, dict) else None
    if not isinstance(keys, list) or not keys:
        raise ProviderError("JWKS contains no verification keys.")
    kid = header.get("kid")
    candidates = [k for k in keys if not kid or k.get("kid") == kid]
    if not candidates:
        raise ProviderError("No matching signing key found in JWKS for id_token.")

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    verified = False
    for jwk in candidates:
        try:
            pub = _jwk_to_public_key(jwk, expected_alg=alg)
            if alg == "RS256":
                pub.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
            else:
                if len(signature) != 64:
                    raise InvalidSignature
                r = int.from_bytes(signature[:32], "big")
                s = int.from_bytes(signature[32:], "big")
                der_sig = encode_dss_signature(r, s)
                pub.verify(der_sig, signing_input, ec.ECDSA(hashes.SHA256()))
            verified = True
            break
        except (InvalidSignature, KeyError, ValueError, TypeError):
            continue
    if not verified:
        raise ProviderError("OAuth id_token signature verification failed.")

    iss = str(claims.get("iss", "")).rstrip("/")
    if iss != expected_issuer.rstrip("/"):
        raise ProviderError("OAuth id_token issuer does not match the authorization server.")

    aud = claims.get("aud")
    aud_list = aud if isinstance(aud, list) else [aud]
    if expected_audience not in aud_list:
        raise ProviderError("OAuth id_token audience does not match the issued client_id.")

    current = time.time() if now is None else now
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or isinstance(exp, bool) or exp + leeway < current:
        raise ProviderError("OAuth id_token is expired or missing expiry.")

    if not expected_nonce or claims.get("nonce") != expected_nonce:
        raise ProviderError("OAuth id_token nonce mismatch.")

    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        raise ProviderError("OAuth id_token is missing a subject claim.")

    return claims


class _CallbackResult:
    def __init__(self, expected_state: str):
        self.expected_state = expected_state
        self.done = Event()
        self.code: str | None = None
        self.state: str | None = None
        self.client_id: str | None = None
        self.resource: str | None = None
        self.error: str | None = None


def _start_loopback_callback(expected_state: str) -> tuple[HTTPServer, str, _CallbackResult]:
    result = _CallbackResult(expected_state)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != CALLBACK_PATH:
                self.send_error(404)
                return
            if result.done.is_set():
                self.send_error(409)
                return
            qs = urllib.parse.parse_qs(parsed.query)
            got_state = qs.get("state", [None])[0]
            result.state = got_state
            if got_state != result.expected_state:
                body = b"OAuth state mismatch. You can close this window."
                self.send_response(400)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                result.error = "OAuth state mismatch. Sign-in was aborted for safety."
                result.done.set()
                return
            result.code = qs.get("code", [None])[0]
            result.client_id = qs.get("client_id", [None])[0]
            result.resource = qs.get("resource", [None])[0]
            raw_error = qs.get("error", [None])[0]
            if raw_error:
                code = _safe_error_code(raw_error)
                if code == "access_denied":
                    result.error = (
                        "Sign-in was refused (access_denied). You may have cancelled it, or this account may not be "
                        "allowed to share its ChatGPT plan with other apps."
                    )
                else:
                    result.error = f"Sign-in was cancelled or refused ({code or 'no code given'})."
            body = b"Lecture Atlas received the sign-in response. You can close this window."
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            result.done.set()

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}{CALLBACK_PATH}", result


@dataclass(frozen=True)
class ChatGPTAuthConfig:
    auth_base: str = DEFAULT_OPENAI_AUTH_BASE
    api_base: str = DEFAULT_OPENAI_API_BASE
    client_name: str = CLIENT_NAME
    usage_url: str = DEFAULT_CHATGPT_USAGE_URL

    @property
    def resource(self) -> str:
        base = self.api_base.rstrip("/")
        return base if base.endswith("/v1") else f"{base}/v1"


class ChatGPTPlanClient:
    """Independent Sign in with ChatGPT (OSS PKCE) client for text-only Responses SSE."""

    def __init__(self, config: ChatGPTAuthConfig | None = None):
        self.config = config or ChatGPTAuthConfig()
        self.opener = _no_proxy_no_redirect_opener()
        self._jwks_cache: dict | None = None
        self._revocation_endpoint: str | None = None

    def discover(self) -> dict:
        url = self.config.auth_base.rstrip("/") + "/.well-known/openid-configuration"
        data = self._get_json(url)
        if isinstance(data.get("revocation_endpoint"), str):
            self._revocation_endpoint = data["revocation_endpoint"]
        return data

    def fetch_jwks(self) -> dict:
        if self._jwks_cache is not None:
            return self._jwks_cache
        jwks_url = self.config.auth_base.rstrip("/") + "/.well-known/jwks.json"
        try:
            disc = self.discover()
            if isinstance(disc.get("jwks_uri"), str):
                jwks_url = disc["jwks_uri"]
        except ProviderError:
            pass
        jwks = self._get_json(jwks_url)
        self._jwks_cache = jwks
        return jwks

    def build_authorize_url(
        self,
        *,
        redirect_uri: str,
        ext_agent_host_id: str,
        state: str,
        nonce: str,
        code_challenge: str,
        existing_client_id: str | None = None,
        id_token_hint: str | None = None,
    ) -> str:
        params = {
            "response_type": "code",
            "client_id": existing_client_id or DYNAMIC_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "scope": CHATGPT_SCOPES,
            "resource": self.config.resource,
            "ext_agent_host_id": ext_agent_host_id,
            "state": state,
            "nonce": nonce,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        if not existing_client_id:
            params["agent_name_hint"] = self.config.client_name
        elif id_token_hint:
            params["id_token_hint"] = id_token_hint
        query = urllib.parse.urlencode(params)
        return self.config.auth_base.rstrip("/") + f"/api/accounts/authorize?{query}"

    def wait_for_callback(
        self,
        callback_result: _CallbackResult,
        *,
        expected_client_id: str | None = None,
        timeout: float = 120.0,
    ) -> tuple[str, str, str]:
        if not callback_result.done.wait(timeout):
            raise ProviderError("Sign-in timed out before the browser returned.")
        if callback_result.error:
            raise ProviderError(callback_result.error)
        if not callback_result.code:
            raise ProviderError("OAuth callback did not include an authorization code.")

        got_client_id = callback_result.client_id
        if expected_client_id:
            if got_client_id and got_client_id != expected_client_id:
                raise ProviderError("OAuth callback returned a different client_id for this account.")
            client_id = expected_client_id
        else:
            if not got_client_id or got_client_id == DYNAMIC_CLIENT_ID:
                raise ProviderError("Initial sign-in callback did not include an issued client_id.")
            client_id = got_client_id

        expected_resource = self.config.resource
        if callback_result.resource and callback_result.resource.rstrip("/") != expected_resource:
            raise ProviderError("OAuth callback returned an unexpected resource URL.")
        return callback_result.code, client_id, expected_resource

    def exchange_code(
        self,
        *,
        client_id: str,
        code: str,
        redirect_uri: str,
        code_verifier: str,
        resource: str,
        expected_nonce: str,
        jwks: dict | None = None,
    ) -> tuple[dict, dict]:
        """Form-post PKCE code to /api/accounts/oauth/token; verify ID token and direct scope."""
        url = self.config.auth_base.rstrip("/") + "/api/accounts/oauth/token"
        tokens = self._post_form(
            url,
            {
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier,
                "resource": resource,
            },
            operation="exchange",
        )
        access_token = tokens.get("access_token")
        id_token = tokens.get("id_token")
        if not access_token or not isinstance(access_token, str):
            raise ProviderError("Token response did not include an access_token.")
        if not id_token or not isinstance(id_token, str):
            raise ProviderError("Sign-in did not verify your account identity (missing id_token).")

        keyset = jwks if jwks is not None else self.fetch_jwks()
        claims = verify_id_token(
            id_token,
            jwks=keyset,
            expected_issuer=self.config.auth_base,
            expected_audience=client_id,
            expected_nonce=expected_nonce,
        )

        raw_scope = str(tokens.get("scope", ""))
        scopes = tuple(s for s in raw_scope.split() if s)
        if REQUIRED_CHATGPT_SCOPE not in scopes:
            raise ProviderError(
                f"Signed in as {claims.get('email') or claims['sub']}, but this account did not grant "
                f"'{REQUIRED_CHATGPT_SCOPE}'. Plan mapping stays disabled."
            )

        raw_expires = tokens.get("expires_in", 3600)
        expires_in = float(raw_expires) if isinstance(raw_expires, (int, float)) and not isinstance(raw_expires, bool) else 3600.0
        secret_record = {
            "access_token": access_token,
            "refresh_token": str(tokens.get("refresh_token", "")),
            "id_token": id_token,
            "client_id": client_id,
            "resource": resource,
            "token_type": str(tokens.get("token_type", "Bearer")),
            "scope": raw_scope,
        }
        identity = {
            "sub": str(claims["sub"]),
            "client_id": client_id,
            "email": str(claims.get("email", "")),
            "name": str(claims.get("name", "")),
            "scopes": scopes,
            "plan": str(claims.get("plan_type", "eligible ChatGPT plan")),
            "expires_at": time.time() + max(0.0, expires_in),
        }
        return secret_record, identity

    def refresh_tokens(
        self,
        *,
        client_id: str,
        refresh_token: str,
        resource: str,
    ) -> tuple[dict, float, tuple[str, ...]]:
        """Rotate OAuth tokens before expiry using the account's issued client_id."""
        if not refresh_token:
            raise ProviderError("No refresh token available. Reconnect your ChatGPT account.")
        url = self.config.auth_base.rstrip("/") + "/api/accounts/oauth/token"
        tokens = self._post_form(
            url,
            {
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh_token,
                "resource": resource,
            },
            scrub=(refresh_token,),
            operation="refresh",
        )
        access_token = tokens.get("access_token")
        if not access_token or not isinstance(access_token, str):
            raise ProviderError("Token refresh did not return an access_token.")
        raw_scope = str(tokens.get("scope", ""))
        scopes = tuple(s for s in raw_scope.split() if s)
        raw_expires = tokens.get("expires_in", 3600)
        expires_in = float(raw_expires) if isinstance(raw_expires, (int, float)) and not isinstance(raw_expires, bool) else 3600.0
        new_refresh = tokens.get("refresh_token")
        updated = {
            "access_token": access_token,
            "refresh_token": str(new_refresh) if isinstance(new_refresh, str) and new_refresh else "",
            "client_id": client_id,
            "resource": resource,
            "token_type": str(tokens.get("token_type", "Bearer")),
            "scope": raw_scope,
        }
        return updated, time.time() + max(0.0, expires_in), scopes

    def revoke_refresh_token(self, *, client_id: str, refresh_token: str) -> tuple[bool, str]:
        """Attempt remote refresh-token revocation; report local-only outcome if unconfirmed."""
        if not refresh_token:
            return False, "No refresh token stored; removed locally only."
        endpoint = self._revocation_endpoint
        if not endpoint:
            try:
                disc = self.discover()
                endpoint = disc.get("revocation_endpoint")
            except ProviderError:
                endpoint = None
        if not endpoint:
            endpoint = self.config.auth_base.rstrip("/") + "/oauth/revoke"
        body = urllib.parse.urlencode(
            {
                "token": refresh_token,
                "token_type_hint": "refresh_token",
                "client_id": client_id,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            endpoint,
            data=body,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with self.opener.open(req, timeout=15) as resp:
                ok = resp.status == 200
            if ok:
                return True, "Remote session revoked."
            return False, f"Removed locally only; remote revocation returned HTTP {resp.status}."
        except urllib.error.HTTPError as err:
            code = err.code
            err.close()
            return False, f"Removed locally only; remote revocation was not confirmed (HTTP {code})."
        except (ProviderError, urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError):
            return False, "Removed locally only; remote revocation could not be reached."

    def fetch_models(self, access_token: str) -> dict[str, str]:
        """Fetch the list-visible models, {slug: display name} in server order, from the ChatGPT plan catalog."""
        url = self.config.resource + "/models"
        data = self._get_json(url, bearer_token=access_token)
        items = data.get("models")
        if not isinstance(items, list):
            raise ProviderError("Model catalog response was missing a 'models' array.")
        models = {
            m["slug"].strip(): str(m.get("display_name") or m["slug"]).strip()
            for m in items
            if isinstance(m, dict)
            and m.get("visibility") == "list"
            and isinstance(m.get("slug"), str)
            and m["slug"].strip()
        }
        if not models:
            raise ProviderError("No eligible list-visible models are available for this ChatGPT account.")
        return models

    def map_text_sse(
        self,
        access_token: str,
        preview: RedactedPreview,
        *,
        model: str,
        require_concepts: bool = True,
        timeout: float = 60,
    ) -> dict:
        """Call Responses API with input array, store=false, stream=true, requiring response.completed."""
        if not model or not model.strip():
            raise ProviderError("Select an eligible model before mapping with ChatGPT.")
        if preview.photos:
            raise ProviderError("ChatGPT plan (browser sign-in) sends transcript text only and cannot include note photos.")
        url = self.config.resource + "/responses"
        body = {
            "model": model.strip(),
            "store": False,
            "stream": True,
            "input": [
                {
                    "role": "user",
                    "content": preview.outgoing_text,
                }
            ],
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
            with self.opener.open(req, timeout=timeout) as resp:
                text = parse_responses_sse_stream(resp, secrets_to_scrub=(access_token,))
        except urllib.error.HTTPError as err:
            status = err.code
            code = _read_api_error_code(err)
            raise ProviderError(
                chatgpt_refusal(status, code), status=status, error_code=code or None, secrets_to_scrub=(access_token,)
            ) from None
        except ProviderError as err:
            raise ProviderError(
                str(err), status=err.status, secrets_to_scrub=(access_token,)
            ) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError, UnicodeError) as err:
            raise ProviderError(
                f"ChatGPT plan connection failed: {err}",
                secrets_to_scrub=(access_token,),
            ) from None

        return parse_model_json(text, "ChatGPT response", require_concepts=require_concepts)

    def _get_json(self, url: str, *, bearer_token: str | None = None) -> dict:
        headers = {"Accept": "application/json"}
        scrub = ()
        if bearer_token:
            headers["Authorization"] = f"Bearer {bearer_token}"
            scrub = (bearer_token,)
        req = urllib.request.Request(url, method="GET", headers=headers)
        try:
            with self.opener.open(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            status = err.code
            code = _read_api_error_code(err)
            message = chatgpt_refusal(status, code) if bearer_token else f"Request failed (HTTP {status})."
            raise ProviderError(message, status=status, error_code=code or None, secrets_to_scrub=scrub) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError, UnicodeError, json.JSONDecodeError, RecursionError) as err:
            raise ProviderError(f"Connection failed: {err}", secrets_to_scrub=scrub) from None
        if not isinstance(data, dict):
            raise ProviderError("Endpoint returned a non-object JSON payload.")
        return data

    def _post_form(
        self,
        url: str,
        fields: dict[str, str],
        *,
        scrub: tuple[str, ...] = (),
        operation: str = "exchange",
    ) -> dict:
        body = urllib.parse.urlencode(fields).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
        )
        try:
            with self.opener.open(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            raise _oauth_token_http_error(err, operation=operation, secrets_to_scrub=scrub) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError, UnicodeError, json.JSONDecodeError, RecursionError) as err:
            label = "OAuth refresh connection failed" if operation == "refresh" else "OAuth connection failed"
            raise ProviderError(f"{label}: {err}", secrets_to_scrub=scrub) from None
        if not isinstance(data, dict):
            raise ProviderError("OAuth endpoint returned a non-object JSON payload.")
        return data


def parse_responses_sse_stream(stream, *, secrets_to_scrub: tuple[str, ...] = ()) -> str:
    """Incrementally consume Responses SSE events and accept output only on response.completed."""
    chunks: list[str] = []
    completed_text: str | None = None
    event_name = ""
    completed = False

    for raw_line in stream:
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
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
        except (json.JSONDecodeError, RecursionError) as exc:
            raise ProviderError("Malformed JSON in SSE stream. Stopped cleanly.") from exc
        if not isinstance(data, dict):
            raise ProviderError("Malformed event payload in SSE stream. Stopped cleanly.")

        evt_type = event_name or str(data.get("type", ""))
        if evt_type in ("error", "response.failed") or data.get("type") in ("error", "response.failed"):
            err = data.get("error") or (data.get("response", {}).get("error") if isinstance(data.get("response"), dict) else None)
            code = _safe_error_code(err.get("code") if isinstance(err, dict) else data.get("code"))
            raise ProviderError(chatgpt_refusal(None, code), error_code=code or None, secrets_to_scrub=secrets_to_scrub)
        if evt_type == "response.incomplete" or data.get("type") == "response.incomplete":
            raise ProviderError(
                "ChatGPT stream stopped incomplete. Existing map was kept.",
                secrets_to_scrub=secrets_to_scrub,
            )
        if data.get("type") == "response.output_text.delta":
            delta = data.get("delta", "")
            if isinstance(delta, str):
                chunks.append(delta)
        elif data.get("type") == "response.output_text.done":
            text = data.get("text")
            if isinstance(text, str):
                completed_text = text
        elif evt_type == "response.completed" or data.get("type") == "response.completed":
            completed = True
            break

    if not completed:
        raise ProviderError("ChatGPT stream ended before response.completed. Existing map was kept.")

    final = completed_text if completed_text is not None else "".join(chunks)
    if not final.strip():
        raise ProviderError("ChatGPT stream completed without text output.")
    return final


def _claude_base_url(base_url: str | None) -> str:
    """Only the real Anthropic host over HTTPS, or a loopback address for disposable stand-ins, may receive a key."""
    if not base_url or base_url.rstrip("/") == DEFAULT_ANTHROPIC_API_BASE:
        return DEFAULT_ANTHROPIC_API_BASE
    return validate_loopback_url(base_url).rstrip("/")


class ClaudeAPIClient:
    """Anthropic Messages API over streaming SSE, text only, with no retries and no provider fallback."""

    def __init__(self, base_url: str | None = None):
        self.base_url = _claude_base_url(base_url)
        self.opener = _no_proxy_no_redirect_opener()

    def _headers(self, api_key: str, *, accept: str) -> dict:
        return {
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "Content-Type": "application/json",
            "Accept": accept,
        }

    @staticmethod
    def _http_message(code: int) -> str:
        if code in (401, 403):
            return f"Claude API key was refused (HTTP {code}). Check the key in AI Accounts."
        if code == 429:
            return "Claude API rate limit or spend limit reached (HTTP 429). Stopped with no automatic switching."
        if code == 529:
            return "Claude API is overloaded (HTTP 529). Stopped with no automatic switching; try again later."
        return f"Claude API request stopped (HTTP {code}). No fallback ran."

    def list_models(self, api_key: str) -> tuple[str, ...]:
        """Validate a key without sending any lecture text and return the model ids it can use."""
        req = urllib.request.Request(
            f"{self.base_url}/v1/models?limit=100",
            method="GET",
            headers=self._headers(api_key, accept="application/json"),
        )
        try:
            with self.opener.open(req, timeout=20) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            code = err.code
            err.close()
            raise ProviderError(self._http_message(code), status=code, secrets_to_scrub=(api_key,)) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError, UnicodeError, json.JSONDecodeError, RecursionError) as err:
            raise ProviderError(f"Claude API connection failed: {err}", secrets_to_scrub=(api_key,)) from None
        items = data.get("data") if isinstance(data, dict) else None
        ids = tuple(
            str(m["id"]).strip()
            for m in (items if isinstance(items, list) else [])
            if isinstance(m, dict) and isinstance(m.get("id"), str) and m["id"].strip()
        )
        if not ids:
            raise ProviderError("Claude API returned no usable models for this key.")
        return ids

    def write_document(
        self,
        api_key: str,
        preview: RedactedPreview,
        *,
        model: str,
        max_tokens: int = CLAUDE_MAX_OUTPUT_TOKENS,
        require_concepts: bool = False,
        timeout: float = 120,
    ) -> tuple[dict, dict]:
        """Send exactly the approved text as one user message and return (parsed JSON, token usage)."""
        if not model or not model.strip():
            raise ProviderError("Select a Claude model before writing notes.")
        if preview.photos:
            raise ProviderError("Claude (API key) sends transcript text only and cannot include note photos.")
        body = {
            "model": model.strip(),
            "max_tokens": int(max_tokens),
            "stream": True,
            "messages": [{"role": "user", "content": preview.outgoing_text}],
        }
        req = urllib.request.Request(
            f"{self.base_url}/v1/messages",
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers=self._headers(api_key, accept="text/event-stream"),
        )
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                text, usage = parse_claude_sse_stream(resp, secrets_to_scrub=(api_key,))
        except urllib.error.HTTPError as err:
            code = err.code
            err.close()
            raise ProviderError(self._http_message(code), status=code, secrets_to_scrub=(api_key,)) from None
        except ProviderError as err:
            raise ProviderError(str(err), status=err.status, secrets_to_scrub=(api_key,)) from None
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError, UnicodeError) as err:
            raise ProviderError(f"Claude API connection failed: {err}", secrets_to_scrub=(api_key,)) from None
        return parse_model_json(text, "Claude response", require_concepts=require_concepts), usage


def parse_claude_sse_stream(stream, *, secrets_to_scrub: tuple[str, ...] = ()) -> tuple[str, dict]:
    """Accept Claude output only after message_stop with a natural end, never a truncated reply."""
    chunks: list[str] = []
    stop_reason = ""
    stopped = False
    usage = {"input_tokens": 0, "output_tokens": 0}
    for raw_line in stream:
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line.startswith("data:"):
            continue
        raw = line.partition(":")[2].strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, RecursionError) as exc:
            raise ProviderError("Malformed JSON in Claude stream. Stopped cleanly.") from exc
        if not isinstance(data, dict):
            raise ProviderError("Malformed event payload in Claude stream. Stopped cleanly.")
        kind = data.get("type")
        if kind == "error":
            err = data.get("error")
            detail = err.get("message") if isinstance(err, dict) else "stream error"
            raise ProviderError(f"Claude stream stopped: {detail}", secrets_to_scrub=secrets_to_scrub)
        if kind == "message_start":
            msg_usage = (data.get("message") or {}).get("usage") if isinstance(data.get("message"), dict) else None
            if isinstance(msg_usage, dict):
                usage["input_tokens"] = int(msg_usage.get("input_tokens") or 0)
        elif kind == "content_block_delta":
            delta = data.get("delta")
            if isinstance(delta, dict) and delta.get("type") == "text_delta" and isinstance(delta.get("text"), str):
                chunks.append(delta["text"])
        elif kind == "message_delta":
            delta = data.get("delta")
            if isinstance(delta, dict) and isinstance(delta.get("stop_reason"), str):
                stop_reason = delta["stop_reason"]
            delta_usage = data.get("usage")
            if isinstance(delta_usage, dict):
                usage["output_tokens"] = int(delta_usage.get("output_tokens") or 0)
        elif kind == "message_stop":
            stopped = True
            break
    if not stopped:
        raise ProviderError("Claude stream ended before message_stop. Existing notes were kept.")
    if stop_reason == "max_tokens":
        raise ProviderError("Claude's reply hit the output limit and was cut off. Existing notes were kept.")
    if stop_reason == "refusal":
        raise ProviderError("Claude declined to write notes for this text. Existing notes were kept.")
    if stop_reason != "end_turn":
        raise ProviderError("Claude did not finish its reply normally, so it was not used. Existing notes were kept.")
    text = "".join(chunks)
    if not text.strip():
        raise ProviderError("Claude completed without text output.")
    return text, usage


# A JSON escape, or a lone backslash that starts none: a model that forgets to double a LaTeX backslash writes \\pi.
_JSON_BACKSLASH = re.compile(r'\\(u[0-9a-fA-F]{4}|["\\/bfnrt])|\\')


def parse_model_json(text: str, label: str, *, require_concepts: bool = True) -> dict:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    try:
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            data = json.loads(_JSON_BACKSLASH.sub(lambda m: m[0] if m[1] else "\\\\", stripped))
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ProviderError(f"{label} is not valid JSON.") from exc
    if not isinstance(data, dict):
        raise ProviderError(f"{label} must be a JSON object.")
    if require_concepts and not isinstance(data.get("concepts"), list):
        raise ProviderError(f"{label} must be a JSON object with a 'concepts' list.")
    return data
