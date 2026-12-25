"""Claude Code and Codex routes, run against stand-in `claude` and `codex` programs on a private PATH.

Intent (the person's words): "add Claude as the AI provider also. Make sure it's working. I don't want it to be like
some prompt pack", and "the Chatgpt plan should be able to use any model for it". The stand-ins print the shapes the
installed programs printed when run against loopback services; no real program, account or service is reached.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))

import synthetic_notes as sn
import test_cloud_notes as cloud

from lecture_atlas.__main__ import Desktop
from lecture_atlas.cloud_notes import (
    prepare_cloud_notes_preview,
    prepare_sample_test,
    run_cloud_notes,
    run_sample_test,
)
from lecture_atlas.library import Library
from lecture_atlas.local_cli import ClaudeCodeClient
from lecture_atlas.mapper import prepare_consent_preview, run_mapping
from lecture_atlas.providers import REQUIRED_CHATGPT_SCOPE, ChatGPTAuthConfig, ProviderError
from lecture_atlas.vault import AccountMeta, AccountVault, MemoryStore

STAND_IN = r'''#!@PYTHON@
import json, os, subprocess, sys, time
from pathlib import Path

home = Path(__file__).resolve().parent
plan = json.loads((home / "plan.json").read_text())
name = Path(__file__).name
argv = sys.argv[1:]


def record(**extra):
    with (home / "calls.jsonl").open("a") as log:
        log.write(json.dumps({"program": name, "argv": argv, "env": sorted(os.environ), "cwd": os.getcwd(),
                              "cwd_entries": os.listdir("."), **extra}) + "\n")


def answer(kind, text):
    """Notes take two requests; the second carries the checked topic list."""
    second = plan.get(kind + "_second")
    return second if second and "\n\nEXTRACTED TOPICS:" in text else plan[kind]


if name == "claude" and "auth" in argv:
    record()
    print(json.dumps(plan["claude_status"]))
elif name == "claude":
    text = sys.stdin.read()
    record(stdin=text)
    if plan.get("hang"):
        child = subprocess.Popen(["sleep", "60"])
        (home / "child.pid").write_text(str(child.pid))
        time.sleep(60)
    print(json.dumps(answer("claude_result", text)))
elif argv == ["app-server"]:
    record()
    for line in sys.stdin:
        request = json.loads(line)
        if request.get("method") == "account/read":
            print(json.dumps({"id": request["id"], "result": {"account": plan["codex_account"]}}), flush=True)
        elif request.get("method") == "model/list":
            print(json.dumps({"id": request["id"], "result": {"data": plan["codex_models"]}}), flush=True)
        elif "id" in request:
            print(json.dumps({"id": request["id"], "result": {}}), flush=True)
else:
    text = sys.stdin.read()
    record(stdin=text)
    for event in answer("codex_events", text):
        print(json.dumps(event))
'''

CLAUDE_PRO = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "pro"}
CODEX_MODELS = [
    {"id": "gpt-6-sol", "model": "gpt-6-sol", "displayName": "GPT-6 Sol", "hidden": False},
    {"id": "gpt-6-luna", "model": "gpt-6-luna", "displayName": "GPT-6 Luna", "hidden": False},
    {"id": "codex-internal", "model": "codex-internal", "displayName": "Internal", "hidden": True},
]
BILLING_VARIABLES = {
    "ANTHROPIC_API_KEY": "sk-ant-inherited", "ANTHROPIC_BASE_URL": "http://203.0.113.9", "OPENAI_API_KEY": "sk-inherited",
    "CLAUDE_CODE_USE_BEDROCK": "1", "AWS_BEARER_TOKEN_BEDROCK": "aws-inherited",
}


def claude_result(reply, **changes):
    result = {
        "type": "result", "subtype": "success", "is_error": False, "result": json.dumps(reply), "stop_reason": "end_turn",
        "modelUsage": {"claude-haiku-5-5": {"outputTokens": 12}, "claude-opus-5-6": {"outputTokens": 4000}},
    }
    result.update(changes)
    return result


def codex_events(reply, items=()):
    return [
        {"type": "thread.started", "thread_id": "t"}, {"type": "turn.started"}, *items,
        {"type": "item.completed", "item": {"id": "item_0", "type": "agent_message", "text": json.dumps(reply)}},
        {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}},
    ]


def alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except OSError:
        return False
    # A killed process is a zombie (Z) until reaped and reads as dead (X) while the reaper removes it.
    return state not in ("Z", "X")


class ProgramCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.codex_home = self.root / "codex-home"
        self.codex_home.mkdir()
        for name in ("claude", "codex"):
            path = self.bin / name
            path.write_text(STAND_IN.replace("@PYTHON@", sys.executable))
            path.chmod(0o755)
        self.plan = {
            "claude_status": CLAUDE_PRO, "codex_account": {"type": "chatgpt", "planType": "free"},
            "codex_models": CODEX_MODELS,
        }
        self.library = Library(self.root / "lib")
        self.lid, self.passages = sn.build_lecture(self.library)
        self.reply = sn.topic_reply(self.passages)
        self.plan["claude_result"] = claude_result(self.reply)
        self.plan["claude_result_second"] = claude_result(sn.notes_reply())
        self.plan["codex_events"] = codex_events(self.reply)
        self.plan["codex_events_second"] = codex_events(sn.notes_reply())
        self.save_plan()
        self.vault = AccountVault(self.root / "vault", store=MemoryStore())
        self.enterContext(mock.patch.dict(os.environ, {
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}", "HOME": str(self.root),
            "CODEX_HOME": str(self.codex_home), **BILLING_VARIABLES,
        }))

        self.events: list[tuple] = []
        self.desktop = object.__new__(Desktop)
        self.desktop.library = self.library
        self.desktop.vault = self.vault
        self.desktop.selection_epoch = 0
        self.desktop.notify = lambda event, value=None, **details: self.events.append((event, value))
        self.desktop._idle_notify = self.desktop.notify
        self.desktop._idle_notify_accounts = lambda: None

    def save_plan(self):
        (self.bin / "plan.json").write_text(json.dumps(self.plan))

    def calls(self, program):
        log = self.bin / "calls.jsonl"
        lines = log.read_text().splitlines() if log.exists() else []
        return [call for call in map(json.loads, lines) if call["program"] == program]

    def sends(self, program):
        return [call for call in self.calls(program) if "stdin" in call]

    def last(self, name):
        return next(value for event, value in reversed(self.events) if event == name)

    def write_notes(self, provider, **overrides):
        account = self.vault.get_account(provider)
        preview = prepare_cloud_notes_preview(
            self.library, self.lid, None, account_id=provider, provider=provider, model=account.model
        )
        args = dict(
            account_id=provider, redaction_options=None, approved_sha256=preview.sha256, expected_provider=provider,
            expected_model=account.model, sharing_confirmed=True,
        )
        args.update(overrides)
        return preview, run_cloud_notes(self.library, self.vault, self.lid, **args)

    def assert_no_billing_variables(self, call):
        self.assertEqual(sorted(set(call["env"]) & set(BILLING_VARIABLES)), [])


class ClaudePlanTests(ProgramCase):
    def setUp(self):
        super().setUp()
        self.desktop._handle_connect_claude_code()

    def test_claude_code_writes_the_document_from_exactly_the_approved_text(self):
        account = self.vault.get_account("claude_code")
        self.assertEqual((account.model, account.credential_backend), ("claude-opus-5-6", ""))
        preview, saved = self.write_notes("claude_code")
        first, send = self.sends("claude")
        self.assertEqual(first["stdin"], preview.outgoing_text)
        self.assertTrue(send["stdin"].startswith(preview.follow_up_instructions))
        self.assertEqual(first["argv"], send["argv"])
        argv = send["argv"]
        self.assertEqual(argv[:2], ["--setting-sources", ""])
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertIn("--safe-mode", argv)
        self.assertNotIn("--bare", argv)
        self.assertEqual(send["cwd_entries"], [])
        for call in self.calls("claude"):
            self.assert_no_billing_variables(call)
        self.assertEqual((saved["provider"], saved["model"]), ("claude_code", "claude-opus-5-6"))
        self.assertEqual(len(saved["document"]["topics"]), 2)
        self.assertIsNotNone(self.library.concept_map(self.lid))

    def test_claude_code_writes_a_plain_map(self):
        preview = prepare_consent_preview(
            self.library, self.lid, None, account_id="claude_code", provider="claude_code", model="claude-opus-5-6"
        )
        self.plan["claude_result"] = claude_result({"concepts": [
            {"title": "Opening", "spans": [{"passage_id": self.passages[0]["id"], "quote": self.passages[0]["text"]}]},
        ]})
        self.save_plan()
        saved = run_mapping(
            self.library, self.vault, self.lid, account_id="claude_code", redaction_options=None,
            approved_sha256=preview.sha256, expected_provider="claude_code", expected_model="claude-opus-5-6",
            sharing_confirmed=True,
        )
        self.assertEqual((saved["provider"], saved["verified_count"]), ("claude_code", 1))
        self.assertEqual(self.sends("claude")[0]["stdin"], preview.outgoing_text)

    def test_a_signed_out_or_non_plan_claude_code_is_sent_no_text(self):
        for label, status, says in (
            ("signed out", {"loggedIn": False, "authMethod": "none", "apiProvider": "firstParty"}, "signed out"),
            ("api key", {"loggedIn": True, "authMethod": "api_key", "apiProvider": "firstParty"}, "other than a Claude plan"),
            ("cloud", {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "bedrock", "subscriptionType": "pro"},
             "other than a Claude plan"),
        ):
            with self.subTest(label):
                self.plan["claude_status"] = status
                self.save_plan()
                with self.assertRaisesRegex(ProviderError, says):
                    self.write_notes("claude_code")
        self.assertEqual(self.sends("claude"), [])

    def test_a_missing_claude_code_says_so(self):
        (self.bin / "claude").unlink()
        with mock.patch.dict(os.environ, {"PATH": str(self.bin)}):
            self.desktop._handle_connect_claude_code()
        self.assertIn("Claude Code is not installed", self.last("account_error"))

    def test_claude_refusals_are_explained_and_keep_the_earlier_notes(self):
        _, first = self.write_notes("claude_code")
        for label, changes, says in (
            ("limit", {"is_error": True, "api_error_status": 429, "result": "You've hit your session limit"}, "plan limit was reached"),
            ("model", {"is_error": True, "api_error_status": 404, "result": "model not found"}, "not available on this Claude plan"),
            ("declined", {"stop_reason": "refusal"}, "declined to write"),
            ("cut off", {"is_error": True, "api_error": "max_output_tokens", "result": "stopped"}, "output limit"),
        ):
            with self.subTest(label):
                self.plan["claude_result"] = claude_result(self.reply, **changes)
                self.save_plan()
                with self.assertRaisesRegex(ProviderError, says):
                    self.write_notes("claude_code")
        self.assertEqual(self.library.study_notes(self.lid)["created_at"], first["created_at"])
        self.assertEqual(self.vault.get_account("claude_code").model, "claude-opus-5-6")

    def test_cancel_and_the_time_limit_stop_everything_claude_code_started(self):
        self.plan["hang"] = True
        self.save_plan()
        preview = prepare_consent_preview(
            self.library, self.lid, None, account_id="claude_code", provider="claude_code", model="claude-opus-5-6"
        )
        pid_file = self.bin / "child.pid"

        def cancel_once_running(cancel):
            deadline = time.monotonic() + 20
            while not (pid_file.exists() and pid_file.read_text()) and time.monotonic() < deadline:
                time.sleep(0.05)
            cancel.set()

        for label, says, error in (("cancel", "Cancelled", ValueError), ("time limit", "did not finish", ProviderError)):
            with self.subTest(label):
                pid_file.unlink(missing_ok=True)
                cancel = threading.Event()
                if label == "cancel":
                    threading.Thread(target=cancel_once_running, args=(cancel,), daemon=True).start()
                started = time.monotonic()
                with self.assertRaisesRegex(error, says):
                    ClaudeCodeClient().write(
                        preview, model="claude-opus-5-6", cancel_event=cancel, timeout=30 if label == "cancel" else 5
                    )
                self.assertLess(time.monotonic() - started, 30)
                child = int(pid_file.read_text())
                deadline = time.monotonic() + 5
                while alive(child) and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertFalse(alive(child), "the program's own child outlived the stop")


class CodexTests(ProgramCase):
    def setUp(self):
        super().setUp()
        self.desktop._handle_connect_codex()

    def test_codex_lists_the_accounts_own_models_on_any_plan_and_writes_the_document(self):
        account = self.vault.get_account("codex")
        self.assertEqual(account.model_names, {"gpt-6-sol": "GPT-6 Sol", "gpt-6-luna": "GPT-6 Luna"})
        self.assertEqual(account.usage_note, "ChatGPT free plan")
        self.desktop._handle_select_model("codex", "gpt-6-luna")
        (self.codex_home / "AGENTS.md").write_text("Prefer short answers.\n")

        preview, saved = self.write_notes("codex")

        self.assertIn(str(self.codex_home / "AGENTS.md"), preview.retention_note)
        first, send = self.sends("codex")
        self.assertEqual(first["stdin"], preview.outgoing_text)
        self.assertTrue(send["stdin"].startswith(preview.follow_up_instructions))
        # Each request gets its own empty folder; everything else is the same.
        first_argv, argv = ([a for a in call["argv"] if "lecture-atlas-codex-" not in a] for call in (first, send))
        self.assertEqual(first_argv, argv)
        for flag in ("--ephemeral", "--ignore-user-config", "--ignore-rules"):
            self.assertIn(flag, argv)
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-6-luna")
        self.assertIn("features.shell_tool=false", argv)
        self.assertIn('web_search="disabled"', argv)
        self.assertEqual(send["cwd_entries"], [])
        self.assertIn("CODEX_HOME", send["env"])
        for call in self.calls("codex"):
            self.assert_no_billing_variables(call)
        self.assertEqual((saved["provider"], saved["model"]), ("codex", "gpt-6-luna"))

    def test_a_send_after_codex_was_signed_in_with_a_key_sends_nothing(self):
        # Intent: the approved plan says a plan choice cannot become a key bill.
        self.plan["codex_account"] = {"type": "apiKey"}
        self.save_plan()
        with self.assertRaisesRegex(ProviderError, "other than a ChatGPT account"):
            self.write_notes("codex")
        self.assertEqual(self.sends("codex"), [])

    def test_a_reconnect_codex_recovers_from_keeps_the_reply(self):
        # Intent: "Make sure it's working"; Codex 0.179.0 writes an error event for errors it then retries.
        self.plan["codex_events"] = codex_events(self.reply, items=[{"type": "error", "message": "Reconnecting... 1/5"}])
        self.save_plan()
        _, saved = self.write_notes("codex")
        self.assertEqual(saved["provider"], "codex")

    def test_the_sample_test_with_no_chosen_model_sends_nothing(self):
        # Intent: the approved plan says to ask for a new pick and never switch silently.
        account = self.vault.get_account("codex")
        self.vault.update_models("codex", {"gpt-6-luna": "GPT-6 Luna"}, fetched_at=time.time() - 7200)
        preview = prepare_sample_test(self.vault.get_account("codex"))
        self.assertEqual(account.model, "gpt-6-sol")
        with self.assertRaisesRegex(ValueError, "Choose a model"):
            run_sample_test(self.vault, "codex", approved_sha256=preview.sha256)
        self.assertEqual(self.sends("codex"), [])

    def test_a_reply_after_codex_used_a_tool_is_thrown_away(self):
        self.plan["codex_events"] = codex_events(self.reply, items=[
            {"type": "item.completed", "item": {"id": "item_1", "type": "command_execution", "command": "cat notes"}},
        ])
        self.save_plan()
        with self.assertRaisesRegex(ProviderError, "tried to use a tool"):
            self.write_notes("codex")
        self.assertIsNone(self.library.study_notes(self.lid))

    def test_a_signed_out_or_key_signed_codex_is_refused(self):
        for label, account, says in (
            ("signed out", None, "signed out"), ("api key", {"type": "apiKey"}, "other than a ChatGPT account"),
        ):
            with self.subTest(label):
                self.plan["codex_account"] = account
                self.save_plan()
                self.desktop._handle_connect_codex()
                self.assertIn(says, self.last("account_error"))

    def test_a_chosen_model_that_is_no_longer_listed_is_never_switched_silently(self):
        self.desktop._handle_select_model("codex", "gpt-6-luna")
        self.plan["codex_models"] = [CODEX_MODELS[0]]
        self.save_plan()
        account = self.vault.get_account("codex")
        self.vault.update_models("codex", account.model_names, fetched_at=time.time() - 7200)
        with self.assertRaisesRegex(ProviderError, "gpt-6-luna\\) is no longer listed"):
            self.write_notes("codex")
        self.assertEqual(self.sends("codex"), [])
        self.assertEqual(self.vault.get_account("codex").model, "")
        self.desktop._handle_connect_codex()
        self.assertEqual(self.vault.get_account("codex").model, "gpt-6-sol")

    def test_refresh_clears_a_withdrawn_choice_and_says_so(self):
        self.desktop._handle_select_model("codex", "gpt-6-luna")
        self.plan["codex_models"] = [CODEX_MODELS[0]]
        self.save_plan()
        self.desktop._handle_refresh_models("codex")
        self.assertIn("gpt-6-luna is no longer listed", self.last("account_notice"))
        account = self.vault.get_account("codex")
        self.assertEqual((account.model, account.available_models), ("", ("gpt-6-sol",)))


class RefusedChatGPTPlanTests(ProgramCase):
    def test_an_ineligible_account_is_explained_without_repeating_the_server_text(self):
        body = json.dumps({"error": {"code": "subscription_sharing_user_not_eligible", "message": "private-server-text"}})

        class Refuse(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(403)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body.encode())

        server = ThreadingHTTPServer(("127.0.0.1", 0), Refuse)
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.vault.upsert_account(
            AccountMeta(id="chatgpt_plan", provider="chatgpt_plan", label="ChatGPT plan", status="connected",
                        billing_note="-", scopes=(REQUIRED_CHATGPT_SCOPE,), available_models=("gpt-6-luna",),
                        model="gpt-6-luna", expires_at=time.time() + 3600, client_id="c", models_fetched_at=time.time()),
            {"access_token": "t", "refresh_token": "r", "client_id": "c", "scope": REQUIRED_CHATGPT_SCOPE},
            select=True,
        )
        with self.assertRaisesRegex(ProviderError, "did not let this account share its ChatGPT plan") as raised:
            self.write_notes(
                "chatgpt_plan",
                chatgpt_config=ChatGPTAuthConfig(api_base=f"http://127.0.0.1:{server.server_port}"),
            )
        self.assertIn("subscription_sharing_user_not_eligible", str(raised.exception))
        self.assertNotIn("private-server-text", str(raised.exception) + self.vault.get_account("chatgpt_plan").last_error)


class KeyRouteMapTests(ProgramCase):
    def test_a_plain_map_above_the_key_cap_sends_nothing(self):
        self.vault.upsert_account(
            AccountMeta(id="claude_api", provider="claude_api", label="Claude", status="connected", billing_note="-",
                        available_models=(cloud.CLAUDE_MODEL,), model=cloud.CLAUDE_MODEL),
            {"api_key": cloud.CLAUDE_KEY},
            select=True,
        )
        preview = prepare_consent_preview(
            self.library, self.lid, None, account_id="claude_api", provider="claude_api", model=cloud.CLAUDE_MODEL
        )
        with cloud.StandIn(claude_reply=self.reply) as stand_in:
            with self.assertRaisesRegex(ValueError, "above your \\$0.01 cap"):
                run_mapping(
                    self.library, self.vault, self.lid, account_id="claude_api", redaction_options=None,
                    approved_sha256=preview.sha256, expected_provider="claude_api", expected_model=cloud.CLAUDE_MODEL,
                    sharing_confirmed=True, max_cost_usd="0.01", claude_base_url=stand_in.base,
                )
            self.assertEqual(stand_in.requests, [])

    def test_the_plain_map_review_shows_the_estimate_and_who_keeps_the_text(self):
        # Intent: the approved plan asks for estimates, and consent text saying who receives text and for how long.
        (self.codex_home / "AGENTS.md").write_text("Prefer short answers.\n")
        for provider, model in (("claude_api", cloud.CLAUDE_MODEL), ("codex", "gpt-6-luna")):
            self.desktop._handle_preview_consent(self.lid, None, 1, account_id=provider, provider=provider,
                                                 model=model, max_cost_usd="2")
        key, codex = [value for event, value in self.events if event == "consent_preview"]
        self.assertRegex(key["estimated_cost"], r"at most \$\d+\.\d\d .* Your cap for this lecture: \$2\.00\.")
        self.assertIn("Console organization's retention terms", key["retention_note"])
        self.assertIn(str(self.codex_home / "AGENTS.md"), codex["retention_note"])

    def test_saving_the_key_again_keeps_the_chosen_model(self):
        # Intent: the approved plan says never switch silently; the default model costs more than this choice.
        with cloud.StandIn() as stand_in:
            self.desktop.claude_base_url = stand_in.base
            self.desktop._handle_connect_claude(cloud.CLAUDE_KEY, "")
            self.desktop._handle_select_model("claude_api", "claude-sonnet-5-6")
            self.desktop._handle_connect_claude(cloud.CLAUDE_KEY, "")
        self.assertEqual(self.vault.get_account("claude_api").model, "claude-sonnet-5-6")


class RetiredPromptPackTests(ProgramCase):
    def test_an_old_prompt_pack_account_is_marked_retired_and_its_saved_map_still_opens(self):
        # Intent: the person chose to remove the Prompt Pack; what it saved earlier stays readable.
        self.vault.upsert_account(
            AccountMeta(id="prompt_pack", provider="prompt_pack", label="Claude Prompt Pack", status="connected",
                        billing_note="-"),
            select=True,
        )
        self.library.save_concept_map(
            self.lid, provider="prompt_pack", model="manual-import", consent_sha256="",
            data={"nodes": [{"title": "Kept", "spans": []}], "verified_count": 0, "flagged_count": 1},
        )
        payload = self.desktop.accounts_payload()
        self.assertEqual([account["retired"] for account in payload["accounts"]], [True])
        self.assertNotIn("prompt_pack", [entry["id"] for entry in payload["catalog"]])
        self.assertEqual(self.library.concept_map(self.lid)["nodes"][0]["title"], "Kept")


if __name__ == "__main__":
    unittest.main()
