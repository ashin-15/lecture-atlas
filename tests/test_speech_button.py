"""The transcription setup button, from the app's message handlers to the dialog.

Intent (the approved goal): "Choosing an audio file without transcription set up offers setup in the app before the
import form, showing sizes, hosts and licence and downloading only on that click, with progress and Cancel." The setup
program is a stand-in that downloads nothing; test_speech_setup covers what the real one fetches.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import deque
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import lecture_atlas.__main__ as app  # noqa: E402
import lecture_atlas.server as srv  # noqa: E402
from lecture_atlas.library import Library  # noqa: E402

# What the real program says on each path: progress lines, uv's own words, and why it stopped. Each run does the next
# thing listed in `plan`. A hanging run starts a child of its own, as the real one starts uv.
STANDIN = r'''
import json, subprocess, sys, time
from pathlib import Path

here = Path(__file__).parent
plan = here / "plan"
step, *rest = plan.read_text().split()
plan.write_text(" ".join(rest))
dest = Path(sys.argv[sys.argv.index("--dest") + 1])
(here / "argv").write_text(json.dumps(sys.argv[1:]))
print("@progress " + json.dumps({"step": "model", "done": 37_000_000, "total": 148_000_000}), flush=True)
if step == "fail":
    # What uv 0.14.0 printed when its package index could not be reached.
    print("error: Request failed after 3 retries in 8.5s\n"
          "  cause: Failed to fetch: https://pypi.org/simple/six/\n"
          "  cause: error sending request for url (https://pypi.org/simple/six/)\n"
          "  cause: client error (Connect)\n"
          "  cause: tunnel error: failed to create underlying connection\n"
          "  cause: tcp connect error\n"
          "  cause: Connection refused (os error 111)", flush=True)
    print("Setup stopped: uv could not finish installing.", file=sys.stderr)
    sys.exit(1)
if step == "hang":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    (here / "child.pid").write_text(str(child.pid))
    time.sleep(600)
(dest / "bin").mkdir(parents=True)
(dest / "bin/python").write_text("")
(dest / "base.en").mkdir()
(dest / "base.en/tokenizer.json").write_text("{}")
'''


def alive(pid: int) -> bool:
    try:
        # A killed grandchild can linger as a zombie until its new parent reaps it.
        return Path(f"/proc/{pid}/stat").read_text().rsplit(") ", 1)[1][0] != "Z"
    except (FileNotFoundError, ProcessLookupError):  # gone before the read, or between opening and reading
        return False


def until(check, what: str, seconds: float = 20):
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.02)


class Setup(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.dest = self.root / "speech"
        self.standin = self.root / "standin.py"
        self.standin.write_text(STANDIN)
        self.enterContext(mock.patch.object(app.asr, "VENV", self.dest))
        self.enterContext(mock.patch.object(app.GLib, "idle_add", lambda deliver: deliver()))
        self.recording = self.root / "talk.wav"
        self.recording.write_bytes(b"")
        self.events = deque()

    def plan(self, *steps: str):
        (self.root / "plan").write_text(" ".join(steps))

    def desktop(self, chosen: Path):
        desktop = object.__new__(app.Desktop)
        for name, value in dict(library=Library(self.root / "lib"), pending=None, job=None, delete_busy=False,
                                rename_busy=False, _critical_threads=set(), _critical_lock=threading.Lock(),
                                setup_command=(sys.executable, "-I", str(self.standin))).items():
            setattr(desktop, name, value)
        desktop.choose = lambda: chosen
        desktop.notify = lambda event, value=None, **details: self.events.append(dict(event=event, value=value, **details))
        desktop.url = "http://app"
        desktop.view = mock.Mock(**{"get_uri.return_value": "http://app"})
        return desktop

    def send(self, desktop, action: str):
        result = mock.Mock()
        result.get_js_value.return_value.to_string.return_value = json.dumps({"action": action})
        desktop.message(None, result)

    def names(self):
        return [event["event"] for event in self.events]


class SetupMessages(Setup):
    def test_audio_without_setup_offers_it_and_starts_nothing_until_asked(self):
        with mock.patch.object(app.subprocess, "Popen") as popen:
            desktop = self.desktop(self.recording)
            self.send(desktop, "choose")
        self.assertEqual(self.names(), ["speech_needed"])
        offered = self.events[0]["value"]
        for item in offered["downloads"]:
            self.assertTrue(item["size"] and item["host"] and item["licence"], item)
        self.assertEqual(offered["dest"], str(self.dest))
        popen.assert_not_called()
        self.assertFalse(self.dest.exists())

    def test_a_transcript_goes_straight_to_the_import_form(self):
        notes = self.root / "notes.txt"
        notes.write_text("Freight costs fell.")
        self.send(self.desktop(notes), "choose")
        self.assertEqual(self.names(), ["selected"])

    def test_setup_reports_progress_then_opens_the_import_form_for_the_same_file(self):
        self.plan("succeed")
        desktop = self.desktop(self.recording)
        self.send(desktop, "choose")
        self.send(desktop, "speech_setup")
        until(lambda: "selected" in self.names(), "the import form")
        self.assertEqual(self.names(), ["speech_needed", "speech_progress", "speech_done", "selected"])
        self.assertEqual(self.events[1]["value"], {"step": "model", "done": 37_000_000, "total": 148_000_000})
        self.assertEqual(self.events[-1]["name"], "talk.wav")
        self.assertEqual(json.loads((self.root / "argv").read_text()),
                         ["--yes", "--progress", "--dest", str(self.dest)])

    def test_a_failure_says_why_and_another_try_can_finish(self):
        self.plan("fail", "succeed")
        desktop = self.desktop(self.recording)
        self.send(desktop, "choose")
        self.send(desktop, "speech_setup")
        until(lambda: "speech_error" in self.names(), "the failure")
        self.assertEqual(self.events[-1]["value"], 
                         "Setup stopped: uv could not finish installing. "
                         "Request failed after 3 retries in 8.5s: Connection refused (os error 111)")
        until(lambda: desktop.setup_job is None, "the first run to be over")
        self.send(desktop, "speech_setup")
        until(lambda: "selected" in self.names(), "the import form")

    def test_cancel_that_arrives_after_setup_has_finished_leaves_the_page_usable(self):
        for outcome, after in (("fail", ["speech_cancelled"]), ("succeed", [])):
            with self.subTest(outcome=outcome):
                self.plan(outcome)
                self.events.clear()
                shutil.rmtree(self.dest, ignore_errors=True)
                desktop = self.desktop(self.recording)
                self.send(desktop, "choose")
                self.send(desktop, "speech_setup")
                until(lambda: desktop.setup_job is None and self.names()[-1] in ("speech_error", "selected"), outcome)
                self.events.clear()
                self.send(desktop, "cancel_speech_setup")
                self.assertEqual(self.names(), after)
                # After success the import form is open, so the chosen file must still be there to import.
                self.assertEqual(desktop.pending, None if after else self.recording)

    def test_the_offer_says_when_ffmpeg_is_missing(self):
        folder = self.root / "programs"
        folder.mkdir()
        desktop = self.desktop(self.recording)
        with mock.patch.dict(os.environ, {"PATH": str(folder)}):
            self.send(desktop, "choose")
            (folder / "ffmpeg").write_text("")
            (folder / "ffmpeg").chmod(0o755)
            self.send(desktop, "choose")
        self.assertEqual([event["value"]["ffmpeg_missing"] for event in self.events], [True, False])

    def test_cancelling_twice_signals_setup_once_and_leaves_it_time_to_clean_up(self):
        # Cancel and then closing the window. The stand-in's cleanup takes longer than a few seconds.
        cleaned = self.root / "cleaned"
        self.standin.write_text(
            "import signal, sys, time; from pathlib import Path\n"
            "asked = []\n"
            "def stop(*_):\n"
            "    asked.append(1)\n"
            "    if len(asked) == 1:\n"
            "        time.sleep(4)\n"
            f"        Path({str(cleaned)!r}).write_text(str(len(asked)))\n"
            "        sys.exit(1)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            "print('Downloading', flush=True)\n"
            "print('Downloading now', flush=True)\n"
            "time.sleep(600)\n")
        job = app.SetupJob([sys.executable, str(self.standin)])
        ready = threading.Event()
        runner = threading.Thread(target=job.run, args=(lambda progress: ready.set(),))
        runner.start()
        self.assertTrue(ready.wait(20))
        job.cancel()
        time.sleep(0.5)  # the second press comes while the first signal's cleanup is running
        job.cancel()
        runner.join(20)
        self.assertEqual(cleaned.read_text(), "1")

    def test_a_second_signal_does_not_cut_setup_cleanup_short(self):
        code = ("import sys, time; sys.path.insert(0, %r); import lecture_atlas.speech_setup as s\n"
                "def run(*a, **k):\n"
                "    try:\n"
                "        print('waiting', flush=True); time.sleep(600)\n"
                "    finally:\n"
                "        print('cleaning', flush=True); time.sleep(1); print('cleaned', flush=True)\n"
                "s.run = run\n"
                "s.main(sys.argv[1:])") % str(ROOT)
        process = subprocess.Popen([sys.executable, "-c", code, "--yes", "--progress", "--dest", str(self.dest)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(process.kill)
        for expected in ("waiting", "cleaning"):
            while (line := process.stdout.readline()) and line.strip() != expected:
                pass
            process.send_signal(signal.SIGTERM)
        self.assertIn("cleaned", process.stdout.read())
        process.wait(20)
        process.stdin.close()
        process.stdout.close()

    def test_cancel_and_closing_the_window_stop_setup_and_what_it_started(self):
        for how in ("cancel_speech_setup", "close"):
            with self.subTest(how=how):
                self.plan("hang")
                (self.root / "child.pid").unlink(missing_ok=True)
                self.events.clear()
                desktop = self.desktop(self.recording)
                self.send(desktop, "choose")
                self.send(desktop, "speech_setup")
                until(lambda: (self.root / "child.pid").is_file() and (self.root / "child.pid").read_text(), "setup")
                child = int((self.root / "child.pid").read_text())
                self.addCleanup(lambda pid=child: alive(pid) and os.kill(pid, signal.SIGKILL))
                if how == "close":
                    desktop._signin_lock = threading.Lock()
                    desktop._pending_signin = desktop.import_thread = None
                    desktop._account_executor = mock.Mock()
                    with mock.patch.object(app.Gtk, "main_quit"):
                        desktop.close()
                else:
                    self.send(desktop, how)
                until(lambda: not alive(child), "the started process to stop")
                until(lambda: "speech_cancelled" in self.names(), "the cancellation")
                self.assertNotIn("selected", self.names())
                self.assertIsNone(desktop.pending)

    def test_uv_settings_that_could_change_the_download_hosts_are_not_passed_on(self):
        seen = self.root / "env.json"
        self.standin.write_text("import json, os; from pathlib import Path\n"
                                f"Path({str(seen)!r}).write_text(json.dumps(dict(os.environ)))\n")
        with mock.patch.dict(os.environ, {"UV_INDEX_URL": "https://mirror.example", "HTTPS_PROXY": "http://proxy:3"}):
            app.SetupJob([sys.executable, str(self.standin)]).run(lambda progress: None)
        env = json.loads(seen.read_text())
        self.assertNotIn("UV_INDEX_URL", sorted(env))  # names only: a failure must not print values
        self.assertEqual((env["UV_NO_CONFIG"], env["HTTPS_PROXY"]), ("1", "http://proxy:3"))

    def test_setup_stops_when_the_app_that_started_it_is_gone(self):
        # The real program's own watch, with the download replaced by a wait that leaves a folder behind if not stopped.
        code = ("import sys, time; sys.path.insert(0, %r); import lecture_atlas.speech_setup as s\n"
                "s.run = lambda *a, **k: (print('waiting', flush=True), time.sleep(600))\n"
                "s.main(sys.argv[1:])") % str(ROOT)
        process = subprocess.Popen([sys.executable, "-c", code, "--yes", "--progress", "--dest", str(self.dest)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(process.kill)
        while process.stdout.readline().strip() != "waiting":
            pass
        process.stdin.close()
        self.assertEqual(process.wait(20), 130)
        process.stdout.close()


# Drives the page the way a person does. Each note records what the page showed and what had been sent by then.
DRIVER = """
;(async () => {
  const wait = async (check, what) => {
    for (let i = 0; i < 400; i++) {
      if (check()) return;
      await new Promise(r => setTimeout(r, 50));
    }
    throw new Error('timed out waiting for ' + what);
  };
  const seen = {};
  const look = name => seen[name] = {
    setup: speechDialog.open, form: importDialog.open, text: speechDialog.innerText,
    start: !$('#start-speech').hidden && $('#start-speech').textContent, cancel: $('#cancel-speech').textContent,
    sent: [...window.sent],
  };
  try {
    await wait(() => chapter && !$('#choose').disabled, 'the library');
    $('#choose').click();
    await wait(() => speechDialog.open, 'the offer');
    look('offer');
    $('#cancel-speech').click();
    look('declined');
    $('#choose').click();
    await wait(() => speechDialog.open, 'the offer again');
    $('#start-speech').click();
    await wait(() => $('#start-speech').textContent === 'Try again' && !$('#start-speech').hidden, 'the failure');
    look('stopped');
    $('#start-speech').click();
    await wait(() => $('#speech-step').textContent.includes('37 of 148 MB'), 'progress');
    look('running');
    speechDialog.dispatchEvent(new Event('cancel', {cancelable: true}));
    look('cancelling');
    await wait(() => !speechDialog.open, 'the cancellation');
    look('cancelled');
    $('#choose').click();
    await wait(() => speechDialog.open, 'the offer after cancelling');
    $('#start-speech').click();
    await wait(() => importDialog.open, 'the import form');
    look('ready');
  } catch (error) {
    seen.failed = String(error && error.message || error);
  }
  await fetch('__done', {method: 'POST', body: JSON.stringify(seen)});
})();
"""

BRIDGE_STUB = """
window.sent = [];
let bridgeQueue = Promise.resolve();
window.webkit = {messageHandlers: {library: {postMessage(text) {
  window.sent.push(JSON.parse(text).action);
  bridgeQueue = bridgeQueue.then(() => fetch('__bridge', {method: 'POST', body: text}));
}}}};
(async () => {
  for (;;) {
    for (const event of await (await fetch('__events')).json()) window.receive(event);
    await new Promise(r => setTimeout(r, 40));
  }
})();
"""


@unittest.skipUnless(shutil.which("chromium"), "needs a Chromium browser")
class SetupDialogJourney(Setup):
    def test_the_dialog_offers_downloads_only_on_the_click_shows_progress_and_cancels(self):
        self.plan("fail", "hang", "succeed")
        desktop = self.desktop(self.recording)
        events, seen, finished = self.events, {}, threading.Event()

        class Bridge(srv.Handler):
            def do_GET(self):
                if self.path.endswith("/__events"):
                    drained = [events.popleft() for _ in range(len(events))]
                    return self.reply("application/json", json.dumps(drained).encode())
                super().do_GET()

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
                if self.path == self.server.prefix + "__bridge":
                    action = json.loads(body)["action"]
                    if action in ("choose", "speech_setup", "cancel_speech_setup"):
                        result = mock.Mock()
                        result.get_js_value.return_value.to_string.return_value = body
                        desktop.message(None, result)
                elif self.path == self.server.prefix + "__done":
                    seen.update(json.loads(body))
                    finished.set()
                self.reply("application/json", b"{}")

        web = self.root / "web"
        shutil.copytree(srv.WEB, web)
        (web / "app.js").write_text(BRIDGE_STUB + (web / "app.js").read_text() + DRIVER)
        with mock.patch.object(app.shutil, "which", return_value=None), \
                mock.patch.object(srv, "WEB", web), mock.patch.object(srv, "Handler", Bridge), \
                srv.serve(desktop.library) as url:
            desktop.url = url
            desktop.view.get_uri.return_value = url
            browser = subprocess.Popen(
                ["chromium", "--headless=new", "--disable-gpu", "--no-sandbox",
                 f"--user-data-dir={self.root / 'profile'}", url],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + 90
                while not finished.wait(0.5):
                    if browser.poll() is not None:
                        # Chromium refuses to start as uid 0, which the isolated gate's namespace makes every process.
                        if os.geteuid() == 0:
                            self.skipTest("Chromium will not start with its sandbox as uid 0")
                        self.fail(f"the browser exited ({browser.returncode}) before the page finished")
                    if time.monotonic() > deadline:
                        self.fail("the page never finished")
            finally:
                browser.kill()
                browser.wait()

        self.assertNotIn("failed", seen, seen.get("failed"))
        self.assertEqual((seen["offer"]["setup"], seen["offer"]["form"]), (True, False))
        for shown in ("148 MB", "huggingface.co", "pypi.org", "MIT"):
            self.assertIn(shown, seen["offer"]["text"])
        self.assertNotIn("speech_setup", seen["offer"]["sent"])
        self.assertFalse(seen["declined"]["setup"])
        self.assertIn("Connection refused", seen["stopped"]["text"])
        self.assertIn("FFmpeg", seen["offer"]["text"])
        self.assertEqual((seen["running"]["start"], seen["running"]["cancel"]), (False, "Cancel"))
        self.assertTrue(seen["cancelling"]["setup"], "the dialog stays until the processes are gone")
        self.assertIn("Cancelling", seen["cancelling"]["text"])
        self.assertFalse(seen["cancelled"]["form"])
        self.assertEqual((seen["ready"]["setup"], seen["ready"]["form"]), (False, True))
        self.assertFalse(alive(int((self.root / "child.pid").read_text())))


if __name__ == "__main__":
    unittest.main()
