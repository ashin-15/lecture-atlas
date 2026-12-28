"""Claude Code and Codex, run as installed programs on the person's own plan.

The app never opens either program's credential files: it asks the program itself whether it is signed in, and the
program sends the request. Every run is one text request in an empty folder. Claude Code is offered no tools. Codex
has no switch for its exec and wait tools, so they are still offered but cannot run, and a reply that used any tool is
thrown away.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from .providers import ProviderError
from .redaction import RedactedPreview
from .vault import scrub_secrets

CLI_TIMEOUT_SECONDS = 900.0
STATUS_TIMEOUT_SECONDS = 30.0
_POLL_SECONDS = 0.2
_MAX_DETAIL_CHARS = 200
# Keys, tokens, endpoints and cloud-provider switches. Any one of them could turn a plan run into a bill.
_STRIPPED_PREFIXES = (
    "ANTHROPIC_", "CLAUDE_CODE_", "CLAUDECODE", "OPENAI_", "CODEX_", "AWS_", "GOOGLE_", "GCLOUD_", "CLOUD_ML_",
    "VERTEX_", "AZURE_",
)
# Where each program keeps its own sign-in; dropping these would read a different account than the person's.
_KEPT_VARIABLES = ("CODEX_HOME",)

CLAUDE_SYSTEM_PROMPT = (
    "You write study material from the lecture transcript text in the user message. "
    "Reply with only the requested JSON."
)

# Codex refuses a name it does not know, failing the run. It still accepts the names it lists as removed.
_CODEX_FEATURES_OFF = (
    "shell_tool", "unified_exec", "code_mode_host", "plugins", "remote_plugin", "apps", "hooks", "multi_agent",
    "multi_agent_v2", "image_generation", "browser_use", "browser_use_external", "browser_use_full_cdp_access",
    "in_app_browser", "computer_use", "view_image", "goals", "sleep_tool", "tool_suggest", "shell_snapshot",
    "workspace_dependencies", "skill_mcp_dependency_install", "standalone_web_search", "request_permissions_tool",
)
_CODEX_SETTINGS = (
    'web_search="disabled"',
    'approval_policy="never"',
    "project_doc_max_bytes=0",
    "skills.include_instructions=false",
    "skills.bundled.enabled=false",
    "include_environment_context=false",
    "include_permissions_instructions=false",
    "include_collaboration_mode_instructions=false",
    "include_apps_instructions=false",
    # Models with sub-agents or questions back to the person offer those tools whatever the feature switches say.
    "agents.enabled=false",
    "tools.experimental_request_user_input.enabled=false",
    *(f"features.{name}=false" for name in _CODEX_FEATURES_OFF),
)
# Item types a tool-free run can produce. Anything else means Codex tried to act on this computer or the web.
_CODEX_QUIET_ITEMS = {"agent_message", "reasoning", "error"}


def plan_environment() -> dict[str, str]:
    return {
        name: value
        for name, value in os.environ.items()
        if name in _KEPT_VARIABLES or not name.startswith(_STRIPPED_PREFIXES)
    }


def find_program(name: str, label: str) -> str:
    found = shutil.which(name)
    if not found:
        # A window opened from the applications menu often has a PATH without the per-user install folder.
        local = Path.home() / ".local" / "bin" / name
        if local.is_file() and os.access(local, os.X_OK):
            found = str(local)
    if not found:
        raise ProviderError(
            f"{label} is not installed on this computer. Install it, sign in once, then try again. "
            "Lecture Atlas does not install it for you."
        )
    return found


def codex_instructions_file() -> Path | None:
    """The person's global Codex instructions, which Codex sends with every request and offers no switch for."""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    for name in ("AGENTS.override.md", "AGENTS.md"):
        path = home / name
        try:
            if path.stat().st_size > 0:
                return path
        except OSError:
            continue
    return None


