"""The real account and consent dialogs, driven in a browser against the app's own message handlers.

Intent: the spending cap a person sees and edits is the one that reaches the app, an unusable cap sends
nothing, the cap's label and field sit on their own line below the redaction field (a layout bug fix),
after a failed second request a retry with the identical approval sends only that one and the dialog says so
(requested),
the AI accounts window shows cost and privacy before an account connects and keeps a typed key and focus when an
account update redraws it (requested with the simpler window), and each selected provider's route can finish.
Both Create study notes and Update notes have a row that adds images (requested: "when I am clicking on update
or create notes there should be a section or row to add images as context"), and the approved plan for it: every
account can add, errors and the 20-photo limit show in the dialog.
The version section at the foot of Courses ("a section in lecture-atlas to see the version" and "a check updates
"), per its approved plan: a press shows Checking and then the answer, a failed check can be pressed again, View
release appears only for a newer version, and the section hides with the folded panel. The request that replaced its ticks: "No need
to tick boxes for approving" and "It should included all the images already", so every photo shown goes with the
notes on Claude Code and Codex, and one button naming the count is the approval. Everything is synthetic and every provider is a disposable
loopback stand-in; the page runs headless Chromium with a stub for the desktop bridge.
"""

from __future__ import annotations

import base64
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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent / "standin"))

import synthetic_notes as sn
import test_cloud_notes as cloud
from github_https import REPO, GitHub
from test_use_photos import _write_png, install_standin_codex

import lecture_atlas.__main__ as desktop_app
import lecture_atlas.server as srv
from lecture_atlas import __version__
from lecture_atlas.__main__ import Desktop
from lecture_atlas.library import Library
from lecture_atlas.providers import REQUIRED_CHATGPT_SCOPE, ChatGPTAuthConfig, provider_info
from lecture_atlas.redaction import NOTES_INSTRUCTIONS
from lecture_atlas.vault import AccountMeta, AccountVault, MemoryStore

