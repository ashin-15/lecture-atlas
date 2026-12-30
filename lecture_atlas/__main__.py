import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import wave
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from threading import Event, Lock, Thread, Timer

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import GLib

# Must run before Gtk is imported, or GTK names the window "__main__.py" and no launcher entry matches it.
GLib.set_prgname("lecture-atlas")

from gi.repository import Gdk, Gtk, WebKit2

from . import asr, speech_setup, updates, youtube
from .cloud_notes import (
    NOTES_PROVIDERS,
    held_reply,
    notes_estimate,
    prepare_cloud_notes_preview,
    prepare_sample_test,
    run_cloud_notes,
    run_sample_test,
)
from .gemma_cleanup import delete_gemma_files, gemma_files_status
from .intake import AUDIO, TRANSCRIPTS
from .library import AlreadyInLibrary, Library
from .local_cli import ClaudeCodeClient, CodexClient
from .mapper import prepare_consent_preview, refresh_account_models, run_mapping
from .photos import PHOTO_EXTENSIONS, is_safe_photo_id
from .providers import (
    CLAUDE_PLAN_MODELS,
    CLAUDE_RATES,
    DEFAULT_CLAUDE_MODEL,
    PROVIDER_CATALOG,
    ChatGPTPlanClient,
    ClaudeAPIClient,
    ProviderError,
    _start_loopback_callback,
    make_pkce_pair,
    provider_info,
)
from .redaction import RedactionOptions
from .server import serve
from .vault import AccountMeta, AccountVault, kept_model, scrub_secrets

PROVIDER_IDS = frozenset(p["id"] for p in PROVIDER_CATALOG)


class ImportJob:
    """Cancel and closing the window must not leave a decoder or model processing a recording."""

    def __init__(self, progress=lambda percent: None):
        self.lock = Lock()
        # Transcription and the replay encoder run at the same time.
        self.processes = set()
        self.cancelled = False
        self.sealed = False
        self.progress = progress

    def run(self, command, **kwargs):
        with self.lock:
            if self.cancelled:
                raise ValueError("Import cancelled.")
            process = subprocess.Popen(command, **kwargs)
            self.processes.add(process)
        if kwargs.get("stdout") == subprocess.PIPE:
            # The speech worker reports its percentage while it runs. Its stderr is discarded, so
            # reading this one pipe cannot deadlock.
            lines = []
            with process.stdout as pipe:
                for line in pipe:
                    lines.append(line)
                    if line.startswith('{"progress":'):
                        self.progress(json.loads(line)["progress"])
            process.wait()
            stdout, stderr = "".join(lines), None
        else:
            stdout, stderr = process.communicate()
        with self.lock:
            self.processes.discard(process)
            if self.cancelled:
                raise ValueError("Import cancelled.")
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)

    def cancel(self):
        with self.lock:
            if self.sealed:
                return
            self.cancelled = True
            for process in self.processes:
                process.kill()

    def seal(self):
        """Last step before the lecture is saved: after this, Cancel is too late."""
        with self.lock:
            if self.cancelled:
                raise ValueError("Import cancelled.")
            self.sealed = True


class SetupJob:
    """The speech setup child. It leads its own process group, so cancelling also stops uv."""

    def __init__(self, command):
        self.command = command
        self.lock = Lock()
        self.process = None
        self.cancelled = False

    def run(self, on_progress) -> str:
        """Run to the end; returns "" on success, otherwise what stopped it."""
        # UV_* settings and uv.toml files could send downloads to other hosts than the person was shown.
        env = {k: v for k, v in os.environ.items() if not k.startswith("UV_")}
        env["UV_NO_CONFIG"] = "1"
        with self.lock:
            if self.cancelled:
                return ""
            self.process = subprocess.Popen(
                self.command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                encoding="utf-8", errors="replace", start_new_session=True,
            )
        said = []
        with self.process.stdin, self.process.stdout:
            for line in self.process.stdout:
                line = line.strip()
                if line.startswith("@progress "):
                    on_progress(json.loads(line.removeprefix("@progress ")))
                elif line:
                    said = [*said[-40:], line]
                    if line.startswith(("Downloading ", "Downloaded ")):
                        on_progress({"detail": line})
        if not self.process.wait():
            return ""
        stopped = next((l for l in reversed(said) if l.startswith("Setup stopped:")), "Setup stopped.")
        # uv names what failed, then its causes, the last one the most exact. Releases mark them differently.
        marked = [m.groups() for line in said if (m := re.match(r"(error:|×|cause:|Caused by:|[├╰]─▶)\s*(.*)", line))]
        failed = next((text for mark, text in reversed(marked) if mark in ("error:", "×")), "")
        cause = next((text for mark, text in reversed(marked) if mark not in ("error:", "×")), "")
        return " ".join([stopped, ": ".join(dict.fromkeys(filter(None, (failed, cause))))]).strip()

    def cancel(self):
        with self.lock:
            # Cancel then closing the window calls this twice; one signal lets the child finish its cleanup.
            if self.cancelled:
                return
            self.cancelled = True
            if not self.process or self.process.poll() is not None:
                return
            self._signal(signal.SIGTERM)
        # A name lookup holds off the child's cleanup until the resolver gives up, commonly within 30 seconds.
        timer = Timer(30.0, self._signal, [signal.SIGKILL])
        timer.start()
        Thread(target=lambda: (self.process.wait(), timer.cancel())).start()

    def _signal(self, number):
        try:
            os.killpg(self.process.pid, number)
        except ProcessLookupError:
            pass


SIGNIN_TIMEOUT_SECONDS = 180.0


def _distinct_client_tag(client_id: str) -> str:
    return hashlib.sha256(client_id.encode("utf-8")).hexdigest()[:6]


def _safe_pending_auth_url(auth_url: str) -> str:
    """Block any authorization URL carrying id_token_hint from reaching UI or clipboard."""
    if not isinstance(auth_url, str) or not auth_url:
        raise ValueError("Authorization URL is empty.")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(auth_url).query, keep_blank_values=True)
    if any(key.lower() == "id_token_hint" for key in query):
        raise ValueError("Refusing to expose an authorization address containing id_token_hint.")
    return auth_url


class _NonPersistentClipboardOwner:
    """GTK 3 selection owner that reports ownership failure and never requests clipboard storage."""

    _TARGETS = (
        "UTF8_STRING",
        "text/plain;charset=utf-8",
        "text/plain",
        "TEXT",
        "STRING",
    )

    def __init__(self):
        self._text = ""
        self._owner = None
        self._owns = False

    def _ensure_owner(self):
        if self._owner is not None:
            return self._owner
        owner = Gtk.Invisible()
        for info, target in enumerate(self._TARGETS):
            Gtk.selection_add_target(owner, Gdk.SELECTION_CLIPBOARD, Gdk.Atom.intern(target, False), info)
        owner.connect("selection-get", self._on_get)
        owner.connect("selection-clear-event", self._on_clear)
        self._owner = owner
        return owner

    def _on_get(self, _widget, selection_data, _info, _time):
        if self._text:
            selection_data.set_text(self._text, -1)

    def _on_clear(self, _widget, _event):
        self._text = ""
        self._owns = False
        # Return False so GTK's default handler clears its ownership tracking.
        return False

    def copy_text(self, text: str) -> bool:
        owner = self._ensure_owner()
        self._text = text
        if not Gtk.selection_owner_set(owner, Gdk.SELECTION_CLIPBOARD, Gdk.CURRENT_TIME):
            self._text = ""
            self._owns = False
            return False
        self._owns = True
        return True

    def clear(self):
        self._text = ""
        owner = self._owner
        self._owner = None
        if owner is not None:
            if self._owns:
                Gtk.selection_remove_all(owner)
                self._owns = False
            owner.destroy()

    def destroy(self):
        self.clear()