def _kill_group(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _run(command: list[str], *, label: str, stdin_text: str, cwd: str, cancel_event, timeout: float) -> tuple[int, str, str]:
    """Run one program in its own process group, so cancel and the time limit stop everything it started."""
    try:
        process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd,
            env=plan_environment(), text=True, encoding="utf-8", errors="replace", start_new_session=True,
        )
    except OSError as error:
        raise ProviderError(f"{label} could not be started: {error}") from None
    deadline = time.monotonic() + timeout
    pending: str | None = stdin_text
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise ValueError(f"Cancelled. {label} was stopped and existing notes were kept.")
            if time.monotonic() > deadline:
                raise ProviderError(
                    f"{label} did not finish within {int(timeout // 60) or 1} minutes, so it was stopped. "
                    "Existing notes were kept."
                )
            try:
                out, err = process.communicate(pending, timeout=_POLL_SECONDS)
                return process.returncode, out, err
            except subprocess.TimeoutExpired:
                # communicate keeps the unsent input itself and refuses it a second time.
                pending = None
    finally:
        _kill_group(process)
        if process.poll() is None:
            process.wait()
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream and not stream.closed:
                try:
                    stream.close()
                except OSError:
                    pass


def _detail(text: object) -> str:
    return scrub_secrets(" ".join(str(text or "").split()))[:_MAX_DETAIL_CHARS]


# ---------------------------------------------------------------------------------------------------------------
# Claude Code
# ---------------------------------------------------------------------------------------------------------------


class ClaudeCodeClient:
    label = "Claude Code"

    def _command(self, *args: str) -> list[str]:
        # No user, project or local settings: a settings file can name its own API key helper or endpoint, which
        # would replace the person's plan even under --safe-mode.
        return [find_program("claude", self.label), "--setting-sources", "", *args]

    def plan(self) -> str:
        """Return the plan name only when Claude Code is signed in with a Claude plan."""
        with tempfile.TemporaryDirectory(prefix="lecture-atlas-claude-") as scratch:
            _, out, _ = _run(
                self._command("auth", "status", "--json"), label=self.label, stdin_text="", cwd=scratch,
                cancel_event=None, timeout=STATUS_TIMEOUT_SECONDS,
            )
        try:
            state = json.loads(out)
        except json.JSONDecodeError:
            state = None
        if not isinstance(state, dict):
            raise ProviderError("Claude Code did not report its sign-in state. Update Claude Code and try again.")
        if state.get("loggedIn") is not True:
            raise ProviderError("Claude Code is signed out. Run 'claude' in a terminal, sign in, then try again.")
        plan = state.get("subscriptionType")
        if state.get("authMethod") != "claude.ai" or state.get("apiProvider") != "firstParty" or not plan:
            raise ProviderError(
                "Claude Code is signed in with something other than a Claude plan (an API key or a cloud provider). "
                "Sign in to it with your Claude account, or use Claude (API key) here."
            )
        return str(plan)

    def write(self, preview: RedactedPreview, *, model: str, cancel_event=None, timeout: float = CLI_TIMEOUT_SECONDS) -> tuple[str, str]:
        """Send exactly the approved text (plus ticked photos in stream-json) and return (reply text, model that replied)."""
        self.plan()
        if preview.photos:
            content: list[dict] = [{"type": "text", "text": preview.outgoing_text}]
            for photo in preview.photos:
                try:
                    data = base64.b64encode(Path(photo.path).read_bytes()).decode("ascii")
                except OSError as error:
                    raise ProviderError(f"Could not read Photo {photo.number} to send it. Existing notes were kept.") from error
                content.append({"type": "text", "text": f"Photo {photo.number}:"})
                content.append(
                    {
                        "type": "image",
                        "source": {"type": "base64", "media_type": "image/jpeg", "data": data},
                    }
                )
            stdin_text = json.dumps({"type": "user", "message": {"role": "user", "content": content}}) + "\n"
            format_args = ("--input-format", "stream-json", "--output-format", "stream-json", "--verbose")
        else:
            stdin_text = preview.outgoing_text
            format_args = ("--output-format", "json")
        command = self._command(
            "-p", "--safe-mode", "--tools", "", "--strict-mcp-config", "--no-session-persistence",
            "--system-prompt", CLAUDE_SYSTEM_PROMPT, "--model", model, *format_args,
        )
        with tempfile.TemporaryDirectory(prefix="lecture-atlas-claude-") as scratch:
            code, out, err = _run(
                command, label=self.label, stdin_text=stdin_text, cwd=scratch,
                cancel_event=cancel_event, timeout=timeout,
            )
        return parse_claude_code_result(code, out, err, model=model)


