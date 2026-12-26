"""The real account and consent dialogs, driven in a browser against the app's own message handlers.

Intent: the spending cap a person sees and edits is the one that reaches the app, an unusable cap sends
nothing, the cap's label and field sit on their own line below the redaction field (a layout bug fix),
after a failed second request a retry with the identical approval sends only that one and the dialog says so
(requested),
the AI accounts window shows cost and privacy before an account connects and keeps a typed key and focus when an
account update redraws it (requested with the simpler window), and each selected provider's route can finish. Everything is synthetic and every provider is a disposable
loopback stand-in; the page runs headless Chromium with a stub for the desktop bridge.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import deque
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))

import synthetic_notes as sn
import test_cloud_notes as cloud

import lecture_atlas.server as srv
from lecture_atlas.__main__ import Desktop
from lecture_atlas.library import Library
from lecture_atlas.providers import REQUIRED_CHATGPT_SCOPE, ChatGPTAuthConfig, provider_info
from lecture_atlas.redaction import NOTES_INSTRUCTIONS
from lecture_atlas.vault import AccountMeta, AccountVault, MemoryStore

JOURNEY_ACTIONS = {
    "accounts_state", "connect_claude", "preview_sample_test", "run_sample_test", "preview_notes_consent",
    "run_study_notes", "select_account", "toggle_checklist", "last_read",
}

# WebKit delivers page messages, and GLib delivers events, one at a time and in order. Overlapping requests here
# would let an older account list replace a newer one, which the app never does.
BRIDGE_STUB = """
let bridgeQueue = Promise.resolve();
window.webkit = {messageHandlers: {library: {postMessage(text) {
  bridgeQueue = bridgeQueue.then(() => fetch('__bridge', {method: 'POST', body: text}));
}}}};
(async () => {
  for (;;) {
    const events = await (await fetch('__events')).json();
    for (const event of events) window.receive(event);
    await new Promise(r => setTimeout(r, 40));
  }
})();
"""

# The page script is one classic script, so the driver sees the same top-level names the app does.
DRIVER = """
;(async () => {
  const wait = async (check, what) => {
    for (let i = 0; i < 400; i++) {
      if (check()) return;
      await new Promise(r => setTimeout(r, 50));
    }
    throw new Error('timed out waiting for ' + what);
  };
  const expect = (ok, what) => { if (!ok) throw new Error('expected ' + what); };
  const note = (name, value) => fetch('__log', {method: 'POST', body: JSON.stringify({name, value})});
  const type = (input, value) => { input.value = value; input.dispatchEvent(new Event('input', {bubbles: true})); };
  const previewShown = () => !$('#notes-consent-preview').textContent.startsWith('Loading') && notesPreview;
  const reopenConsent = async () => {
    $('#open-mapper').click();
    await wait(() => notesConsentDialog.open && previewShown(), 'the consent preview');
  };
  try {
    await wait(() => !$('#open-mapper').disabled && !$('#open-accounts').disabled && chapter, 'the library');
    await openChapter(%(lecture)d);
    await wait(() => chapter && chapter.id === %(lecture)d, 'the synthetic lecture');

    const press = key => document.querySelector(`[data-key="${key}"]`).click();
    $('#open-accounts').click();
    await wait(() => document.querySelector('[data-key="add"]'), 'Add account');
    press('add');
    press('choice:claude_api');
    await note('before_connecting', $('#provider-grid').innerText);
    type($('#claude-key'), %(key)s);
    $('#claude-key').focus();
    renderAccounts();
    await note('key_survives_redraw', [$('#claude-key').value === %(key)s, document.activeElement === $('#claude-key')]);
    press('connect:claude_api');
    await wait(() => $('#account-feedback').textContent.includes('Claude key checked'), 'the key check');
    await wait(() => accountState.selected_id === 'claude_api', 'the Claude selection');
    press('details:claude_api');
    $('#sample-test').click();
    await wait(() => $('#sample-test') && $('#sample-test').textContent.startsWith('Send sample'), 'the sample cost');
    $('#sample-test').click();
    await wait(() => $('#account-feedback').textContent.includes('Sample test passed'), 'the sample test');
    $('#close-accounts').click();

    await reopenConsent();
    expect(!$('#notes-cap-row').hidden, 'the cap row for Claude');
    await note('default_cap', $('#notes-cap').value);
    await note('both_requests_shown', [$('#notes-consent-preview').textContent, $('#notes-second-preview').textContent]);
    const box = selector => $(selector).getBoundingClientRect();
    await note('cap_row_below_redaction', box('#notes-cap-row').top >= box('#nred-custom').bottom);
    await note('cap_field_beside_label', (() => {
      const label = document.createRange();
      label.selectNodeContents($('#notes-cap-row').firstChild);
      const text = label.getBoundingClientRect();
      return box('#notes-cap').left >= text.right && box('#notes-cap').top < text.bottom;
    })());

    for (const bad of ['', '-1']) {
      type($('#notes-cap'), bad);
      await wait(() => $('#notes-feedback').classList.contains('error') && !$('#notes-feedback').hidden, 'the cap refusal');
      $('#confirm-notes-sharing').checked = true;
      $('#confirm-notes-sharing').dispatchEvent(new Event('change'));
      await note('approve_disabled_for_' + JSON.stringify(bad), $('#approve-notes').disabled);
      $('#approve-notes').click();
    }

    type($('#notes-cap'), '2.5');
    await wait(() => previewShown(), 'the preview for the edited cap');
    $('#confirm-notes-sharing').checked = true;
    $('#confirm-notes-sharing').dispatchEvent(new Event('change'));
    await wait(() => !$('#approve-notes').disabled, 'the approve button');
    const retryNote = () => [!$('#notes-first-kept').hidden, $('#notes-two-requests').hidden, $('#notes-first-title').textContent];
    await note('before_failure', retryNote());
    $('#approve-notes').click();
    await wait(() => !$('#notes-first-kept').hidden, 'the retry note');
    await note('after_failure', [...retryNote(), $('#notes-feedback').classList.contains('error') && !$('#notes-feedback').hidden]);
    $('#cancel-notes-consent').click();
    await reopenConsent();
    await note('reopened', retryNote());
    type($('#notes-cap'), '2.5');
    await wait(() => previewShown(), 'the preview for the edited cap again');
    $('#confirm-notes-sharing').checked = true;
    $('#confirm-notes-sharing').dispatchEvent(new Event('change'));
    await wait(() => !$('#approve-notes').disabled, 'the retry button');
    $('#approve-notes').click();
    await wait(() => !notesConsentDialog.open && currentNotes && currentNotes.provider === 'claude_api', 'the Claude notes');

    $('#open-accounts').click();
    await wait(() => [...document.querySelectorAll('.account-row')].length === 2, 'both accounts');
    press('pick:chatgpt_plan');
    await wait(() => accountState.selected_id === 'chatgpt_plan', 'the ChatGPT selection');
    $('#close-accounts').click();

    await reopenConsent();
    await note('chatgpt_cap_row_hidden', $('#notes-cap-row').hidden);
    $('#confirm-notes-sharing').checked = true;
    $('#confirm-notes-sharing').dispatchEvent(new Event('change'));
    await wait(() => !$('#approve-notes').disabled, 'the approve button for ChatGPT');
    $('#approve-notes').click();
    await wait(() => !notesConsentDialog.open && currentNotes.provider === 'chatgpt_plan', 'the ChatGPT notes');
    await note('finished', true);
  } catch (error) {
    await note('failed', String(error && error.message || error));
  }
  await fetch('__done', {method: 'POST', body: ''});
})();
"""


class FakeResult:
    def __init__(self, text):
        self.text = text

    def get_js_value(self):
        return self

    def to_string(self):
        return self.text


@unittest.skipUnless(shutil.which("chromium"), "needs a Chromium browser")
class AccountAndConsentDialogJourney(unittest.TestCase):
    def test_cap_edits_reach_the_app_and_each_selected_provider_finishes(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        library = Library(root / "lib")
        lecture_id, passages = sn.build_lecture(library)
        full = sn.full_reply(passages)
        unusable = [{"title": "Partial"}]

        def reply(body):
            answer = full(body)
            # Only the lecture's first answer to request 2 fails.
            return unusable.pop() if "main_topic" not in answer and unusable else answer

        marker = passages[0]["text"]
        lecture_words = passages[1]["text"]

        vault = AccountVault(root / "vault", store=MemoryStore())
        vault.upsert_account(
            AccountMeta(id="chatgpt_plan", provider="chatgpt_plan", label="ChatGPT plan", status="connected",
                        billing_note="Plan allowance", scopes=(REQUIRED_CHATGPT_SCOPE,), available_models=("synthetic-gpt",),
                        model="synthetic-gpt", expires_at=time.time() + 3600, client_id="synthetic-client", models_fetched_at=time.time()),
            {"access_token": "synthetic-access-token", "refresh_token": "r", "client_id": "synthetic-client",
             "scope": REQUIRED_CHATGPT_SCOPE},
            select=False,
        )

        def pick(lecture_reply, sample_reply):
            return lambda body: (lecture_reply if lecture_words in json.dumps(body) else sample_reply)(body)

        sample = cloud.SampleTestTests.sample_reply(None)

        events: deque = deque()
        sent: list[dict] = []
        logged: dict = {}
        finished = threading.Event()
        desktop = object.__new__(Desktop)
        for name, value in dict(
            library=library, vault=vault, pending=None, job=None, import_thread=None, map_busy=False, notes_busy=False,
            delete_busy=False, rename_busy=False, login_busy=False, disconnect_busy=False, _closing=False,
            _signin_seq=0, _pending_signin=None, selection_epoch=0, _disconnect_epochs={},
            first_replies={},
            _critical_threads=set(),
        ).items():
            setattr(desktop, name, value)
        desktop._notes_cancel = threading.Event()
        desktop._map_cancel = threading.Event()
        desktop._signin_lock = threading.Lock()
        desktop._critical_lock = threading.Lock()
        from concurrent.futures import ThreadPoolExecutor

        desktop._account_executor = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(desktop._account_executor.shutdown, wait=True)
        desktop.notify = lambda event, value=None, **details: events.append(dict(event=event, value=value, **details))
        desktop._idle_notify = desktop.notify
        # Read when delivered, as the app does on its main thread, so a slower thread cannot queue an old list last.
        desktop._idle_notify_accounts = lambda: events.append(lambda: dict(event="accounts", value=desktop.accounts_payload()))
        desktop.view = mock.Mock()

        class Bridge(srv.Handler):
            def route(self):
                """The test routes live under the per-launch prefix on the launch host, like every other route."""
                path = self.path.split("?", 1)[0]
                if self.headers.get("Host") != self.server.host or not path.startswith(self.server.prefix):
                    return None
                return path.removeprefix(self.server.prefix)

            def do_GET(self):
                if self.route() == "__events":
                    drained = []
                    while events:
                        event = events.popleft()
                        drained.append(event() if callable(event) else event)
                    return self.reply("application/json", json.dumps(drained).encode())
                super().do_GET()

            def do_POST(self):
                route = self.route()
                if route is None:
                    return self.send_error(404)
                body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
                if route == "__bridge":
                    message = json.loads(body)
                    sent.append(message)
                    # Anything that could open a real browser or sign-in stays unreachable from this page.
                    if message.get("action") in JOURNEY_ACTIONS:
                        desktop.message(None, FakeResult(body))
                elif route == "__log":
                    entry = json.loads(body)
                    logged[entry["name"]] = entry["value"]
                elif route == "__done":
                    finished.set()
                self.reply("application/json", b"{}")

        web = root / "web"
        shutil.copytree(srv.WEB, web)
        (web / "app.js").write_text(BRIDGE_STUB + (web / "app.js").read_text() + DRIVER % {"key": json.dumps(cloud.CLAUDE_KEY), "lecture": lecture_id})

        with cloud.StandIn(claude_reply=pick(reply, sample), claude_events=None) as claude, \
                cloud.StandIn(chatgpt_reply=pick(reply, sample)) as gpt, \
                mock.patch.object(srv, "WEB", web), mock.patch.object(srv, "Handler", Bridge), \
                mock.patch.object(Desktop, "claude_base_url", claude.base), \
                mock.patch.object(Desktop, "chatgpt_config", ChatGPTAuthConfig(api_base=gpt.base)), \
                srv.serve(library) as url:
            desktop.url = url
            desktop.view.get_uri.return_value = url
            profile = root / "profile"
            browser_log = root / "browser.log"
            with browser_log.open("wb") as errors:
                browser = subprocess.Popen(
                    ["chromium", "--headless=new", "--disable-gpu", "--no-sandbox", f"--user-data-dir={profile}", url],
                    stdout=subprocess.DEVNULL, stderr=errors,
                )
            try:
                deadline = time.monotonic() + 90
                while not finished.wait(0.5):
                    if browser.poll() is not None and not finished.is_set():
                        # Chromium refuses to start as uid 0 without --no-sandbox, which the isolated
                        # gate's user namespace makes every test process.
                        if os.geteuid() == 0:
                            self.skipTest("Chromium will not start with its sandbox as uid 0")
                        self.fail(f"the browser exited ({browser.returncode}) before the page finished; it reported {logged}; "
                                  f"stderr: {browser_log.read_text(errors='replace')[-1500:]}")
                    if time.monotonic() > deadline:
                        self.fail(f"the page never finished; it reported {logged}")
            finally:
                browser.kill()
                browser.wait()
            for thread in list(desktop._critical_threads):
                thread.join(10)

            self.assertNotIn("failed", logged, logged.get("failed"))
            self.assertIs(logged.get("finished"), True)
            self.assertEqual(logged["default_cap"], "3")
            claude_api = provider_info("claude_api")
            self.assertIn(claude_api["cost_note"], logged["before_connecting"])
            self.assertIn(claude_api["privacy_note"], logged["before_connecting"])
            self.assertEqual(logged["key_survives_redraw"], [True, True])
            first, second = logged["both_requests_shown"]
            self.assertIn(marker, first)
            self.assertIn("from the first reply goes here", second)
            self.assertIn(NOTES_INSTRUCTIONS, second)
            self.assertIs(logged["cap_row_below_redaction"], True)
            self.assertIs(logged["cap_field_beside_label"], True)
            self.assertIs(logged['approve_disabled_for_""'], True)
            self.assertIs(logged['approve_disabled_for_"-1"'], True)
            self.assertIs(logged["chatgpt_cap_row_hidden"], True)

            self.assertEqual({m["action"] for m in sent} - JOURNEY_ACTIONS, set())
            caps = [m["max_cost_usd"] for m in sent if m["action"] == "preview_notes_consent"]
            # After the failure the app asks again, then for the reopened dialog and the retyped cap.
            self.assertEqual(caps, ["3", "0", "0", "2.5", "2.5", "2.5", "2.5", ""])
            self.assertEqual([m["max_cost_usd"] for m in sent if m["action"] == "run_study_notes"], ["2.5", "2.5", ""])

            held = [True, True, "Request 1: already sent, not sent again"]
            self.assertEqual(logged["before_failure"], [False, False, "Request 1: instructions and transcript"])
            self.assertEqual(logged["after_failure"], [*held, True])
            self.assertEqual(logged["reopened"], held)

            # Two for the sample test, two for the lecture's failed run, then its second request alone.
            self.assertEqual([r["headers"]["x-api-key"] for r in claude.sends()], [cloud.CLAUDE_KEY] * 5)
            self.assertEqual([marker in json.dumps(r["body"]) for r in claude.sends()], [False, False, True, False, False])
            self.assertEqual(len(gpt.sends()), 2)
            self.assertEqual(gpt.sends()[0]["body"]["input"][0]["content"].count(marker), 1)
            self.assertEqual(library.study_notes(lecture_id)["provider"], "chatgpt_plan")
