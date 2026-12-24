import hashlib
import json
import secrets
import sqlite3
import subprocess
import time
import urllib.parse
import wave
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from threading import Event, Lock, Thread

import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import Gdk, GLib, Gtk, WebKit2

from .asr import FasterWhisper
from .audio_notes import (
    GEMMA_MODEL_LABEL,
    AudioNotesError,
    _is_managed_pair_path,
    find_local_gemma_status,
    pair_model_label,
    verify_local_gemma_readiness,
)
from .gemma_download import GemmaDownloader, GemmaDownloadError, scrub_download_error
from .intake import AUDIO, TRANSCRIPTS
from .library import Library
from .mapper import (
    import_prompt_pack,
    prepare_consent_preview,
    prepare_notes_consent_preview,
    run_mapping,
    run_study_notes,
)
from .providers import (
    PROVIDER_CATALOG,
    ChatGPTPlanClient,
    ProviderError,
    _start_loopback_callback,
    make_pkce_pair,
    provider_info,
    validate_loopback_url,
)
from .server import serve
from .vault import AccountMeta, AccountVault, scrub_secrets


class ImportJob:
    """Closing the window must not leave a decoder or model processing a recording."""

    def __init__(self):
        self.lock = Lock()
        self.process = None
        self.cancelled = False

    def run(self, command, **kwargs):
        with self.lock:
            if self.cancelled:
                raise ValueError("Import cancelled.")
            self.process = subprocess.Popen(command, **kwargs)
        stdout, stderr = self.process.communicate()
        with self.lock:
            code = self.process.returncode
            self.process = None
            if self.cancelled:
                raise ValueError("Import cancelled.")
        return subprocess.CompletedProcess(command, code, stdout, stderr)

    def cancel(self):
        with self.lock:
            self.cancelled = True
            if self.process:
                self.process.kill()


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
    def __init__(self, library, url, vault=None):
        self.library = library
        self.url = url
        self.vault = vault if vault is not None else AccountVault(library.directory)
        self.pending = None
        self.job = None
        self.import_thread = None
        self.map_busy = False
        self.notes_busy = False
        self.delete_busy = False
        self.rename_busy = False
        self._notes_mode = ""
        self._notes_cancel = Event()
        self.gemma_downloader = GemmaDownloader(self.library.directory)
        self._gemma_download_cancel = Event()
        self._gemma_download_busy = False
        self._gemma_verify_cancel = Event()
        self._gemma_verify_busy = False
        self.login_busy = False
        self.disconnect_busy = False
        self._closing = False
        self._signin_lock = Lock()
        self._signin_seq = 0
        self._pending_signin: dict | None = None
        self._clipboard_owner = _NonPersistentClipboardOwner()
        self.selection_epoch = 0
        self._disconnect_epochs: dict[str, int] = {}
        self.approved_packs: dict[int, dict] = {}
        self._account_executor = ThreadPoolExecutor(max_workers=1)
        self._critical_threads: set[Thread] = set()
        self._critical_lock = Lock()
        self.window = Gtk.Window(title="Lecture Atlas")
        self.window.set_default_size(1280, 840)
        self.window.set_size_request(820, 540)
        self.window.connect("destroy", self.close)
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

    def choose(self):
        chooser = Gtk.FileChooserDialog(
            title="Import a lecture", transient_for=self.window, action=Gtk.FileChooserAction.OPEN
        )
        chooser.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Open", Gtk.ResponseType.OK)
        chooser.set_default_response(Gtk.ResponseType.OK)
        files = Gtk.FileFilter()
        files.set_name("Audio or transcript · WAV, MP3, M4A, SRT, VTT, TXT")
        for suffix in [*AUDIO, *TRANSCRIPTS]:
            files.add_pattern("*" + suffix)
            files.add_pattern("*" + suffix.upper())
        chooser.add_filter(files)
        try:
            if chooser.run() == Gtk.ResponseType.OK and chooser.get_filename():
                return Path(chooser.get_filename())
        finally:
            chooser.destroy()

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
        return state

    def message(self, manager, result):
        if self.view.get_uri() != self.url:
            return
        message = json.loads(result.get_js_value().to_string())
        action = message.get("action")

        if action == "choose":
            if self.job or self.delete_busy or self.rename_busy:
                return
            self.pending = self.choose()
            if self.pending:
                self.notify(
                    "selected",
                    name=self.pending.name,
                    title=self.pending.stem,
                    day=date.today().isoformat(),
                    audio=self.pending.suffix.lower() in AUDIO,
                )
        elif action == "import" and self.pending and not self.job and not self.delete_busy and not self.rename_busy:
            # JavaScript can name a chapter, never a path to open.
            path, self.pending = self.pending, None
            job = ImportJob()
            self.job = job
            self.import_thread = Thread(target=self.import_file, args=(path, message, job))
            self.import_thread.start()
        elif action == "delete_lecture":
            self._handle_delete_lecture(message)
        elif action == "rename_lecture":
            self._handle_rename_lecture(message)
        elif action == "accounts_state":
            self.notify("accounts", self.accounts_payload())
            self.notify(
                "chatgpt_signin_state",
                self._pending_signin_payload(),
                attempt_seq=self._current_signin_seq(),
            )
        elif action == "gemma_status":
            self.notify("gemma_status", self._gemma_status_payload())
        elif action == "configure_gemma":
            self._handle_configure_gemma(
                str(message.get("model_path", "")),
                str(message.get("mmproj_path", "")),
            )
        elif action == "download_gemma":
            self._handle_download_gemma()
        elif action == "cancel_gemma_download":
            self._gemma_download_cancel.set()
            self.notify("gemma_download_progress", {"state": "cancelling", "message": "Stopping download and preserving partial files…"})
        elif action == "discard_gemma_partials":
            self._handle_discard_gemma_partials()
        elif action == "verify_gemma":
            self._handle_verify_gemma(
                target=str(message.get("target", "active")),
                device_mode=str(message.get("device_mode", "auto")),
                expected_model_path=str(message.get("expected_model_path", "")),
                expected_mmproj_path=str(message.get("expected_mmproj_path", "")),
            )
        elif action == "activate_gemma_pair":
            self._handle_activate_gemma_pair(
                target=str(message.get("target", "managed")),
                expected_model_path=str(message.get("expected_model_path", "")),
                expected_mmproj_path=str(message.get("expected_mmproj_path", "")),
            )
        elif action == "preview_notes_consent":
            if self.delete_busy or self.rename_busy:
                self.notify("notes_consent_error", "Wait for the current class change to finish before creating study notes.")
                return
            self._handle_preview_notes_consent(message)
        elif action == "run_study_notes":
            mode = str(message.get("mode", "notes"))
            if self.notes_busy or self.map_busy or self.delete_busy or self.rename_busy or (mode == "notes" and self._gemma_verify_busy):
                self.notify(
                    "notes_error",
                    "Another study notes, mapping, rename, deletion, or offline verification operation is already running.",
                    lecture=message.get("lecture"),
                    request_id=message.get("request_id"),
                )
                return
            self.notes_busy = True
            self._notes_mode = mode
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
        elif action == "connect_local":
            self._submit_account_op(
                self._handle_connect_local, message.get("endpoint", ""), message.get("model", "")
            )
        elif action == "connect_prompt_pack":
            self._submit_account_op(self._handle_connect_prompt_pack)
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
            usage_url = provider_info("chatgpt_plan").get("usage_url", "")
            if usage_url and not webbrowser.open(usage_url):
                self.notify("account_error", f"Could not open browser. Visit {usage_url} to view ChatGPT usage.")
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
            self._start_critical_thread(self._handle_run_map, message)
        elif action == "import_prompt_pack":
            if self.map_busy or self.notes_busy or self.delete_busy or self.rename_busy:
                self.notify(
                    "pack_error",
                    "A mapping, notes, rename or deletion operation is already running.",
                    lecture=message.get("lecture"),
                    request_id=message.get("request_id"),
                )
                return
            self.map_busy = True
            Thread(target=self._handle_import_prompt_pack, args=(message,), daemon=True).start()
        elif action == "copy_pack":
            self._handle_copy_pack(message.get("lecture"), message.get("pack_id", ""))
        elif action == "clear_pack":
            try:
                lid = int(message.get("lecture"))
            except (TypeError, ValueError):
                return
            pack_id = str(message.get("pack_id", ""))
            if not pack_id:
                return
            existing = self.approved_packs.get(lid)
            if existing and existing.get("pack_id") == pack_id:
                self.approved_packs.pop(lid, None)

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
            return "Wait for the class rename to finish before deleting a class."
        if self.job:
            return "Wait for the current import and transcription to finish before deleting a class."
        if self.map_busy:
            return "Wait for mapping or Prompt Pack validation to finish before deleting a class."
        if self.notes_busy:
            return "Wait for study notes generation or cancellation to finish before deleting a class."
        return None

    def _busy_reason_for_rename(self) -> str | None:
        if self.rename_busy:
            return "Another class rename is already in progress."
        if self.delete_busy:
            return "Wait for class deletion to finish before renaming a class."
        if self.job:
            return "Wait for the current import and transcription to finish before renaming a class."
        if self.map_busy:
            return "Wait for mapping or Prompt Pack validation to finish before renaming a class."
        if self.notes_busy:
            return "Wait for study notes generation or cancellation to finish before renaming a class."
        return None

    def _idle_finish_rename(self, event, value=None, **details):
        def _deliver():
            self.rename_busy = False
            if event == "lecture_renamed":
                lid = details.get("lecture")
                if lid is not None:
                    self.approved_packs.pop(lid, None)
            self.notify(event, value, **details)
            return False

        GLib.idle_add(_deliver)

    def _handle_rename_lecture(self, message: dict):
        req_id = message.get("request_id")
        raw_id = message.get("lecture")
        if not isinstance(req_id, str) or not req_id.strip():
            self.notify(
                "rename_error",
                "Invalid rename request.",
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
                "Missing class identity details for rename.",
                lecture=raw_id,
                request_id=req_id,
                status="invalid",
            )
            return
        try:
            trimmed = self.library.validate_title(raw_new_title)
        except ValueError as error:
            self.notify(
                "rename_error",
                str(error),
                lecture=raw_id,
                request_id=req_id,
                status="invalid",
            )
            return
        if trimmed == expected_title:
            self.notify(
                "rename_error",
                "Enter a different class title.",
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
                    "Enter a different class title.",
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
                    "This class changed before it was renamed. Review the updated title and try again.",
                    lecture=raw_id,
                    request_id=req_id,
                    status="stale",
                )

        self._start_critical_thread(_worker)

    def _idle_finish_delete(self, event, value=None, **details):
        def _deliver():
            self.delete_busy = False
            if event == "lecture_deleted":
                lid = details.get("lecture")
                if lid is not None:
                    self.approved_packs.pop(lid, None)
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

    def _idle_finish_import(self, job, event, value):
        def _deliver():
            if job is self.job:
                self.job = None
                self.import_thread = None
            self.notify(event, value)
            return False

        GLib.idle_add(_deliver)

    def _handle_select_account(self, account_id):
        try:
            self.selection_epoch += 1
            if account_id in (None, "", "offline"):
                if account_id == "offline":
                    info = provider_info("offline")
                    self.vault.upsert_account(
                        AccountMeta(
                            id="offline",
                            provider="offline",
                            label=info["name"],
                            status="connected",
                            billing_note=info["billing_note"],
                            usage_note=info["auth_kind"],
                        ),
                        select=True,
                    )
                else:
                    self.vault.select(None)
            else:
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

    def _handle_connect_local(self, endpoint: str, model: str):
        try:
            safe_url = validate_loopback_url(endpoint)
            model_name = model.strip() or "local-model"
            info = provider_info("local_model")
            self.selection_epoch += 1
            self.vault.upsert_account(
                AccountMeta(
                    id="local_model",
                    provider="local_model",
                    label=f"{info['name']} ({model_name})",
                    status="connected",
                    billing_note=info["billing_note"],
                    usage_note=safe_url,
                    endpoint=safe_url,
                    model=model_name,
                ),
                select=True,
            )
            self._idle_notify_accounts()
        except (ValueError, OSError) as error:
            self._idle_notify("account_error", scrub_secrets(str(error)))

    def _handle_connect_prompt_pack(self):
        try:
            info = provider_info("prompt_pack")
            self.selection_epoch += 1
            self.vault.upsert_account(
                AccountMeta(
                    id="prompt_pack",
                    provider="prompt_pack",
                    label=info["name"],
                    status="connected",
                    billing_note=info["billing_note"],
                    usage_note=info["auth_kind"],
                ),
                select=True,
            )
            self._idle_notify_accounts()
        except (ValueError, OSError) as error:
            self._idle_notify("account_error", scrub_secrets(str(error)))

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
                    chosen_model = (
                        current.model
                        if current and current.model in models
                        else models[0]
                    )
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
                            available_models=models,
                            model=chosen_model,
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

    def _gemma_config_path(self) -> Path:
        return self.library.directory / "gemma_config.json"

    def _gemma_candidate_path(self) -> Path:
        return self.library.directory / "gemma_candidate.json"

    def _read_pair_json(self, path: Path) -> dict:
        if not path.is_file() or path.is_symlink():
            return {"model_path": "", "mmproj_path": ""}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {
                    "model_path": str(data.get("model_path", "")).strip(),
                    "mmproj_path": str(data.get("mmproj_path", "")).strip(),
                }
        except (OSError, ValueError):
            pass
        return {"model_path": "", "mmproj_path": ""}

    def _read_gemma_config(self) -> dict:
        return self._read_pair_json(self._gemma_config_path())

    def _read_gemma_candidate(self) -> dict:
        return self._read_pair_json(self._gemma_candidate_path())

    def _gemma_status_payload(self) -> dict:
        cfg = self._read_gemma_config()
        cand = self._read_gemma_candidate()
        status = find_local_gemma_status(
            model_path=cfg["model_path"],
            mmproj_path=cfg["mmproj_path"],
            data_dir=self.library.directory,
        )
        dl = self.gemma_downloader.status(llama_server_bin=status.get("server_binary", ""))
        managed_paths = self.gemma_downloader.managed_paths()
        if dl["installed"] and managed_paths.get("model") and managed_paths.get("mmproj"):
            m_status = find_local_gemma_status(
                model_path=managed_paths["model"],
                mmproj_path=managed_paths["mmproj"],
                llama_server_bin=status.get("server_binary", ""),
                data_dir=self.library.directory,
            )
            dl["verified"] = m_status["verified"]
            dl["verification_state"] = m_status["verification_state"]
            dl["verification_message"] = m_status["verification_message"]
            dl["verification_device"] = m_status["verification_device"]
            dl["model_label"] = m_status["model_label"]
        else:
            dl["verified"] = False
            dl["verification_state"] = "untested"
            dl["verification_message"] = ""
            dl["verification_device"] = "auto"
            dl["model_label"] = ""

        manual_cand = None
        if cand["model_path"] or cand["mmproj_path"]:
            mc_status = find_local_gemma_status(
                model_path=cand["model_path"],
                mmproj_path=cand["mmproj_path"],
                llama_server_bin=status.get("server_binary", ""),
                data_dir=self.library.directory,
            )
            manual_cand = {
                "model_path": cand["model_path"],
                "mmproj_path": cand["mmproj_path"],
                "files_present": mc_status["files_present"],
                "missing": mc_status["missing"],
                "verified": mc_status["verified"],
                "verification_state": mc_status["verification_state"],
                "verification_message": mc_status["verification_message"],
                "verification_device": mc_status["verification_device"],
                "model_label": mc_status["model_label"],
            }

        active_source = ""
        if cfg["model_path"] and cfg["model_path"] == managed_paths.get("model") and cfg["mmproj_path"] == managed_paths.get("mmproj"):
            active_source = "managed"
        elif cfg["model_path"]:
            active_source = "manual"
        status["configured_model_path"] = cfg["model_path"]
        status["configured_mmproj_path"] = cfg["mmproj_path"]
        status["active_source"] = active_source
        status["checking"] = self._gemma_verify_busy
        status["checking_target"] = getattr(self, "_gemma_verify_target", "")
        status["manual_candidate"] = manual_cand
        status["download"] = dl
        return status

    def _save_gemma_config_and_select(
        self,
        mp: str,
        mm: str,
        *,
        start_epoch: int,
    ) -> tuple[dict, bool]:
        if _is_managed_pair_path(self.library.directory, mp, mm):
            ok_int, reason = self.gemma_downloader.verify_installed_integrity(cancel_event=self._gemma_verify_cancel)
            if not ok_int:
                msg = reason or "Managed Gemma 4 E4B files failed integrity check."
                self.gemma_downloader.record_integrity_failure(msg)
                raise AudioNotesError(msg)
        status = find_local_gemma_status(
            model_path=mp,
            mmproj_path=mm,
            data_dir=self.library.directory,
        )
        if not status["ready"]:
            raise AudioNotesError(
                status["verification_message"]
                or "Run Test offline and pass before activating this pair."
            )
        cfg_path = self._gemma_config_path()
        new_cfg = json.dumps({"model_path": mp, "mmproj_path": mm}, indent=2)
        from .vault import _atomic_write_private

        def _commit() -> bool:
            if self.selection_epoch != start_epoch:
                return False
            prev_bytes = cfg_path.read_bytes() if cfg_path.is_file() else None
            _atomic_write_private(cfg_path, new_cfg)
            try:
                info = provider_info("local_gemma")
                label = pair_model_label(mp, mm)
                self.selection_epoch += 1
                self.vault.upsert_account(
                    AccountMeta(
                        id="local_gemma",
                        provider="local_gemma",
                        label=label,
                        status="connected",
                        billing_note=info["billing_note"],
                        usage_note=f"{status['total_bytes'] / (1024 ** 2):.0f} MiB local · verified offline",
                        model=label,
                    ),
                    select=True,
                )
                return True
            except Exception:
                if prev_bytes is None:
                    cfg_path.unlink(missing_ok=True)
                else:
                    _atomic_write_private(cfg_path, prev_bytes.decode("utf-8"))
                raise

        activated = self._account_executor.submit(_commit).result()
        if activated:
            self._idle_notify_accounts()
        return self._gemma_status_payload(), activated

    def _handle_configure_gemma(self, model_path: str, mmproj_path: str):
        try:
            mp = model_path.strip()
            mm = mmproj_path.strip()
            if not mp or not mm:
                raise AudioNotesError("Enter both the Gemma 4 E4B GGUF path and matching mmproj path.")
            is_managed = _is_managed_pair_path(self.library.directory, mp, mm)
            for label, raw in (("Model", mp), ("Audio projector", mm)):
                p = Path(raw)
                if is_managed and p.is_symlink():
                    raise AudioNotesError(f"Refusing symlinked reserved managed {label.lower()} path.")
                # Follow explicit user symlinks (e.g. local Hub snapshot caches) to a regular file.
                if not p.resolve().is_file():
                    raise AudioNotesError(f"{label} path does not resolve to a readable regular file.")
            from .vault import _atomic_write_private

            _atomic_write_private(
                self._gemma_candidate_path(),
                json.dumps({"model_path": mp, "mmproj_path": mm}, indent=2),
            )
            status = self._gemma_status_payload()
            self.notify("gemma_status", status)
            mc = status.get("manual_candidate") or {}
            if mc.get("verified"):
                self.notify("account_notice", "Manual pair staged and verified. Choose Use this pair to activate it.")
            else:
                self.notify("account_notice", "Manual paths staged. Run Test offline, then choose Use this pair to activate.")
        except (ValueError, OSError, AudioNotesError) as error:
            self.notify("account_error", scrub_secrets(str(error)))

    def _handle_download_gemma(self):
        if self._gemma_download_busy:
            self.notify("account_error", "A Gemma 4 E4B download is already in progress.")
            return
        self._gemma_download_busy = True
        self._gemma_download_cancel = Event()

        def _worker():
            try:
                def _on_progress(prog: dict):
                    self._idle_notify("gemma_download_progress", prog)

                self.gemma_downloader.download(
                    cancel_event=self._gemma_download_cancel,
                    progress_callback=_on_progress,
                )
                status = self._gemma_status_payload()
                self._idle_notify("gemma_status", status)
                if status["download"]["state"] == "downloaded":
                    self._idle_notify(
                        "account_notice",
                        "Gemma 4 E4B files downloaded and verified. Run Test offline, then choose Use this pair.",
                    )
                elif status["download"]["state"] == "paused":
                    self._idle_notify(
                        "account_notice",
                        "Download paused. Partial files are saved for resume.",
                    )
            except (GemmaDownloadError, ValueError, OSError) as error:
                self._idle_notify("account_error", scrub_download_error(error))
                self._idle_notify("gemma_status", self._gemma_status_payload())
            finally:
                self._gemma_download_busy = False

        self._start_critical_thread(_worker)

    def _handle_discard_gemma_partials(self):
        try:
            self.gemma_downloader.discard_partials()
            self.notify("gemma_status", self._gemma_status_payload())
            self.notify("account_notice", "Discarded partial download files.")
        except (GemmaDownloadError, OSError) as error:
            self.notify("account_error", scrub_download_error(error))

    def _handle_verify_gemma(
        self,
        *,
        target: str = "active",
        device_mode: str = "auto",
        expected_model_path: str = "",
        expected_mmproj_path: str = "",
    ):
        if self._gemma_verify_busy or (self.notes_busy and self._notes_mode == "notes"):
            self.notify("account_error", "Another joint study notes or offline verification operation is already running.")
            return
        if target == "managed":
            paths = self.gemma_downloader.managed_paths()
            mp = paths.get("model", "")
            mm = paths.get("mmproj", "")
        elif target == "manual":
            cand = self._read_gemma_candidate()
            mp = cand["model_path"]
            mm = cand["mmproj_path"]
            if (expected_model_path and expected_model_path.strip() != mp) or (
                expected_mmproj_path and expected_mmproj_path.strip() != mm
            ):
                self.notify("account_error", "Staged manual paths changed in another window. Review and test again.")
                self.notify("gemma_status", self._gemma_status_payload())
                return
        else:
            cfg = self._read_gemma_config()
            mp = cfg["model_path"]
            mm = cfg["mmproj_path"]
        self._gemma_verify_busy = True
        self._gemma_verify_target = target
        self._gemma_verify_cancel = Event()
        self.notify("gemma_status", self._gemma_status_payload())

        def _worker():
            try:
                record = verify_local_gemma_readiness(
                    data_dir=self.library.directory,
                    model_path=mp,
                    mmproj_path=mm,
                    device_mode="cpu" if device_mode == "cpu" else "auto",
                    cancel_event=self._gemma_verify_cancel,
                )
                self._idle_notify("account_notice", record["message"])
            except (AudioNotesError, ValueError, OSError) as error:
                self._idle_notify("account_error", scrub_secrets(str(error)))
            finally:
                self._gemma_verify_busy = False
                self._gemma_verify_target = ""
                self._idle_notify("gemma_status", self._gemma_status_payload())

        self._start_critical_thread(_worker)

    def _handle_activate_gemma_pair(
        self,
        *,
        target: str = "managed",
        expected_model_path: str = "",
        expected_mmproj_path: str = "",
    ):
        if self._gemma_verify_busy or (self.notes_busy and self._notes_mode == "notes"):
            self.notify("account_error", "Wait for the running verification or study notes pass to finish first.")
            return
        start_epoch = self.selection_epoch
        if target == "manual":
            cand = self._read_gemma_candidate()
            if (expected_model_path and expected_model_path.strip() != cand["model_path"]) or (
                expected_mmproj_path and expected_mmproj_path.strip() != cand["mmproj_path"]
            ):
                self.notify("account_error", "Staged manual paths changed in another window. Review and activate again.")
                self.notify("gemma_status", self._gemma_status_payload())
                return
        self._gemma_verify_busy = True
        self._gemma_verify_target = target
        self._gemma_verify_cancel = Event()
        self.notify("gemma_status", self._gemma_status_payload())

        def _worker():
            try:
                if target == "managed":
                    paths = self.gemma_downloader.managed_paths()
                    mp, mm = paths.get("model", ""), paths.get("mmproj", "")
                    if not mp or not mm:
                        raise AudioNotesError("Download and verify the managed Gemma 4 E4B pair first.")
                    status, activated = self._save_gemma_config_and_select(
                        mp, mm, start_epoch=start_epoch
                    )
                elif target == "manual":
                    cand = self._read_gemma_candidate()
                    mp, mm = cand["model_path"], cand["mmproj_path"]
                    if (expected_model_path and expected_model_path.strip() != mp) or (
                        expected_mmproj_path and expected_mmproj_path.strip() != mm
                    ):
                        raise AudioNotesError("Staged manual paths changed while checking. Review and activate again.")
                    status, activated = self._save_gemma_config_and_select(mp, mm, start_epoch=start_epoch)
                else:
                    cfg = self._read_gemma_config()
                    mp, mm = cfg["model_path"], cfg["mmproj_path"]
                    status, activated = self._save_gemma_config_and_select(mp, mm, start_epoch=start_epoch)
                if activated:
                    self._idle_notify("account_notice", f"Activated {status['model_label']}.")
                else:
                    self._idle_notify("account_notice", "Account selection changed during activation; kept your newer selection.")
            except (ValueError, OSError, AudioNotesError, GemmaDownloadError) as error:
                self._idle_notify("account_error", scrub_secrets(str(error)))
            finally:
                self._gemma_verify_busy = False
                self._gemma_verify_target = ""
                self._idle_notify("gemma_status", self._gemma_status_payload())

        self._start_critical_thread(_worker)

    def _handle_preview_notes_consent(self, message: dict):
        try:
            lecture_id = int(message["lecture"])
            mode = str(message.get("mode", "notes"))
            preview = prepare_notes_consent_preview(
                self.library,
                lecture_id,
                message.get("options"),
                mode=mode,
                account_id=str(message.get("account_id", "")),
                provider=str(message.get("provider", "")),
                endpoint=str(message.get("endpoint", "")),
                model=str(message.get("model", "")),
                manual_exclusions=message.get("manual_exclusions"),
                include_reconstruction=bool(message.get("include_reconstruction", False)),
                compute_hashes=True,
            )
            payload = preview.to_dict()
            payload["request_id"] = message.get("request_id")
            payload["gemma_status"] = self._gemma_status_payload()
            self.notify("notes_consent_preview", payload)
        except (AudioNotesError, ValueError, TypeError, sqlite3.Error, OSError) as error:
            self.notify("notes_consent_error", scrub_secrets(str(error)))

    def _handle_run_study_notes(self, message: dict):
        lecture_id = None
        req_id = message.get("request_id")
        try:
            lecture_id = int(message["lecture"])
            mode = str(message.get("mode", "notes"))
            cfg = self._read_gemma_config()

            def on_progress(done, total, clip):
                self._idle_notify(
                    "notes_progress",
                    {
                        "status": "running",
                        "done": done,
                        "total": total,
                        "clip_id": clip.get("clip_id", ""),
                        "message": f"Analyzing clip {min(done + 1, total)} of {total} ({clip.get('clip_id', '')})…",
                    },
                    lecture=lecture_id,
                    request_id=req_id,
                )

            saved = run_study_notes(
                self.library,
                self.vault,
                lecture_id,
                mode=mode,
                account_id=message.get("account_id"),
                redaction_options=message.get("options"),
                manual_exclusions=message.get("manual_exclusions"),
                approved_sha256=str(message.get("approved_sha256", "")),
                expected_provider=str(message.get("expected_provider", "")),
                expected_endpoint=str(message.get("expected_endpoint", "")),
                expected_model=str(message.get("expected_model", "")),
                voice_permission_confirmed=bool(message.get("voice_permission_confirmed", False)),
                sharing_confirmed=bool(message.get("sharing_confirmed", False)),
                include_reconstruction=bool(message.get("include_reconstruction", False)),
                gemma_model_path=cfg["model_path"],
                gemma_mmproj_path=cfg["mmproj_path"],
                cancel_event=self._notes_cancel,
                progress_callback=on_progress,
            )
            concept_map = self.library.concept_map(lecture_id)
            self._idle_notify(
                "notes_saved",
                {"notes": saved, "concept_map": concept_map},
                lecture=lecture_id,
                request_id=req_id,
            )
        except (AudioNotesError, ProviderError, ValueError, TypeError, sqlite3.Error, OSError, RecursionError) as error:
            self._idle_notify(
                "notes_error",
                scrub_secrets(str(error)),
                lecture=lecture_id,
                request_id=req_id,
            )
        finally:
            self.notes_busy = False
            self._notes_mode = ""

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
            )
            if isinstance(result, dict) and result.get("kind") == "prompt_pack":
                pack = dict(result["pack"])
                pack["pack_id"] = secrets.token_hex(8)
                self.approved_packs[lecture_id] = pack
                self._idle_notify(
                    "prompt_pack_ready",
                    pack,
                    lecture=lecture_id,
                    request_id=req_id,
                )
            else:
                self._idle_notify(
                    "mapped",
                    result,
                    lecture=lecture_id,
                    request_id=req_id,
                )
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

    def _handle_copy_pack(self, lecture_id, pack_id: str):
        if self.delete_busy or self.rename_busy:
            self.notify("pack_error", "Wait for the current class change to finish before copying.")
            return
        try:
            lid = int(lecture_id)
        except (TypeError, ValueError):
            self.notify("pack_error", "Open an approved Prompt Pack for this lecture before copying.")
            return
        if not pack_id:
            self.notify("pack_error", "No approved Prompt Pack exists for this lecture. Review and approve first.", lecture=lid)
            return
        pack = self.approved_packs.get(lid)
        if not pack or not pack.get("prompt_text") or pack.get("pack_id") != pack_id:
            self.notify("pack_error", "No approved Prompt Pack exists for this lecture. Review and approve first.", lecture=lid, pack_id=pack_id)
            return
        clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
        clipboard.set_text(str(pack["prompt_text"]), -1)
        clipboard.store()
        self.notify("copied", lecture=lid, pack_id=pack["pack_id"])

    def _handle_import_prompt_pack(self, message: dict):
        lecture_id = None
        req_id = message.get("request_id")
        pack_id = str(message.get("pack_id", ""))
        try:
            lecture_id = int(message["lecture"])
            server_sha = ""
            pack = None
            if pack_id:
                candidate = self.approved_packs.get(lecture_id)
                if not candidate or candidate.get("pack_id") != pack_id:
                    raise ValueError("This Prompt Pack is no longer active for this lecture.")
                pack = candidate
                server_sha = str(candidate["consent_sha256"])
            result = import_prompt_pack(
                self.library,
                lecture_id,
                str(message.get("raw_json", "")),
                server_consent_sha256=server_sha,
            )
            if pack:
                self.approved_packs.pop(lecture_id, None)
            self._idle_notify("mapped", result, lecture=lecture_id, request_id=req_id, source="pack_import")
        except (ProviderError, ValueError, TypeError, sqlite3.Error, OSError, RecursionError) as error:
            self._idle_notify(
                "pack_error",
                scrub_secrets(str(error)),
                lecture=lecture_id,
                request_id=req_id,
                pack_id=pack_id,
            )
        finally:
            self.map_busy = False

    def import_file(self, path, message, job):
        try:
            lecture = self.library.import_file(
                path,
                message["course"],
                message["title"],
                message["day"],
                FasterWhisper(job.run),
                run=job.run,
            )
        except ValueError as error:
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
        owner = getattr(self, "_clipboard_owner", None)
        if owner is not None:
            owner.destroy()
        if self.job:
            self.job.cancel()
        notes_cancel = getattr(self, "_notes_cancel", None)
        if notes_cancel is not None:
            notes_cancel.set()
        dl_cancel = getattr(self, "_gemma_download_cancel", None)
        if dl_cancel is not None:
            dl_cancel.set()
        verify_cancel = getattr(self, "_gemma_verify_cancel", None)
        if verify_cancel is not None:
            verify_cancel.set()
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
    library = Library(Path(GLib.get_user_data_dir()) / "lecture-atlas")
    with serve(library) as url:
        Desktop(library, url)
        Gtk.main()


if __name__ == "__main__":
    main()