def parse_claude_code_result(code: int, out: str, err: str, *, model: str) -> tuple[str, str]:
    result = None
    for line in reversed(out.strip().splitlines()):
        try:
            candidate = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict) and candidate.get("type") == "result":
            result = candidate
            break
    if result is None:
        raise ProviderError(
            f"Claude Code stopped without a result (exit {code}). {_detail(err)} Existing notes were kept."
        )
    # subtype reads "success" on failures too, so is_error is the field that decides.
    if result.get("is_error") is not False:
        raise ProviderError(_claude_failure(result, model), status=result.get("api_error_status"))
    stop = result.get("stop_reason")
    if stop == "refusal":
        raise ProviderError("Claude declined to write notes for this text. Existing notes were kept.")
    if stop == "max_tokens":
        raise ProviderError("Claude's reply hit the output limit and was cut off. Existing notes were kept.")
    text = result.get("result")
    if not isinstance(text, str) or not text.strip():
        raise ProviderError("Claude Code finished without any text. Existing notes were kept.")
    usage = result.get("modelUsage")
    replied = model
    if isinstance(usage, dict) and usage:
        # Claude Code can use a second, small model for side work; the writer is the one with the most output.
        replied = max(usage, key=lambda name: (usage[name] or {}).get("outputTokens", 0))
    return text, str(replied)


def _claude_failure(result: dict, model: str) -> str:
    status = result.get("api_error_status")
    said = _detail(result.get("result"))
    if result.get("api_error") == "no_credential":
        return "Claude Code is signed out. Run 'claude' in a terminal, sign in, then try again."
    if status in (401, 403):
        return f"Claude refused the Claude Code sign-in (HTTP {status}). Sign in again in Claude Code."
    if status == 429 or "usage limit" in said.lower() or "session limit" in said.lower():
        return f"Your Claude plan limit was reached. Claude Code said: {said}. Nothing was switched; try again later."
    if status == 404:
        return f"The model {model} is not available on this Claude plan. Choose another model in AI Accounts."
    if status == 529:
        return "Claude is overloaded (HTTP 529). Nothing was switched; try again later."
    if result.get("api_error") == "max_output_tokens":
        return "Claude's reply hit the output limit and was cut off. Existing notes were kept."
    return f"Claude Code could not write the reply. It said: {said} Existing notes were kept."


# ---------------------------------------------------------------------------------------------------------------
# Codex
# ---------------------------------------------------------------------------------------------------------------