class Desktop:
    # Loopback stand-in endpoints for disposable checks; None means the real providers.
    claude_base_url: str | None = None
    chatgpt_config = None
    # (lecture, second) as the page last reported it, and as last written to the library.
    reading = saved_reading = None
    setup_command = (sys.executable, "-I", speech_setup.__file__)
    setup_job = None
    update_check_busy = False
    # The caption file or recording chosen in the YouTube dialog, and whether speech setup was for it.
    youtube_path = None
    speech_for_youtube = False
    # The version View release opens; the page never supplies an address.
    newer_release = None

    def __init__(self, library, url, vault=None):
        self.library = library
        self.url = url
        self.vault = vault if vault is not None else AccountVault(library.directory)
        self.pending = None
        self.job = None
        self.import_thread = None
        self.close_question = None
        self.map_busy = False
        self.notes_busy = False
        self.delete_busy = False
        self.rename_busy = False
        self.photo_busy = False
        self._notes_cancel = Event()
        self._map_cancel = Event()
        self.login_busy = False
        self.disconnect_busy = False
        self._closing = False
        self._signin_lock = Lock()
        self._signin_seq = 0
        self._pending_signin: dict | None = None
        self._clipboard_owner = _NonPersistentClipboardOwner()
        self.selection_epoch = 0
        # Checked first replies of notes not saved yet, by lecture. Never written to disk.
        self.first_replies: dict = {}
        self._disconnect_epochs: dict[str, int] = {}
        self._account_executor = ThreadPoolExecutor(max_workers=1)
        self._critical_threads: set[Thread] = set()
        self._critical_lock = Lock()
        self.window = Gtk.Window(title="Lecture Atlas")
        self.window.set_default_size(1280, 840)
        self.window.set_size_request(820, 540)
        self.window.connect("destroy", self.close)
        self.window.connect("delete-event", self.confirm_close)
        context = WebKit2.WebContext.new_ephemeral()
        context.get_website_data_manager().set_network_proxy_settings(
            WebKit2.NetworkProxyMode.NO_PROXY, None
        )
        self.view = WebKit2.WebView.new_with_context(context)
        self.view.connect("decide-policy", self.policy)
        self.view.connect("context-menu", lambda *_: True)
        manager = self.view.get_user_content_manager()
        manager.connect("script-message-received::library", self.message)
        manager.register_script_message_handler("library")
        self.window.add(self.view)
        self.view.load_uri(url)
        self.window.show_all()

    def policy(self, view, decision, kind):
        if (
            kind
            in (
                WebKit2.PolicyDecisionType.NAVIGATION_ACTION,
                WebKit2.PolicyDecisionType.NEW_WINDOW_ACTION,
            )
            and decision.get_navigation_action().get_request().get_uri() != self.url
        ):
            decision.ignore()
            return True
        return False

    def _note_reading(self, lecture, position):
        if type(lecture) is not int or type(position) is not int or position < 0:
            return
        self.reading = (lecture, position)
        saved = self.saved_reading
        # Playback reports every second; writing each one would sync the disk all through a lecture.
        if not saved or saved[0] != lecture or abs(position - saved[1]) >= 5:
            self._save_reading()

    def _save_reading(self):
        if self.reading == self.saved_reading:
            return
        try:
            self.library.save_last_read(*self.reading)
        except (sqlite3.Error, OSError):
            return  # A lost bookmark must not stop reading or closing; the next report retries.
        self.saved_reading = self.reading

    def choose(self, title="Import a lecture", suffixes=(*AUDIO, *TRANSCRIPTS),
               kinds="Audio or transcript · WAV, MP3, M4A, SRT, VTT, TXT"):
        chooser = Gtk.FileChooserDialog(
            title=title, transient_for=self.window, action=Gtk.FileChooserAction.OPEN
        )
        chooser.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Open", Gtk.ResponseType.OK)
        chooser.set_default_response(Gtk.ResponseType.OK)
        files = Gtk.FileFilter()
        files.set_name(kinds)
        for suffix in suffixes:
            files.add_pattern("*" + suffix)
            files.add_pattern("*" + suffix.upper())
        chooser.add_filter(files)
        try:
            if chooser.run() == Gtk.ResponseType.OK and chooser.get_filename():
                return Path(chooser.get_filename())
        finally:
            chooser.destroy()

    def choose_photos(self) -> list[Path]:
        chooser = Gtk.FileChooserDialog(
            title="Add note photos", transient_for=self.window, action=Gtk.FileChooserAction.OPEN
        )
        chooser.set_select_multiple(True)
        chooser.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Add photos", Gtk.ResponseType.OK)
        chooser.set_default_response(Gtk.ResponseType.OK)
        images = Gtk.FileFilter()
        images.set_name("Photos · JPEG, PNG, WebP, HEIC")
        for suffix in PHOTO_EXTENSIONS:
            images.add_pattern("*" + suffix)
            images.add_pattern("*" + suffix.upper())
        chooser.add_filter(images)
        all_files = Gtk.FileFilter()
        all_files.set_name("All files")
        all_files.add_pattern("*")
        chooser.add_filter(all_files)
        try:
            if chooser.run() == Gtk.ResponseType.OK:
                return [Path(p) for p in chooser.get_filenames()]
            return []
        finally:
            chooser.destroy()

    def _speech_ready(self) -> bool:
        try:
            asr.FasterWhisper().check_ready()
        except ValueError:
            return False
        return True

    def _ask_for_speech_setup(self):
        self.notify("speech_needed", {"downloads": speech_setup.downloads(asr.VENV), "dest": str(asr.VENV),
                                      "ffmpeg_missing": not shutil.which("ffmpeg")})

    def _notify_youtube_file(self):
        self.notify("youtube_file", name=self.youtube_path.name,
                    audio=self.youtube_path.suffix.lower() in AUDIO)

    def _notify_selected(self):
        self.notify(
            "selected",
            name=self.pending.name,
            title=self.pending.stem,
            day=date.today().isoformat(),
            audio=self.pending.suffix.lower() in AUDIO,
        )

    def _handle_speech_setup(self, job):
        try:
            error = job.run(lambda progress: self._idle_notify("speech_progress", progress))
        except OSError as failure:
            error = f"Setup stopped: {failure}"

        def _finish():
            self.setup_job = None
            if job.cancelled:
                self._forget_speech_file()
                self.notify("speech_cancelled")
            elif error or not self._speech_ready():
                self.notify("speech_error", error or "Setup finished, but transcription is still not ready.")
            else:
                self.notify("speech_done")
                if self.speech_for_youtube:
                    self._notify_youtube_file()
                else:
                    self._notify_selected()
            return False

        GLib.idle_add(_finish)

    def accounts_payload(self) -> dict:
        try:
            state = self.vault.public_state()
        except (ValueError, OSError) as error:
            state = {
                "vault_backend": self.vault.backend_name,
                "selected_id": None,
                "accounts": [],
                "error": scrub_secrets(str(error)),
            }
        state["catalog"] = list(PROVIDER_CATALOG)
        for account in state.get("accounts", []):
            account["retired"] = account.get("provider") not in PROVIDER_IDS
            if not account["retired"]:
                # A record keeps the billing note from the day it was connected.
                account["billing_note"] = provider_info(account["provider"])["billing_note"]
        state["gemma_files"] = gemma_files_status(self.library.directory)
        return state

    def message(self, manager, result):
        if self.view.get_uri() != self.url:
            return
        message = json.loads(result.get_js_value().to_string())
        action = message.get("action")
        if action == "last_read":
            self._note_reading(message.get("lecture"), message.get("position"))
        elif action == "choose":
            if self.job or self.setup_job or self.delete_busy or self.rename_busy:
                return
            self.pending = self.choose()
            if not self.pending:
                return
            self.speech_for_youtube = False
            if self.pending.suffix.lower() in AUDIO and not self._speech_ready():
                self._ask_for_speech_setup()
            else:
                self._notify_selected()
        elif action == "speech_setup":
            chosen = self.youtube_path if self.speech_for_youtube else self.pending
            if chosen and not self.setup_job and not self.job:
                command = [*self.setup_command, "--yes", "--progress", "--dest", str(asr.VENV)]
                self.setup_job = SetupJob(command)
                self._start_critical_thread(self._handle_speech_setup, self.setup_job)
        elif action == "cancel_speech_setup":
            if self.setup_job:
                self.setup_job.cancel()
            elif not ((self.youtube_path if self.speech_for_youtube else self.pending)
                      and self._speech_ready()):  # ready: setup won the race and the form is open
                # Setup may have failed just before this arrived, so the page is still waiting to be closed.
                self._forget_speech_file()
                self.notify("speech_cancelled")
        elif action == "import" and self.pending and not self.job and not self.delete_busy and not self.rename_busy:
            # JavaScript can name a chapter, never a path to open.
            path, self.pending = self.pending, None
            job = ImportJob()
            job.progress = lambda percent: self._idle_import_progress(job, percent)
            self.job = job
            self.import_thread = Thread(target=self.import_file, args=(path, message, job))
            self.import_thread.start()
        elif action == "youtube_open":
            self.youtube_path = None
        elif action == "youtube_lookup":
            self._handle_youtube_lookup(message)
        elif action == "youtube_file":
            self._handle_youtube_file()
        elif action == "youtube_add":
            self._handle_youtube_add(message)
        elif action == "cancel_import":
            if self.job:
                self.job.cancel()
        elif action == "delete_lecture":
            self._handle_delete_lecture(message)
        elif action == "rename_lecture":
            self._handle_rename_lecture(message)
        elif action == "add_photos":
            self._handle_add_photos(message)
        elif action == "delete_photo":
            self._handle_delete_photo(message)
        elif action == "accounts_state":
            self.notify("accounts", self.accounts_payload())
            self.notify(
                "chatgpt_signin_state",
                self._pending_signin_payload(),
                attempt_seq=self._current_signin_seq(),
            )
        elif action == "gemma_files_status":
            self.notify("gemma_files", gemma_files_status(self.library.directory))
        elif action == "delete_gemma_files":
            self._handle_delete_gemma_files()
        elif action == "preview_sample_test":
            self._handle_preview_sample_test(message)
        elif action == "run_sample_test":
            if self.notes_busy or self.map_busy or self.delete_busy or self.rename_busy:
                self.notify("account_error", "Wait for the running operation to finish before testing.", sample=True)
                return
            self.notes_busy = True
            self._notes_cancel = Event()
            self._start_critical_thread(self._handle_run_sample_test, message)
        elif action == "preview_notes_consent":
            if self.delete_busy or self.rename_busy:
                self.notify("notes_consent_error", "Wait for the current class change to finish before creating study notes.")
                return
            self._handle_preview_notes_consent(message)
        elif action == "run_study_notes":
            if self.notes_busy or self.map_busy or self.delete_busy or self.rename_busy:
                self.notify(
                    "notes_error",
                    "Another study notes, mapping, rename or deletion operation is already running.",
                    lecture=message.get("lecture"),
                    request_id=message.get("request_id"),
                )
                return
            self.notes_busy = True
            self._notes_cancel = Event()
            self._start_critical_thread(self._handle_run_study_notes, message)
        elif action == "cancel_notes":
            self._notes_cancel.set()
            self.notify("notes_progress", {"status": "cancelling", "message": "Cancelling… Preserving previous notes."})
        elif action == "toggle_checklist":
            if self.delete_busy or self.rename_busy:
                self.notify("notes_error", "Wait for the current class change to finish before updating the checklist.")
                return
            self._handle_toggle_checklist(
                message.get("lecture"),
                str(message.get("item_id", "")),
                bool(message.get("checked", False)),
            )
        elif action == "select_account":
            self._submit_account_op(self._handle_select_account, message.get("id"))
        elif action == "select_model":
            self._submit_account_op(
                self._handle_select_model, message.get("id", ""), message.get("model", "")
            )
        elif action == "connect_claude":
            self._submit_account_op(
                self._handle_connect_claude, message.get("api_key", ""), message.get("model", "")
            )
        elif action == "connect_claude_code":
            self._submit_account_op(self._handle_connect_claude_code)
        elif action == "connect_codex":
            self._submit_account_op(self._handle_connect_codex)
        elif action == "refresh_models":
            self._submit_account_op(self._handle_refresh_models, str(message.get("id", "")))
        elif action == "connect_chatgpt":
            with self._signin_lock:
                if self.login_busy:
                    already_busy = True
                else:
                    self.login_busy = True
                    already_busy = False
            if already_busy:
                self.notify("account_error", "A ChatGPT sign-in is already waiting for your browser.")
                return
            epoch = self.selection_epoch
            existing_id = message.get("account_id")
            attempt_id = secrets.token_hex(8)
            Thread(
                target=self._handle_connect_chatgpt,
                args=(epoch, existing_id, attempt_id),
                daemon=True,
            ).start()
        elif action == "reopen_chatgpt_signin":
            self._handle_reopen_chatgpt_signin(str(message.get("attempt_id", "")))
        elif action == "copy_chatgpt_signin":
            self._handle_copy_chatgpt_signin(str(message.get("attempt_id", "")))
        elif action == "disconnect_account":
            if self.disconnect_busy:
                self.notify("account_error", "Another account disconnect is already in progress.")
                return
            self.disconnect_busy = True
            self._submit_account_op(
                self._handle_disconnect_account, str(message.get("id", ""))
            )
        elif action == "open_usage":
            which = message.get("provider") if message.get("provider") in PROVIDER_IDS else "chatgpt_plan"
            usage_url = provider_info(which).get("usage_url", "")
            if usage_url and not webbrowser.open(usage_url):
                self.notify("account_error", f"Could not open browser. Visit {usage_url} to view usage.")
        elif action == "check_updates":
            if not self.update_check_busy:
                self.update_check_busy, self.newer_release = True, None
                # Daemon: closing the window never waits for GitHub.
                Thread(target=self._handle_check_updates, daemon=True).start()
        elif action == "open_release":
            if self.newer_release:
                release = updates.release_url(self.newer_release)
                if not webbrowser.open(release):
                    self.notify("release_not_opened", release)
        elif action == "preview_consent":
            if self.delete_busy or self.rename_busy:
                self.notify("consent_error", "Wait for the current class change to finish before mapping.")
                return
            self._handle_preview_consent(
                message.get("lecture"),
                message.get("options"),
                message.get("request_id"),
                account_id=str(message.get("account_id", "")),
                provider=str(message.get("provider", "")),
                endpoint=str(message.get("endpoint", "")),
                model=str(message.get("model", "")),
                include_explanations=bool(message.get("include_explanations", False)),
                max_cost_usd=message.get("max_cost_usd"),
            )
        elif action == "run_map":
            if self.map_busy or self.notes_busy or self.delete_busy or self.rename_busy:
                self.notify(
                    "map_error",
                    "A mapping, notes, rename or deletion operation is already running.",
                    lecture=message.get("lecture"),
                    request_id=message.get("request_id"),
                )
                return
            self.map_busy = True
            self._map_cancel = Event()
            self._start_critical_thread(self._handle_run_map, message)
        elif action == "cancel_map":
            self._map_cancel.set()

    def _forget_speech_file(self):
        if self.speech_for_youtube:
            self.youtube_path = None
        else:
            self.pending = None

    def _handle_youtube_lookup(self, message):
        request = message.get("request_id")
        try:
            video = youtube.video_id(message.get("link", ""))
        except ValueError as error:
            self.notify("youtube_lookup_error", str(error), request_id=request)
            return
        existing = self.library.youtube_lecture(video)
        if existing is not None:
            self.notify("youtube_exists", existing)
            return

        def _look_up():
            try:
                event, value = "youtube_found", youtube.look_up(video)
            except ValueError as error:
                event, value = "youtube_lookup_error", str(error)
            GLib.idle_add(lambda: self.notify(event, value, request_id=request))

        # Daemon: closing the window never waits for YouTube.
        Thread(target=_look_up, daemon=True).start()

    def _handle_youtube_file(self):
        if self.job or self.setup_job:
            return
        chosen = self.choose("Choose captions or a recording", (".srt", ".vtt", *AUDIO),
                             "Captions or recording · SRT, VTT, WAV, MP3, M4A")
        if not chosen:
            return
        self.youtube_path = chosen
        if chosen.suffix.lower() in AUDIO and not self._speech_ready():
            self.speech_for_youtube = True
            self._ask_for_speech_setup()
        else:
            self._notify_youtube_file()

    def _handle_youtube_add(self, message):
        if self.job or self.setup_job or self.delete_busy or self.rename_busy:
            self.notify("youtube_error", "Wait for the running import or class change to finish.")
            return
        source = message.get("source")
        try:
            video = youtube.video_id(message.get("link", ""))
            existing = self.library.youtube_lecture(video)
            if existing is not None:
                self.notify("youtube_exists", existing)
                return
            if source == "ytdlp" and message.get("permitted") is not True:
                raise ValueError("Confirm that you have permission to download from this video.")
            if source == "file" and not self.youtube_path:
                raise ValueError("Choose an SRT, VTT or recording file.")
            if source not in ("ytdlp", "paste", "file"):
                raise ValueError("Choose where the words come from.")
        except ValueError as error:
            self.notify("youtube_error", str(error))
            return
        job = ImportJob()
        job.progress = lambda percent: self._idle_import_progress(job, percent)
        self.job = job
        self.import_thread = Thread(target=self.import_youtube, args=(video, self.youtube_path, message, job))
        self.import_thread.start()
        self.notify("youtube_started")

    def _handle_check_updates(self):
        result = updates.check()

        def _deliver():
            self.update_check_busy = False
            if result["status"] == "newer":
                self.newer_release = result["latest"]
            self.notify("update_checked", result)
            return False

        GLib.idle_add(_deliver)

    def _submit_account_op(self, fn, *args):
        self._account_executor.submit(fn, *args)

    def _start_critical_thread(self, fn, *args):
        def _runner():
            try:
                fn(*args)
            finally:
                with self._critical_lock:
                    self._critical_threads.discard(thread)

        thread = Thread(target=_runner, daemon=False)
        with self._critical_lock:
            self._critical_threads.add(thread)
        thread.start()

    def _idle_notify(self, event, value=None, **details):
        # PyGObject GLib.idle_add accepts positional args and priority only, not arbitrary kwargs.
        def _deliver():
            self.notify(event, value, **details)
            return False

        GLib.idle_add(_deliver)

    def _idle_notify_accounts(self):
        def _deliver():
            self.notify("accounts", self.accounts_payload())
            return False

        GLib.idle_add(_deliver)

    def _busy_reason_for_delete(self) -> str | None:
        if self.delete_busy:
            return "Another class deletion is already in progress."
        if self.rename_busy:
            return "Wait for the class edit to finish before deleting a class."
        if self.job:
            return "Wait for the current import and transcription to finish before deleting a class."
        if self.map_busy:
            return "Wait for mapping to finish before deleting a class."
        if self.notes_busy:
            return "Wait for study notes generation or cancellation to finish before deleting a class."
        return None

    def _busy_reason_for_rename(self) -> str | None:
        if self.rename_busy:
            return "Another class edit is already in progress."
        if self.delete_busy:
            return "Wait for class deletion to finish before editing a class."
        if self.job:
            return "Wait for the current import and transcription to finish before editing a class."
        if self.map_busy:
            return "Wait for mapping to finish before editing a class."
        if self.notes_busy:
            return "Wait for study notes generation or cancellation to finish before editing a class."
        return None

    def _idle_finish_rename(self, event, value=None, **details):
        def _deliver():
            self.rename_busy = False
            self.notify(event, value, **details)
            return False

        GLib.idle_add(_deliver)

    def _handle_rename_lecture(self, message: dict):
        req_id = message.get("request_id")
        raw_id = message.get("lecture")
        if not isinstance(req_id, str) or not req_id.strip():
            self.notify(
                "rename_error",
                "Invalid edit request.",
                lecture=raw_id,
                request_id=req_id,
                status="invalid",
            )
            return
        if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
            self.notify(
                "rename_error",
                "Invalid class identifier.",
                lecture=raw_id,
                request_id=req_id,
                status="invalid",
            )
            return
        expected_course = message.get("course")
        expected_title = message.get("title")
        expected_day = message.get("day")
        expected_sample = message.get("sample")
        raw_new_title = message.get("new_title")
        if (
            not isinstance(expected_course, str)
            or not isinstance(expected_title, str)
            or not isinstance(expected_day, str)
            or not isinstance(expected_sample, bool)
        ):
            self.notify(
                "rename_error",
                "Missing class identity details for the edit.",
                lecture=raw_id,
                request_id=req_id,
                status="invalid",
            )
            return
        try:
            trimmed = self.library.validate_title(raw_new_title)
            new_course = self.library.validate_course(message.get("new_course", expected_course))
        except ValueError as error:
            self.notify(
                "rename_error",
                str(error),
                lecture=raw_id,
                request_id=req_id,
                status="invalid",
            )
            return
        if trimmed == expected_title and new_course == expected_course:
            self.notify(
                "rename_error",
                "Change the title or course before saving.",
                lecture=raw_id,
                request_id=req_id,
                status="unchanged",
            )
            return
        busy = self._busy_reason_for_rename()
        if busy:
            self.notify(
                "rename_error",
                busy,
                lecture=raw_id,
                request_id=req_id,
                status="busy",
            )
            return
        self.rename_busy = True

        def _worker():
            try:
                result = self.library.rename_lecture(
                    raw_id,
                    trimmed,
                    new_course=new_course,
                    expected_course=expected_course,
                    expected_title=expected_title,
                    expected_day=expected_day,
                    expected_sample=expected_sample,
                )
            except ValueError as error:
                self._idle_finish_rename(
                    "rename_error",
                    scrub_secrets(str(error)),
                    lecture=raw_id,
                    request_id=req_id,
                    status="invalid",
                )
                return
            except (sqlite3.Error, OSError) as error:
                self._idle_finish_rename(
                    "rename_error",
                    scrub_secrets(str(error)),
                    lecture=raw_id,
                    request_id=req_id,
                    status="error",
                )
                return
            status = result.get("status")
            if status == "renamed":
                self._idle_finish_rename(
                    "lecture_renamed",
                    result,
                    lecture=raw_id,
                    request_id=req_id,
                )
            elif status == "unchanged":
                self._idle_finish_rename(
                    "rename_error",
                    "Change the title or course before saving.",
                    lecture=raw_id,
                    request_id=req_id,
                    status="unchanged",
                )
            elif status == "not_found":
                self._idle_finish_rename(
                    "rename_error",
                    "This class was already removed from the library.",
                    lecture=raw_id,
                    request_id=req_id,
                    status="not_found",
                )
            else:
                self._idle_finish_rename(
                    "rename_error",
                    "This class changed before your edit was saved. Review it and try again.",
                    lecture=raw_id,
                    request_id=req_id,
                    status="stale",
                )

        self._start_critical_thread(_worker)

    def _idle_finish_photo(self, event, value=None, **details):
        def _deliver():
            self.photo_busy = False
            self.notify(event, value, **details)
            return False

        GLib.idle_add(_deliver)

    def _handle_add_photos(self, message: dict):
        raw_id = message.get("lecture")
        if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
            self.notify("photo_error", "Invalid class identifier.", lecture=raw_id)
            return
        if self.photo_busy or self.delete_busy or self.rename_busy or self.job:
            self.notify("photo_error", "Wait for the current operation to finish before adding photos.", lecture=raw_id)
            return
        paths = self.choose_photos()
        if not paths:
            return
        self.photo_busy = True

        def _worker():
            try:
                photos = self.library.add_photos(raw_id, paths)
            except (ValueError, OSError, sqlite3.Error) as error:
                self._idle_finish_photo("photo_error", scrub_secrets(str(error)), lecture=raw_id)
                return
            self._idle_finish_photo("photos_updated", photos, lecture=raw_id, added=len(paths))

        self._start_critical_thread(_worker)

    def _handle_delete_photo(self, message: dict):
        raw_id = message.get("lecture")
        photo_id = message.get("photo_id")
        if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0 or not is_safe_photo_id(photo_id):
            self.notify("photo_error", "Invalid photo identifier.", lecture=raw_id)
            return
        if self.photo_busy or self.delete_busy or self.rename_busy:
            self.notify("photo_error", "Wait for the current operation to finish before removing a photo.", lecture=raw_id)
            return
        self.photo_busy = True

        def _worker():
            try:
                result = self.library.delete_photo(raw_id, photo_id)
                photos = self.library.photos(raw_id)
            except (ValueError, OSError, sqlite3.Error) as error:
                self._idle_finish_photo("photo_error", scrub_secrets(str(error)), lecture=raw_id)
                return
            self._idle_finish_photo(
                "photos_updated",
                photos,
                lecture=raw_id,
                removed=photo_id,
                cleanup_status=result.get("cleanup_status"),
                cleanup_error=result.get("cleanup_error"),
            )

        self._start_critical_thread(_worker)

    def _idle_finish_delete(self, event, value=None, **details):
        def _deliver():
            self.delete_busy = False
            self.notify(event, value, **details)
            return False

        GLib.idle_add(_deliver)

    def _handle_delete_lecture(self, message: dict):
        req_id = message.get("request_id")
        raw_id = message.get("lecture")
        if not isinstance(req_id, str) or not req_id.strip():
            self.notify(
                "delete_error",
                "Invalid delete request.",
                lecture=raw_id,
                request_id=req_id,
                status="invalid",
            )
            return
        if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
            self.notify(
                "delete_error",
                "Invalid class identifier.",
                lecture=raw_id,
                request_id=req_id,
                status="invalid",
            )
            return
        expected_course = message.get("course")
        expected_title = message.get("title")
        expected_day = message.get("day")
        expected_sample = message.get("sample")
        if (
            not isinstance(expected_course, str)
            or not isinstance(expected_title, str)
            or not isinstance(expected_day, str)
            or not isinstance(expected_sample, bool)
        ):
            self.notify(
                "delete_error",
                "Missing class identity details for confirmation.",
                lecture=raw_id,
                request_id=req_id,
                status="invalid",
            )
            return
        busy = self._busy_reason_for_delete()
        if busy:
            self.notify(
                "delete_error",
                busy,
                lecture=raw_id,
                request_id=req_id,
                status="busy",
            )
            return
        self.delete_busy = True

        def _worker():
            try:
                result = self.library.delete_lecture(
                    raw_id,
                    expected_course=expected_course,
                    expected_title=expected_title,
                    expected_day=expected_day,
                    expected_sample=expected_sample,
                )
            except (ValueError, sqlite3.Error, OSError) as error:
                self._idle_finish_delete(
                    "delete_error",
                    scrub_secrets(str(error)),
                    lecture=raw_id,
                    request_id=req_id,
                    status="error",
                )
                return
            status = result.get("status")
            if status == "deleted":
                self._idle_finish_delete(
                    "lecture_deleted",
                    result,
                    lecture=raw_id,
                    request_id=req_id,
                )
            elif status == "not_found":
                self._idle_finish_delete(
                    "delete_error",
                    "This class was already removed from the library.",
                    lecture=raw_id,
                    request_id=req_id,
                    status="not_found",
                )
            else:
                self._idle_finish_delete(
                    "delete_error",
                    "This class changed before deletion. Refresh and try again.",
                    lecture=raw_id,
                    request_id=req_id,
                    status="stale",
                )

        self._start_critical_thread(_worker)

    def confirm_close(self, *_) -> bool:
        """True keeps the window open."""
        if not self.job:
            return False
        dialog = Gtk.MessageDialog(
            transient_for=self.window,
            modal=True,
            message_type=Gtk.MessageType.QUESTION,
            text="Close while a lecture is importing?",
        )
        dialog.format_secondary_text("The import stops and no lecture is added. Your original file is not changed.")
        dialog.add_buttons("Keep importing", Gtk.ResponseType.CANCEL, "Close and stop import", Gtk.ResponseType.CLOSE)
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        self.close_question = dialog
        answer = dialog.run()
        self.close_question = None
        dialog.destroy()
        return answer != Gtk.ResponseType.CLOSE

    def _idle_import_progress(self, job, percent):
        def _deliver():
            if job is self.job and not job.cancelled:
                self.notify("import_progress", percent)
            return False

        GLib.idle_add(_deliver)

    def _idle_finish_import(self, job, event, value):
        def _deliver():
            if job is self.job:
                self.job = None
                self.import_thread = None
                # Its warning is no longer true once the import has ended; the window stays open.
                if getattr(self, "close_question", None):
                    self.close_question.response(Gtk.ResponseType.CANCEL)
            self.notify(event, value)
            return False

        GLib.idle_add(_deliver)

    def _handle_select_account(self, account_id):
        try:
            self.selection_epoch += 1
            if account_id in (None, ""):
                self.vault.select(None)
            else:
                chosen = self.vault.get_account(str(account_id))
                if chosen and chosen.provider not in PROVIDER_IDS:
                    raise ValueError("This account type was retired. Choose one listed in AI Accounts instead.")
                self.vault.select(str(account_id))
            self._idle_notify_accounts()
        except (ValueError, OSError) as error:
            self._idle_notify("account_error", scrub_secrets(str(error)))

    def _handle_select_model(self, account_id: str, model: str):
        try:
            self.vault.update_model(str(account_id), str(model).strip())
            self._idle_notify_accounts()
        except (ValueError, OSError) as error:
            self._idle_notify("account_error", scrub_secrets(str(error)))

    def _handle_connect_claude(self, api_key: str, model: str):
        """Check the key against the model list (no lecture text leaves) before it is stored."""
        key = str(api_key).strip()
        try:
            if not key:
                raise ValueError("Paste your Anthropic API key first.")
            models = [m for m in ClaudeAPIClient(self.claude_base_url).list_models(key) if m in CLAUDE_RATES]
            if not models:
                raise ValueError("This key has no Claude model with a verified price, so the spending cap cannot be enforced.")
            info = provider_info("claude_api")
            current = self.vault.get_account("claude_api")
            chosen = kept_model(
                str(model).strip() or (current.model if current else ""),
                models,
                DEFAULT_CLAUDE_MODEL if DEFAULT_CLAUDE_MODEL in models else models[0],
            )
            self.selection_epoch += 1
            self.vault.upsert_account(
                AccountMeta(
                    id="claude_api",
                    provider="claude_api",
                    label=info["name"],
                    status="connected",
                    billing_note=info["billing_note"],
                    usage_note="Billed by Anthropic to your API key",
                    available_models=tuple(models),
                    model=chosen,
                    model_names={model: model for model in models},
                    models_fetched_at=time.time(),
                ),
                {"api_key": key},
                select=True,
                require_keyring=True,
            )
            self._idle_notify_accounts()
            self._idle_notify("account_notice", "Claude key checked and saved. Nothing was sent from a lecture.")
        except (ProviderError, ValueError, OSError) as error:
            self._idle_notify("account_error", scrub_secrets(str(error), (key,) if key else ()))

    def _save_program_account(self, provider: str, names: dict[str, str], usage_note: str, default: str):
        """Claude Code and Codex keep their own sign-in, so only the account's details are saved."""
        info = provider_info(provider)
        current = self.vault.get_account(provider)
        chosen = kept_model(current.model if current else "", names, default)
        self.selection_epoch += 1
        self.vault.upsert_account(
            AccountMeta(
                id=provider,
                provider=provider,
                label=info["name"],
                status="connected",
                billing_note=info["billing_note"],
                usage_note=usage_note,
                available_models=tuple(names),
                model=chosen,
                model_names=names,
                models_fetched_at=time.time(),
            ),
            select=True,
        )
        self._idle_notify_accounts()

    def _handle_connect_claude_code(self):
        try:
            plan = ClaudeCodeClient().plan()
            self._save_program_account(
                "claude_code", dict(CLAUDE_PLAN_MODELS), f"Claude {plan} plan", DEFAULT_CLAUDE_MODEL
            )
            self._idle_notify("account_notice", "Claude Code is signed in with your Claude plan. Nothing was sent from a lecture.")
        except (ProviderError, ValueError, OSError) as error:
            self._idle_notify("account_error", scrub_secrets(str(error)))

    def _handle_connect_codex(self):
        try:
            plan, names = CodexClient().account_and_models()
            self._save_program_account("codex", names, f"ChatGPT {plan} plan", next(iter(names)))
            self._idle_notify("account_notice", "Codex is signed in with ChatGPT. Nothing was sent from a lecture.")
        except (ProviderError, ValueError, OSError) as error:
            self._idle_notify("account_error", scrub_secrets(str(error)))

    def _handle_refresh_models(self, account_id: str):
        try:
            account = self.vault.get_account(account_id)
            if not account:
                raise ValueError("That account is no longer connected.")
            refreshed = refresh_account_models(
                self.vault, account, chatgpt_config=self.chatgpt_config, claude_base_url=self.claude_base_url
            )
            gone = bool(account.model) and refreshed.model != account.model
            self._idle_notify(
                "account_notice",
                f"Model list refreshed. {account.model} is no longer listed, so choose another model."
                if gone
                else "Model list refreshed.",
            )
        except (ProviderError, ValueError, OSError) as error:
            self._idle_notify("account_error", scrub_secrets(str(error)))
        finally:
            self._idle_notify_accounts()

    def _handle_delete_gemma_files(self):
        try:
            if self.notes_busy:
                raise ValueError("Wait for the running study notes before deleting files.")
            freed = delete_gemma_files(self.library.directory)
            self.notify("gemma_files", gemma_files_status(self.library.directory))
            self.notify("account_notice", f"Deleted downloaded Gemma files ({freed / 1e9:.2f} GB freed).")
        except (ValueError, OSError) as error:
            self.notify("account_error", scrub_secrets(str(error)))

    def _next_signin_seq(self) -> int:
        with self._signin_lock:
            self._signin_seq += 1
            return self._signin_seq

    def _current_signin_seq(self) -> int:
        with self._signin_lock:
            return self._signin_seq

    def _active_pending_signin(self, attempt_id: str | None = None) -> dict | None:
        with self._signin_lock:
            pending = self._pending_signin
            if (
                not pending
                or (attempt_id is not None and (not attempt_id or pending["attempt_id"] != attempt_id))
                or pending["callback_result"].done.is_set()
                or time.monotonic() >= pending["deadline"]
            ):
                return None
            return {
                "attempt_id": pending["attempt_id"],
                "attempt_seq": pending["attempt_seq"],
                "auth_url": pending["auth_url"],
                "open_failed": bool(pending["open_failed"]),
            }

    def _pending_signin_payload(self, attempt_id: str | None = None) -> dict | None:
        return self._active_pending_signin(attempt_id)

    def _idle_notify_signin_state(self, attempt_id: str):
        def _deliver():
            # Revalidate on the GTK thread so a delayed snapshot never revives an ended attempt.
            payload = self._pending_signin_payload(attempt_id)
            if payload is not None:
                self.notify("chatgpt_signin_state", payload)
            return False

        GLib.idle_add(_deliver)

    def _clear_pending_signin(self, attempt_id: str | None = None) -> dict | None:
        with self._signin_lock:
            pending = self._pending_signin
            if not pending:
                return None
            if attempt_id is not None and pending["attempt_id"] != attempt_id:
                return None
            self._pending_signin = None
            return pending

    def _shutdown_callback_server(self, pending: dict | None):
        if not pending or pending.get("server") is None:
            return
        with self._signin_lock:
            if pending.get("shutdown_started"):
                return
            pending["shutdown_started"] = True
        server = pending["server"]

        def _close_server():
            try:
                server.shutdown()
                server.server_close()
            except OSError:
                pass

        Thread(target=_close_server, daemon=True).start()

    def _sync_notify_clear(self, attempt_id: str, attempt_seq: int, timeout: float = 1.5) -> bool:
        payload = json.dumps(
            {
                "event": "chatgpt_signin_cleared",
                "value": None,
                "attempt_id": attempt_id,
                "attempt_seq": attempt_seq,
            }
        )
        script = f"window.receive({payload})"
        owner = getattr(self, "_clipboard_owner", None)
        view = getattr(self, "view", None)
        if self._closing or view is None or not hasattr(view, "evaluate_javascript"):
            if owner is not None:
                GLib.idle_add(lambda: (owner.clear(), False)[1])
            return False
        main_context = GLib.MainContext.default()
        if main_context.is_owner():
            if owner is not None:
                owner.clear()
            try:
                view.evaluate_javascript(script, -1)
                return True
            except Exception:
                return False
        done = Event()
        outcome = {"ok": False}

        def _on_eval_done(webview, res, _user_data):
            try:
                webview.evaluate_javascript_finish(res)
                outcome["ok"] = True
            except Exception:
                outcome["ok"] = False
            finally:
                done.set()

        def _deliver():
            if owner is not None:
                owner.clear()
            if self._closing:
                done.set()
                return False
            try:
                view.evaluate_javascript(script, -1, None, None, None, _on_eval_done, None)
            except Exception:
                done.set()
            return False

        GLib.idle_add(_deliver)
        return done.wait(timeout=timeout) and outcome["ok"] and not self._closing

    def _launch_browser_async(self, attempt_id: str, attempt_seq: int, *, initial: bool):
        def _runner():
            # Look up the live desktop address right before opening so ended attempts never launch.
            active = self._active_pending_signin(attempt_id)
            if not active:
                return
            try:
                safe_url = _safe_pending_auth_url(active["auth_url"])
                opened = bool(webbrowser.open(safe_url))
            except Exception:
                opened = False
            with self._signin_lock:
                current = self._pending_signin
                still_active = (
                    current is not None
                    and current["attempt_id"] == attempt_id
                    and not current["callback_result"].done.is_set()
                    and time.monotonic() < current["deadline"]
                )
                if still_active:
                    current["open_failed"] = not opened
            if not still_active:
                return
            if opened:
                self._idle_notify(
                    "chatgpt_signin_status",
                    "Opened the sign-in page in your browser.",
                    attempt_id=attempt_id,
                    attempt_seq=attempt_seq,
                    status="opened",
                    error=False,
                )
            else:
                msg = (
                    "Could not open your browser automatically. Use Open the sign-in page or Copy address below to finish on this computer."
                    if initial
                    else "Could not open your browser. Try again or copy the address to finish on this computer."
                )
                self._idle_notify(
                    "chatgpt_signin_status",
                    msg,
                    attempt_id=attempt_id,
                    attempt_seq=attempt_seq,
                    status="open_failed",
                    error=True,
                )

        Thread(target=_runner, daemon=True).start()

    def _handle_reopen_chatgpt_signin(self, attempt_id: str):
        active = self._active_pending_signin(attempt_id)
        if not active:
            self.notify(
                "chatgpt_signin_status",
                "That sign-in request is no longer active.",
                attempt_id=attempt_id,
                status="stale",
                error=True,
            )
            return
        self.notify(
            "chatgpt_signin_status",
            "Opening the sign-in page in your browser…",
            attempt_id=active["attempt_id"],
            attempt_seq=active["attempt_seq"],
            status="opening",
            error=False,
        )
        self._launch_browser_async(
            active["attempt_id"],
            active["attempt_seq"],
            initial=False,
        )

    def _handle_copy_chatgpt_signin(self, attempt_id: str):
        active = self._active_pending_signin(attempt_id)
        if not active:
            self.notify(
                "chatgpt_signin_status",
                "That sign-in request is no longer active.",
                attempt_id=attempt_id,
                status="stale",
                error=True,
            )
            return
        try:
            safe_url = _safe_pending_auth_url(active["auth_url"])
            owner = self._clipboard_owner
            if not owner.copy_text(safe_url):
                raise RuntimeError("Clipboard ownership refused.")
        except Exception:
            self.notify(
                "chatgpt_signin_status",
                "Could not copy the address. Select and copy it from the field instead.",
                attempt_id=active["attempt_id"],
                attempt_seq=active["attempt_seq"],
                status="copy_failed",
                error=True,
            )
            return
        self.notify(
            "chatgpt_signin_status",
            "Sign-in address copied. Keep it private.",
            attempt_id=active["attempt_id"],
            attempt_seq=active["attempt_seq"],
            status="copied",
            error=False,
        )

    def _handle_connect_chatgpt(
        self,
        start_epoch: int,
        existing_id: str | None = None,
        attempt_id: str | None = None,
    ):
        pending_record = None
        attempt_id = attempt_id or secrets.token_hex(8)
        attempt_seq = self._next_signin_seq()
        cleared = False
        try:
            client = ChatGPTPlanClient()
            info = provider_info("chatgpt_plan")
            existing = self.vault.get_account(existing_id) if existing_id else None
            if existing_id and not existing:
                raise ValueError("The account you tried to reconnect no longer exists.")
            pending_client_id = None if existing_id else self.vault.pop_pending_registration()
            expected_client_id = existing.client_id if existing else pending_client_id

            state = secrets.token_urlsafe(24)
            nonce = secrets.token_urlsafe(24)
            verifier, challenge = make_pkce_pair()
            server, redirect_uri, callback_result = _start_loopback_callback(state)
            # Claim listener cleanup immediately so failures before activation still close it.
            pending_record = {
                "attempt_id": attempt_id,
                "attempt_seq": attempt_seq,
                "auth_url": "",
                "deadline": 0.0,
                "open_failed": False,
                "server": server,
                "callback_result": callback_result,
                "shutdown_started": False,
            }
            if hasattr(server, "RequestHandlerClass"):
                server.RequestHandlerClass.timeout = 2.0
            if hasattr(server, "socket"):
                try:
                    server.socket.settimeout(0.5)
                except OSError:
                    pass
            # Omit id_token_hint at source so the same outbound URL is safe to display and copy.
            auth_url = _safe_pending_auth_url(
                client.build_authorize_url(
                    redirect_uri=redirect_uri,
                    ext_agent_host_id=self.vault.host_id(),
                    state=state,
                    nonce=nonce,
                    code_challenge=challenge,
                    existing_client_id=expected_client_id,
                    id_token_hint=None,
                )
            )
            deadline = time.monotonic() + SIGNIN_TIMEOUT_SECONDS
            pending_record["auth_url"] = auth_url
            pending_record["deadline"] = deadline
            with self._signin_lock:
                if self._closing:
                    raise ProviderError("Sign-in cancelled because Lecture Atlas is closing.")
                self._pending_signin = pending_record
            self._idle_notify_signin_state(attempt_id)
            self._launch_browser_async(attempt_id, attempt_seq, initial=True)
            start_disconnect_epoch = self._disconnect_epochs.get(existing_id, 0) if existing_id else 0
            remaining = max(0.0, deadline - time.monotonic())
            try:
                code, issued_client_id, resource = client.wait_for_callback(
                    callback_result,
                    expected_client_id=expected_client_id,
                    timeout=remaining,
                )
            finally:
                # Require confirmed clearance before starting token exchange.
                self._clear_pending_signin(attempt_id)
                cleared_ok = self._sync_notify_clear(attempt_id, attempt_seq)
                cleared = True
            if not cleared_ok:
                if self._closing:
                    raise ProviderError("Sign-in cancelled because Lecture Atlas is closing.")
                raise ProviderError("Could not clear the sign-in address before completing sign-in. Start a fresh attempt.")
            try:
                secret_record, identity = client.exchange_code(
                    client_id=issued_client_id,
                    code=code,
                    redirect_uri=redirect_uri,
                    code_verifier=verifier,
                    resource=resource,
                    expected_nonce=nonce,
                )
            except ProviderError as exchange_error:
                if not existing and exchange_error.error_code == "invalid_grant":
                    # Retain only the issued client_id outside verified accounts so the next attempt requests a fresh code.
                    self.vault.save_pending_registration(issued_client_id)
                raise
            account_id = f"chatgpt:{identity['sub']}:{issued_client_id}"
            if existing and existing.id != account_id:
                raise ProviderError(
                    "Signed-in account identity or client registration does not match the saved account."
                )
            models = client.fetch_models(secret_record["access_token"])

            def _commit_login() -> str:
                with self.vault.session_lock(account_id):
                    if existing_id and self._disconnect_epochs.get(existing_id, 0) != start_disconnect_epoch:
                        return "discarded"
                    current = self.vault.get_account(account_id)
                    if existing_id and not current:
                        return "discarded"
                    chosen_model = kept_model(current.model if current else "", models, next(iter(models)))
                    label_id = identity["email"] or identity["name"] or identity["sub"][:12]
                    tag = _distinct_client_tag(issued_client_id)
                    should_select = self.selection_epoch == start_epoch
                    self.vault.upsert_account(
                        AccountMeta(
                            id=account_id,
                            provider="chatgpt_plan",
                            label=f"{info['name']} ({label_id} · {tag})",
                            status="connected",
                            billing_note=info["billing_note"],
                            usage_note=identity["plan"],
                            identity=label_id,
                            client_id=issued_client_id,
                            scopes=identity["scopes"],
                            available_models=tuple(models),
                            model=chosen_model,
                            model_names=models,
                            models_fetched_at=time.time(),
                            expires_at=identity["expires_at"],
                        ),
                        secret_payload=secret_record,
                        select=should_select,
                    )
                    return "selected" if should_select else "unselected"

            # Commit through the drained account executor so close() never orphans a token mid-write.
            commit_outcome = self._account_executor.submit(_commit_login).result()
            if commit_outcome == "discarded":
                self._idle_notify(
                    "account_notice",
                    "Reconnect was discarded because the account was disconnected.",
                )
                return
            self._idle_notify_accounts()
            self._idle_notify(
                "account_notice",
                "ChatGPT plan connected."
                if commit_outcome == "selected"
                else "ChatGPT plan connected without replacing your current selection.",
            )
        except (ProviderError, ValueError, OSError) as error:
            self._idle_notify("account_error", scrub_secrets(str(error)))
        finally:
            if not cleared:
                self._clear_pending_signin(attempt_id)
                self._idle_notify("chatgpt_signin_cleared", attempt_id=attempt_id, attempt_seq=attempt_seq)
            with self._signin_lock:
                self.login_busy = False
            self._idle_notify("login_done", attempt_id=attempt_id, attempt_seq=attempt_seq)
            self._shutdown_callback_server(pending_record)

    def _handle_disconnect_account(self, account_id: str):
        try:
            with self.vault.session_lock(account_id):
                acct = self.vault.get_account(account_id)
                notice_text = "Account disconnected."
                if acct and acct.provider == "chatgpt_plan" and acct.credential_backend:
                    try:
                        secret = self.vault.get_secret(account_id) or {}
                        refresh_token = str(secret.get("refresh_token", ""))
                        client_id = str(secret.get("client_id") or acct.client_id)
                        _, detail = ChatGPTPlanClient().revoke_refresh_token(
                            client_id=client_id,
                            refresh_token=refresh_token,
                        )
                        notice_text = detail
                    except (ProviderError, ValueError, OSError):
                        notice_text = "Removed locally only; remote revocation could not be reached."
                self.selection_epoch += 1
                self._disconnect_epochs[account_id] = self._disconnect_epochs.get(account_id, 0) + 1
                self.vault.disconnect(account_id)
            self._idle_notify_accounts()
            self._idle_notify("account_notice", notice_text)
        except (ValueError, OSError) as error:
            self._idle_notify("account_error", scrub_secrets(str(error)))
        finally:
            self.disconnect_busy = False

    def _handle_preview_sample_test(self, message: dict):
        try:
            account = self.vault.get_account(str(message.get("account_id", "")))
            if not account or account.provider not in NOTES_PROVIDERS:
                raise ValueError("Connect an account in AI Accounts first.")
            preview = prepare_sample_test(account)
            estimate = notes_estimate(preview, account.provider, account.model)
            short = f"worst case ${estimate['worst_case_usd']:.2f}" if estimate["billable"] else "no separate bill"
            self.notify(
                "sample_test_preview",
                {"account_id": account.id, "sha256": preview.sha256, "estimated_cost_short": short},
            )
        except (ValueError, TypeError, sqlite3.Error, OSError) as error:
            self.notify("account_error", scrub_secrets(str(error)))
            self._idle_notify_accounts()

    def _handle_run_sample_test(self, message: dict):
        try:
            result = run_sample_test(
                self.vault,
                str(message.get("account_id", "")),
                approved_sha256=str(message.get("approved_sha256", "")),
                max_cost_usd=message.get("max_cost_usd"),
                chatgpt_config=self.chatgpt_config,
                claude_base_url=self.claude_base_url,
                cancel_event=self._notes_cancel,
            )
            self._idle_notify(
                "account_notice",
                f"Sample test passed: {result['topics']} topics and {result['formulas']} formulas from two requests. No lecture of yours was read or changed.",
                sample=True,
            )
        except (ProviderError, ValueError, TypeError, sqlite3.Error, OSError, RecursionError) as error:
            self._idle_notify("account_error", scrub_secrets(str(error)), sample=True)
        finally:
            self.notes_busy = False
            self._idle_notify_accounts()

    def _handle_preview_notes_consent(self, message: dict):
        try:
            preview = prepare_cloud_notes_preview(
                self.library,
                int(message["lecture"]),
                message.get("options"),
                account_id=str(message.get("account_id", "")),
                provider=str(message.get("provider", "")),
                model=str(message.get("model", "")),
                include_reconstruction=bool(message.get("include_reconstruction", False)),
                max_cost_usd=message.get("max_cost_usd"),
                photo_ids=message.get("photo_ids"),
            )
            payload = preview.to_dict()
            payload["request_id"] = message.get("request_id")
            options = RedactionOptions.from_dict(message.get("options"))
            payload["first_reply_kept"] = held_reply(self.first_replies, preview, options) is not None
            self.notify("notes_consent_preview", payload)
        except (ValueError, TypeError, sqlite3.Error, OSError) as error:
            self.notify("notes_consent_error", scrub_secrets(str(error)))

    def _handle_run_study_notes(self, message: dict):
        lecture_id = None
        req_id = message.get("request_id")
        try:
            lecture_id = int(message["lecture"])

            def on_progress(info):
                self._idle_notify("notes_progress", info, lecture=lecture_id, request_id=req_id)

            saved = run_cloud_notes(
                self.library,
                self.vault,
                lecture_id,
                account_id=message.get("account_id"),
                redaction_options=message.get("options"),
                approved_sha256=str(message.get("approved_sha256", "")),
                expected_provider=str(message.get("expected_provider", "")),
                expected_model=str(message.get("expected_model", "")),
                sharing_confirmed=bool(message.get("sharing_confirmed", False)),
                include_reconstruction=bool(message.get("include_reconstruction", False)),
                max_cost_usd=message.get("max_cost_usd"),
                photo_ids=message.get("photo_ids"),
                chatgpt_config=self.chatgpt_config,
                claude_base_url=self.claude_base_url,
                cancel_event=self._notes_cancel,
                progress_callback=on_progress,
                kept=self.first_replies,
            )
            concept_map = self.library.concept_map(lecture_id)
            self._idle_notify(
                "notes_saved",
                {"notes": saved, "concept_map": concept_map},
                lecture=lecture_id,
                request_id=req_id,
            )
        except (ProviderError, ValueError, TypeError, sqlite3.Error, OSError, RecursionError) as error:
            self._idle_notify(
                "notes_error",
                scrub_secrets(str(error)),
                lecture=lecture_id,
                request_id=req_id,
            )
            self._idle_notify_accounts()
        finally:
            self.notes_busy = False

    def _handle_toggle_checklist(self, lecture_id, item_id: str, checked: bool):
        try:
            updated = self.library.set_checklist_tick(int(lecture_id), item_id, checked)
            self.notify("checklist_updated", updated, lecture=int(lecture_id))
        except (ValueError, TypeError, sqlite3.Error) as error:
            self.notify("notes_error", scrub_secrets(str(error)))

    def _handle_preview_consent(
        self,
        lecture_id,
        options,
        request_id,
        *,
        account_id: str = "",
        provider: str = "",
        endpoint: str = "",
        model: str = "",
        include_explanations: bool = False,
        max_cost_usd: object = None,
    ):
        try:
            preview = prepare_consent_preview(
                self.library,
                int(lecture_id),
                options,
                account_id=account_id,
                provider=provider,
                endpoint=endpoint,
                model=model,
                include_explanations=include_explanations,
                max_cost_usd=max_cost_usd,
            )
            payload = preview.to_dict()
            payload["request_id"] = request_id
            self.notify("consent_preview", payload)
        except (ValueError, TypeError, sqlite3.Error, OSError) as error:
            self.notify("consent_error", scrub_secrets(str(error)))

    def _handle_run_map(self, message: dict):
        lecture_id = None
        req_id = message.get("request_id")
        try:
            lecture_id = int(message["lecture"])
            result = run_mapping(
                self.library,
                self.vault,
                lecture_id,
                account_id=message.get("account_id"),
                redaction_options=message.get("options"),
                approved_sha256=str(message.get("approved_sha256", "")),
                expected_provider=str(message.get("expected_provider", "")),
                expected_endpoint=str(message.get("expected_endpoint", "")),
                expected_model=str(message.get("expected_model", "")),
                sharing_confirmed=bool(message.get("sharing_confirmed", False)),
                include_explanations=bool(message.get("include_explanations", False)),
                max_cost_usd=message.get("max_cost_usd"),
                chatgpt_config=self.chatgpt_config,
                claude_base_url=self.claude_base_url,
                cancel_event=self._map_cancel,
            )
            self._idle_notify("mapped", result, lecture=lecture_id, request_id=req_id)
        except (ProviderError, ValueError, TypeError, sqlite3.Error, OSError, RecursionError) as error:
            self._idle_notify(
                "map_error",
                scrub_secrets(str(error)),
                lecture=lecture_id,
                request_id=req_id,
            )
            self._idle_notify_accounts()
        finally:
            self.map_busy = False

    def import_youtube(self, video, path, message, job):
        course, title, day = (str(message.get(name, "")) for name in ("course", "title", "day"))
        speech = asr.FasterWhisper(job.run)
        saving = {"video": video, "before_save": job.seal}
        try:
            if message["source"] == "paste":
                passages = youtube.read_pasted(str(message.get("text", "")))
                lecture = self.library.import_passages(passages, course, title, day, **saving)
            elif message["source"] == "file":
                lecture = self.library.import_file(path, course, title, day, speech, run=job.run, **saving)
            else:
                with youtube.fetch(video, self.library.directory, job.run) as found:
                    if isinstance(found, list):
                        lecture = self.library.import_passages(found, course, title, day, **saving)
                    else:
                        # The downloaded sound is not kept, so this lecture has no replay.
                        lecture = self.library.import_file(
                            found, course, title, day, speech, run=job.run, keep_replay=False, **saving
                        )
        except AlreadyInLibrary as error:
            self._idle_finish_import(job, "youtube_exists", error.lecture)
        except ValueError as error:
            if job.cancelled:
                self._idle_finish_import(job, "import_cancelled", None)
            else:
                self._idle_finish_import(job, "youtube_error", str(error))
        except (OSError, sqlite3.Error, wave.Error, EOFError):
            self._idle_finish_import(
                job,
                "youtube_error",
                "Cannot add this video. Check the file, FFmpeg and available disk space.",
            )
        else:
            self._idle_finish_import(job, "imported", lecture)

    def import_file(self, path, message, job):
        try:
            lecture = self.library.import_file(
                path,
                message["course"],
                message["title"],
                message["day"],
                asr.FasterWhisper(job.run),
                run=job.run,
                before_save=job.seal,
            )
        except ValueError as error:
            if job.cancelled:
                self._idle_finish_import(job, "import_cancelled", None)
            else:
                self._idle_finish_import(job, "import_error", str(error))
        except (OSError, sqlite3.Error, wave.Error, EOFError):
            self._idle_finish_import(
                job,
                "import_error",
                "Cannot import this file. Check its format, FFmpeg and available disk space.",
            )
        else:
            self._idle_finish_import(job, "imported", lecture)

    def notify(self, event, value=None, **details):
        payload = json.dumps(dict(event=event, value=value, **details))
        self.view.evaluate_javascript(f"window.receive({payload})", -1)

    def close(self, *_):
        with self._signin_lock:
            self._closing = True
            pending = self._pending_signin
            self._pending_signin = None
        if pending:
            pending["callback_result"].error = "Sign-in cancelled because Lecture Atlas closed."
            pending["callback_result"].done.set()
            self._shutdown_callback_server(pending)
        self._save_reading()
        owner = getattr(self, "_clipboard_owner", None)
        if owner is not None:
            owner.destroy()
        if self.job:
            self.job.cancel()
        if self.setup_job:
            self.setup_job.cancel()
        notes_cancel = getattr(self, "_notes_cancel", None)
        if notes_cancel is not None:
            notes_cancel.set()
        map_cancel = getattr(self, "_map_cancel", None)
        if map_cancel is not None:
            map_cancel.set()
        if self.import_thread and self.import_thread.is_alive():
            self.import_thread.join(timeout=5.0)
        self._account_executor.shutdown(wait=True, cancel_futures=False)
        with self._critical_lock:
            pending = list(self._critical_threads)
        for thread in pending:
            if thread.is_alive():
                thread.join(timeout=5.0)
        Gtk.main_quit()


def main():
    try:
        Gtk.Window.set_default_icon_from_file(str(Path(__file__).parent / "web" / "lecture-atlas.svg"))
    except GLib.Error as error:
        # A system without an SVG image loader still gets a working app, only without the icon.
        print(f"Window icon not set: {error.message}", file=sys.stderr)
    directory = Path(GLib.get_user_data_dir()) / "lecture-atlas"
    # One name per library, so a copy with its own data folder still gets its own window.
    digest = hashlib.sha256(bytes(directory.resolve())).hexdigest()[:16]
    app = Gtk.Application(application_id=f"io.github.lecture_atlas.L{digest}")
    try:
        app.register(None)
    except GLib.Error:
        app = None  # No session bus, or the first copy quit while being asked: open as usual.
    # Ask before the library is opened: opening it migrates and deletes pending files.
    if app and app.get_is_remote():
        app.run(None)  # activates the first copy, delivers that and unregisters
        return
    library = Library(directory)
    with serve(library) as url:
        desktop = Desktop(library, url)
        if app:
            app.connect("activate", lambda _: desktop.window.present())
        Gtk.main()


if __name__ == "__main__":
    main()