JOURNEY_ACTIONS = {
    "accounts_state", "connect_claude", "preview_sample_test", "run_sample_test", "preview_notes_consent",
    "run_study_notes", "select_account", "toggle_checklist", "last_read", "add_photos", "delete_photo",
    "check_updates", "open_release",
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
PRELUDE = """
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
"""

DRIVER = PRELUDE + """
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
    document.querySelectorAll('#notes-consent-dialog details').forEach(part => { part.open = true; });
    notesConsentDialog.scrollTop = notesConsentDialog.scrollHeight;  // the footer sits over earlier rows until then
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
      await note('approve_disabled_for_' + JSON.stringify(bad), $('#approve-notes').disabled);
      $('#approve-notes').click();
    }

    type($('#notes-cap'), '2.5');
    await wait(() => previewShown(), 'the preview for the edited cap');
    await wait(() => !$('#approve-notes').disabled, 'the approve button');
    const retryNote = () => [!$('#notes-first-kept').hidden, $('#notes-two-requests').hidden, $('#notes-first-title').textContent];
    const recipient = () => $('#notes-dest').textContent;
    await note('before_failure', retryNote());
    $('#approve-notes').click();
    await wait(() => !$('#notes-first-kept').hidden, 'the retry note');
    await note('after_failure', [...retryNote(), $('#notes-feedback').classList.contains('error') && !$('#notes-feedback').hidden]);
    await wait(() => previewShown(), 'the preview for the retry');
    await note('held_recipient', recipient());
    $('#cancel-notes-consent').click();
    await reopenConsent();
    await note('reopened', retryNote());
    type($('#notes-cap'), '2.5');
    await wait(() => previewShown(), 'the preview for the edited cap again');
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


IMAGES_DRIVER = PRELUDE + """
  const shown = () => notesConsentDialog.open && notesPreview && !$('#notes-consent-preview').textContent.startsWith('Loading');
  const visible = selector => $(selector).getClientRects().length > 0;
  const thumbs = () => [...document.querySelectorAll('.notes-photo-view')];
  const row = () => ({add: visible('#notes-add-images'), thumbs: thumbs().length, count: $('#notes-photo-count').textContent,
    boxes: [...notesConsentDialog.querySelectorAll('#notes-photo-section input, .notes-foot input[type=checkbox]')].length,
    button: $('#approve-notes').textContent, approvable: !$('#approve-notes').disabled, to: $('#notes-dest').textContent,
    error: visible('#notes-photo-feedback') ? $('#notes-photo-feedback').textContent : ''});
  const aiSteps = () => $('#include-reconstruction').checked;
  const textNote = () => $('#notes-photo-note').textContent;
  const update = () => [...document.querySelectorAll('#study-notes button')].find(b => b.textContent === 'Update notes').click();
  const pick = async id => {
    $('#open-accounts').click();
    await wait(() => document.querySelector(`[data-key="pick:${id}"]`), 'the account list');
    document.querySelector(`[data-key="pick:${id}"]`).click();
    await wait(() => accountState.selected_id === id, 'the selection of ' + id);
    $('#close-accounts').click();
  };
  const remove = async (index, left) => {
    document.querySelectorAll('.notes-photo-view')[index].click();
    await wait(() => photoDialog.open, 'the full-size view');
    $('#remove-photo').click();
    $('#confirm-delete-photo').click();
    await wait(() => !photoDialog.open && thumbs().length === left && shown(), 'the removal');
    await new Promise(r => setTimeout(r, 200));  // dialog close events arrive after the dialogs close
  };
  // The stand-in chooser answers in the order the test queued its choices.
  const add = async (count, what) => {
    $('#notes-add-images').focus();
    $('#notes-add-images').click();
    await wait(() => thumbs().length === count && shown(), what);
  };
  try {
    await wait(() => !$('#open-accounts').disabled && chapter, 'the library');
    await openChapter(%(lecture)d);
    await wait(() => chapter && chapter.id === %(lecture)d && $('#create-notes-btn'), 'the lecture without notes');

    $('#create-notes-btn').click();
    await wait(() => notesConsentDialog.open, 'the dialog without an account');
    await note('no_account', {note: textNote(), to: $('#notes-dest').textContent, approve: visible('#approve-notes'),
      accounts: visible('#notes-open-accounts')});
    $('#cancel-notes-consent').click();
    await pick('chatgpt_plan');
    $('#create-notes-btn').click();
    await wait(shown, 'the Create preview');
    await note('create_empty', row());
    $('#notes-add-images').click();  // the chooser is cancelled
    $('#notes-add-images').click();  // a file that is not an image
    await wait(() => visible('#notes-photo-feedback'), 'the import error');
    await note('after_cancel_and_error', row());
    $('#notes-add-images').click();  // cancelled again, with the error still showing
    await note('error_after_cancel', row().error);
    await add(1, 'the first image');
    await note('create_text_only', {...row(), note: textNote()});
    $('#approve-notes').click();
    await note('while_writing', {add: $('#notes-add-images').disabled, button: $('#approve-notes').textContent,
      approvable: !$('#approve-notes').disabled, stop: visible('#cancel-notes-run'), close: $('#cancel-notes-consent').textContent,
      recipient: visible('#notes-dest')});
    await wait(() => !notesConsentDialog.open && currentNotes, 'the saved notes');

    update();
    await wait(shown, 'the populated Update preview');
    await remove(0, 0);
    $('#cancel-notes-consent').click();
    update();
    await wait(shown, 'the empty Update preview');
    await note('update_empty', row());
    await add(1, 'the first image from Update');
    await note('update_first', row());
    $('#cancel-notes-consent').click();

    await pick('codex');
    update();
    await wait(shown, 'the Update preview');
    await note('update_populated', row());
    $('#include-reconstruction').click();
    $('#nred-emails').click();
    await wait(shown, 'the preview after redaction');
    await add(2, 'the second image');
    await note('after_adding', {...row(), emails: $('#nred-emails').checked});

    await add(20, 'a full lecture');
    await note('full', {...row(), focus_in_dialog: notesConsentDialog.contains(document.activeElement) && document.activeElement !== notesConsentDialog});

    await remove(1, 19);
    await note('after_removal', {...row(), focus: document.activeElement.id});

    $('#cancel-notes-consent').click();
    update();
    await wait(shown, 'the reopened preview');
    await note('reopened', row());
    await note('ai_steps_on_reopen', aiSteps());
    $('#approve-notes').click();
    await wait(() => !notesConsentDialog.open && currentNotes.provider === 'codex', 'the Codex notes');
    await note('finished', true);
  } catch (error) {
    await note('failed', String(error && error.message || error));
  }
  await fetch('__done', {method: 'POST', body: ''});
})();
"""


UPDATES_DRIVER = PRELUDE + """
  const answer = () => ({text: $('#update-status').textContent, release: $('#view-release').getClientRects().length > 0,
    pressable: !$('#check-updates').disabled});
  const check = async name => {
    $('#check-updates').click();
    await note(name + '_checking', answer());
    await wait(() => !$('#check-updates').disabled, name);
    await note(name, answer());
  };
  try {
    await wait(() => $('#version-label').textContent, 'the version');
    await note('version', $('#version-label').textContent);
    await check('unavailable');
    await check('newer');
    $('#view-release').click();
    await check('current');
    document.querySelector('#courses .panel-toggle').click();
    await note('folded', $('.app-version').getClientRects().length);
    await note('finished', true);
  } catch (error) {
    await note('failed', String(error));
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
    def _desktop(self, library, vault):
        """The app's own handlers without a window; what they would show the page is queued."""
        events: deque = deque()
        desktop = object.__new__(Desktop)
        for name, value in dict(
            library=library, vault=vault, pending=None, job=None, import_thread=None, map_busy=False, notes_busy=False,
            delete_busy=False, rename_busy=False, photo_busy=False, login_busy=False, disconnect_busy=False,
            _closing=False, _signin_seq=0, _pending_signin=None, selection_epoch=0, _disconnect_epochs={},
            first_replies={}, _critical_threads=set(),
        ).items():
            setattr(desktop, name, value)
        desktop._notes_cancel = threading.Event()
        desktop._map_cancel = threading.Event()
        desktop._signin_lock = threading.Lock()
        desktop._critical_lock = threading.Lock()
        desktop._account_executor = ThreadPoolExecutor(max_workers=1)
        self.addCleanup(desktop._account_executor.shutdown, wait=True)
        desktop.notify = lambda event, value=None, **details: events.append(dict(event=event, value=value, **details))
        desktop._idle_notify = desktop.notify
        # Read when delivered, as the app does on its main thread, so a slower thread cannot queue an old list last.
        desktop._idle_notify_accounts = lambda: events.append(lambda: dict(event="accounts", value=desktop.accounts_payload()))
        desktop.view = mock.Mock()
        return desktop, events

    def _run_page(self, root, library, desktop, events, driver):
        """Serve the real page with the driver appended, run it in Chromium and return what it sent and noted."""
        sent: list[dict] = []
        logged: dict = {}
        finished = threading.Event()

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
        (web / "app.js").write_text(BRIDGE_STUB + (web / "app.js").read_text() + driver)

        with mock.patch.object(srv, "WEB", web), mock.patch.object(srv, "Handler", Bridge), \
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
        return sent, logged

    def test_the_version_section_checks_for_updates_on_request(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        library = Library(root / "lib")
        desktop, events = self._desktop(library, AccountVault(root / "vault", store=MemoryStore()))
        releases = f"https://github.com/{REPO}/releases"
        answers = deque([(429, {}, b""), (302, {"Location": f"{releases}/tag/v99.0.0"}, b""),
                         (302, {"Location": f"{releases}/tag/v{__version__}"}, b"")])
        with GitHub(root) as github, mock.patch.dict(os.environ, github.env()), \
                mock.patch.object(desktop_app.GLib, "idle_add", lambda deliver: deliver()), \
                mock.patch.object(desktop_app.webbrowser, "open", return_value=True) as browser:
            github.answer = lambda _host, _path: answers.popleft()
            _sent, logged = self._run_page(root, library, desktop, events, UPDATES_DRIVER)

        self.assertNotIn("failed", logged, logged.get("failed"))
        self.assertIs(logged.get("finished"), True)
        self.assertEqual(logged["version"], f"Version {__version__}")
        checking = {"text": "Checking GitHub…", "release": False, "pressable": False}
        for name in ("unavailable", "newer", "current"):
            self.assertEqual(logged[name + "_checking"], checking, name)
        self.assertEqual(logged["unavailable"], {
            "text": "GitHub could not name the latest release. Try again later.", "release": False, "pressable": True})
        self.assertEqual(logged["newer"], {"text": "Version 99.0.0 is available.", "release": True, "pressable": True})
        self.assertEqual(logged["current"], {
            "text": f"Up to date. {__version__} is the latest release.", "release": False, "pressable": True})
        browser.assert_called_once_with(f"{releases}/tag/v99.0.0")
        self.assertEqual(logged["folded"], 0)

    def test_both_notes_dialogs_add_images_and_send_every_photo_shown(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        library = Library(root / "lib")
        lecture_id, passages = sn.build_lecture(library)
        pictures = [_write_png(root / f"board{n}.png", 0x114488FF + n * 0x100) for n in range(21)]
        broken = root / "broken.png"
        broken.write_bytes(b"not an image")

        vault = AccountVault(root / "vault", store=MemoryStore())
        vault.upsert_account(
            AccountMeta(id="chatgpt_plan", provider="chatgpt_plan", label="ChatGPT plan", status="connected",
                        billing_note="Plan allowance", scopes=(REQUIRED_CHATGPT_SCOPE,), available_models=("synthetic-gpt",),
                        model="synthetic-gpt", expires_at=time.time() + 3600, client_id="synthetic-client", models_fetched_at=time.time()),
            {"access_token": "synthetic-access-token", "refresh_token": "r", "client_id": "synthetic-client",
             "scope": REQUIRED_CHATGPT_SCOPE},
            select=False,
        )
        vault.upsert_account(AccountMeta(id="codex", provider="codex", label="Codex", status="connected",
                                         billing_note="Plan allowance", model="gpt-5-codex",
                                         available_models=("gpt-5-codex",)))
        capture, programs = root / "capture", root / "bin"
        capture.mkdir()
        programs.mkdir()
        install_standin_codex(programs, capture, sn.topic_reply(passages), sn.notes_reply())

        desktop, events = self._desktop(library, vault)
        choices = [[], [broken], [], pictures[:1], pictures[1:2], pictures[2:3], pictures[3:]]
        desktop.choose_photos = lambda: choices.pop(0)

        def finish_photo(event, value=None, **details):
            desktop.photo_busy = False
            desktop.notify(event, value, **details)

        desktop._idle_finish_photo = finish_photo

        with cloud.StandIn(chatgpt_reply=sn.full_reply(passages)) as gpt, \
                mock.patch.object(Desktop, "chatgpt_config", ChatGPTAuthConfig(api_base=gpt.base)), \
                mock.patch.dict(os.environ, {"PATH": f"{programs}:{os.environ['PATH']}"}):
            sent, logged = self._run_page(root, library, desktop, events, IMAGES_DRIVER % {"lecture": lecture_id})

            self.assertNotIn("failed", logged, logged.get("failed"))
            self.assertIs(logged.get("finished"), True)
            def row(count, to, button, *, approvable=True, add=True):
                title = f"Note photos: {count}" + (" of 20" if count == 20 else "")
                return {"add": add, "thumbs": count, "count": title, "boxes": 0, "button": button,
                        "approvable": approvable, "to": to, "error": ""}

            text_only_to = "Sends the transcript only, no photos, to OpenAI through your ChatGPT plan."

            def codex_row(count, verb="Update", **more):
                photos = "1 photo" if count == 1 else f"all {count} photos"
                noun = "photo" if count == 1 else "photos"
                return row(count, f"Sends the transcript and {photos} to OpenAI through Codex.",
                           f"{verb} notes with {count} {noun}", **more)

            self.assertEqual(logged["create_empty"], row(0, text_only_to, "Create notes"))
            refused = logged["after_cancel_and_error"]
            self.assertIn("broken.png", refused.pop("error"))
            self.assertEqual(refused, {k: v for k, v in row(0, text_only_to, "Create notes").items() if k != "error"})
            no_account = logged["no_account"]
            self.assertIn("continue with the transcript only", no_account["note"])
            self.assertEqual((no_account["to"], no_account["approve"], no_account["accounts"]),
                             ("Choose an AI account to write the notes.", False, True))
            self.assertIn("broken.png", logged["error_after_cancel"])
            text_only = logged["create_text_only"]
            self.assertIn("transcript text only", text_only.pop("note"))
            self.assertEqual(text_only, row(1, text_only_to, "Create notes"))
            self.assertEqual(logged["update_empty"], row(0, text_only_to, "Update notes"))
            self.assertEqual(logged["update_first"], row(1, text_only_to, "Update notes"))
            self.assertEqual(logged["while_writing"], {"add": True, "button": "Writing notes", "approvable": False,
                                                       "stop": True, "close": "Close", "recipient": False})
            self.assertEqual(logged["update_populated"], codex_row(1))
            self.assertEqual(logged["after_adding"], {**codex_row(2), "emails": False})
            self.assertEqual(logged["full"], {**codex_row(20, add=False), "focus_in_dialog": True})
            self.assertEqual(logged["after_removal"], {**codex_row(19), "focus": "notes-add-images"})
            self.assertEqual(logged["reopened"], codex_row(19))
            self.assertIs(logged["ai_steps_on_reopen"], False)

            kept = [photo["id"] for photo in library.photos(lecture_id)]
            runs = [m for m in sent if m["action"] == "run_study_notes"]
            self.assertEqual([(m["photo_ids"], m["sharing_confirmed"]) for m in runs], [([], True), (kept, True)])
            self.assertEqual(len(gpt.sends()), 2)
            self.assertNotIn("image", json.dumps([r["body"]["input"] for r in gpt.sends()]))
            first, second = (json.loads((capture / f"codex-{n}.json").read_text()) for n in (1, 2))
            self.assertEqual([base64.b64decode(image) for image in first["images"]],
                             [library.photo_file(photo_id).read_bytes() for photo_id in kept])
            self.assertEqual(second["images"], [])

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

        desktop, events = self._desktop(library, vault)
        with cloud.StandIn(claude_reply=pick(reply, sample), claude_events=None) as claude, \
                cloud.StandIn(chatgpt_reply=pick(reply, sample)) as gpt, \
                mock.patch.object(Desktop, "claude_base_url", claude.base), \
                mock.patch.object(Desktop, "chatgpt_config", ChatGPTAuthConfig(api_base=gpt.base)):
            sent, logged = self._run_page(
                root, library, desktop, events, DRIVER % {"key": json.dumps(cloud.CLAUDE_KEY), "lecture": lecture_id}
            )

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
            self.assertEqual(logged["held_recipient"], "Sends only request 2 to Anthropic with your Claude API key.")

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