class CodexClient:
    label = "Codex"

    def account_and_models(self) -> tuple[str, dict[str, str]]:
        """Return (ChatGPT plan name, {model: display name}) from Codex's own app server."""
        requests = [
            {"id": 1, "method": "initialize",
             "params": {"clientInfo": {"name": "lecture-atlas", "title": "Lecture Atlas", "version": "1"}}},
            {"method": "initialized"},
            {"id": 2, "method": "account/read", "params": {}},
            {"id": 3, "method": "model/list", "params": {}},
        ]
        replies = self._ask(requests, wanted={2, 3})
        account = replies[2].get("account")
        if not account:
            raise ProviderError("Codex is signed out. Run 'codex login' in a terminal, then try again.")
        if not isinstance(account, dict) or account.get("type") != "chatgpt":
            raise ProviderError(
                "Codex is signed in with something other than a ChatGPT account (an API key or a cloud provider). "
                "Run 'codex login' and choose Sign in with ChatGPT."
            )
        listed = replies[3].get("data")
        models = {
            str(entry["model"]): str(entry.get("displayName") or entry["model"])
            for entry in (listed if isinstance(listed, list) else [])
            if isinstance(entry, dict) and entry.get("model") and not entry.get("hidden")
        }
        if not models:
            raise ProviderError("Codex listed no models for this account.")
        return str(account.get("planType") or "ChatGPT"), models

    def _ask(self, requests: list[dict], *, wanted: set[int], timeout: float = STATUS_TIMEOUT_SECONDS) -> dict[int, dict]:
        """The app server stays open after answering, so read until every wanted reply arrived and then stop it."""
        command = [find_program("codex", self.label), "app-server"]
        with tempfile.TemporaryDirectory(prefix="lecture-atlas-codex-") as scratch, \
                tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as replies_file:
            try:
                process = subprocess.Popen(
                    command, stdin=subprocess.PIPE, stdout=replies_file, stderr=subprocess.DEVNULL, cwd=scratch,
                    env=plan_environment(), text=True, start_new_session=True,
                )
            except OSError as error:
                raise ProviderError(f"Codex could not be started: {error}") from None
            replies: dict[int, dict] = {}
            try:
                try:
                    process.stdin.write("".join(json.dumps(request) + "\n" for request in requests))
                    process.stdin.flush()
                except OSError:
                    pass
                deadline = time.monotonic() + timeout
                while not wanted <= replies.keys():
                    finished = process.poll() is not None
                    replies_file.seek(0)
                    for line in replies_file.read().splitlines():
                        try:
                            message = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if isinstance(message, dict) and message.get("id") in wanted:
                            if "error" in message:
                                raise ProviderError(f"Codex could not report its account: {_detail(message['error'])}")
                            replies[message["id"]] = message.get("result") or {}
                    if wanted <= replies.keys():
                        break
                    if finished or time.monotonic() > deadline:
                        raise ProviderError("Codex did not report its account and models. Update Codex and try again.")
                    time.sleep(_POLL_SECONDS)
            finally:
                _kill_group(process)
                process.wait()
                try:
                    process.stdin.close()
                except OSError:
                    pass
        return replies

    def write(self, preview: RedactedPreview, *, model: str, cancel_event=None, timeout: float = CLI_TIMEOUT_SECONDS) -> tuple[str, str]:
        """Send exactly the approved text (plus ticked photos via --image=<file>) and return (reply text, model asked for)."""
        with tempfile.TemporaryDirectory(prefix="lecture-atlas-codex-") as scratch:
            command = [
                find_program("codex", self.label), "exec", "--ephemeral", "--ignore-user-config", "--ignore-rules",
                "--skip-git-repo-check", "--sandbox", "read-only", "--json", "-C", scratch, "-m", model,
            ]
            for setting in _CODEX_SETTINGS:
                command += ["-c", setting]
            for photo in preview.photos:
                staged = Path(scratch) / f"photo-{photo.number}.jpg"
                try:
                    shutil.copyfile(photo.path, staged)
                except OSError as error:
                    raise ProviderError(f"Could not read Photo {photo.number} to send it. Existing notes were kept.") from error
                # Equals sign is required so Codex does not consume the trailing '-' prompt marker as an image path.
                command.append(f"--image={staged}")
            command.append("-")
            code, out, err = _run(
                command, label=self.label, stdin_text=preview.outgoing_text, cwd=scratch,
                cancel_event=cancel_event, timeout=timeout,
            )
        return parse_codex_events(code, out, err, model=model), model


def parse_codex_events(code: int, out: str, err: str, *, model: str) -> str:
    text = ""
    completed = failed = False
    failure = ""
    for line in out.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        kind = str(event.get("type", ""))
        if kind.startswith("item."):
            item = event.get("item") if isinstance(event.get("item"), dict) else {}
            if item.get("type") not in _CODEX_QUIET_ITEMS:
                raise ProviderError(
                    "Codex tried to use a tool, so its reply was thrown away. Existing notes were kept."
                )
            if kind == "item.completed" and item.get("type") == "agent_message":
                text = str(item.get("text", ""))
        elif kind == "turn.completed":
            completed = True
        elif kind == "turn.failed":
            failed = True
            error = event.get("error")
            failure = str(error.get("message", "") if isinstance(error, dict) else error)
        elif kind == "error":
            # Codex also writes this for errors it goes on to retry, so it only words a failure and never decides one.
            failure = failure or str(event.get("message", ""))
    if failed or not completed or code != 0:
        raise ProviderError(_codex_failure(failure or err, model, code))
    if not text.strip():
        raise ProviderError("Codex finished without any text. Existing notes were kept.")
    return text


def _codex_failure(said: str, model: str, code: int) -> str:
    lowered = said.lower()
    if "usage limit" in lowered or "429" in lowered:
        return f"Your ChatGPT plan's Codex limit was reached. Codex said: {_detail(said)} Nothing was switched."
    if "401" in lowered or "unauthorized" in lowered or "not logged in" in lowered:
        return "ChatGPT refused the Codex sign-in. Run 'codex login' in a terminal, then try again."
    if "model" in lowered and any(part in lowered for part in ("not supported", "not_supported", "not found", "does not exist")):
        return (
            f"The model {model} is not available to this Codex account. "
            "Refresh the model list in AI Accounts and choose another."
        )
    return f"Codex could not write the reply (exit {code}). It said: {_detail(said)} Existing notes were kept."
