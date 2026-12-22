import json
import secrets
import sqlite3
import subprocess
import wave
import webbrowser
from datetime import date
from pathlib import Path
from threading import Lock, Thread

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import Gdk, GLib, Gtk, WebKit2

from .asr import FasterWhisper
from .intake import AUDIO, TRANSCRIPTS
from .library import Library
from .mapper import import_prompt_pack, prepare_consent_preview, run_mapping
from .providers import (
    PROVIDER_CATALOG,
    ChatGPTPlanClient,
    ProviderError,
    _CallbackResult,
    _start_loopback_callback,
    make_pkce_pair,
    validate_loopback_url,
)
from .server import serve
from .vault import AccountMeta, AccountVault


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


class Desktop:
    def __init__(self, library, url, vault=None):
        self.library = library
        self.url = url
        self.vault = vault if vault is not None else AccountVault(library.directory)
        self.pending = self.job = None
        self.map_busy = False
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
        state = self.vault.public_state()
        state["catalog"] = list(PROVIDER_CATALOG)
        return state

    def message(self, manager, result):
        if self.view.get_uri() != self.url:
            return
        message = json.loads(result.get_js_value().to_string())
        action = message.get("action")

        if action == "choose":
            if self.job:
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
        elif action == "import" and self.pending and not self.job:
            path, self.pending = self.pending, None
            self.job = ImportJob()
            Thread(target=self.import_file, args=(path, message, self.job), daemon=True).start()
        elif action == "accounts_state":
            self.notify("accounts", self.accounts_payload())
        elif action == "select_account":
            self._handle_select_account(message.get("id"))
        elif action == "connect_local":
            self._handle_connect_local(message.get("endpoint", ""), message.get("model", ""))
        elif action == "connect_prompt_pack":
            self._handle_connect_prompt_pack()
        elif action == "connect_chatgpt":
            Thread(target=self._handle_connect_chatgpt, daemon=True).start()
        elif action == "disconnect_account":
            self._handle_disconnect_account(message.get("id", ""))
        elif action == "preview_consent":
            self._handle_preview_consent(message.get("lecture"), message.get("options"))
        elif action == "run_map":
            if self.map_busy:
                return
            self.map_busy = True
            Thread(target=self._handle_run_map, args=(message,), daemon=True).start()
        elif action == "import_prompt_pack":
            self._handle_import_prompt_pack(
                message.get("lecture"),
                message.get("raw_json", ""),
                message.get("consent_sha256", ""),
            )
        elif action == "copy_text":
            clipboard = Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD)
            clipboard.set_text(str(message.get("text", "")), -1)
            clipboard.store()
            self.notify("copied")

    def _handle_select_account(self, account_id):
        try:
            if account_id in (None, "", "offline"):
                if account_id == "offline":
                    self.vault.upsert_account(
                        AccountMeta(
                            id="offline",
                            provider="offline",
                            label="Offline deterministic grouping",
                            status="connected",
                            billing_note="$0 · 100% offline · zero network calls",
                            usage_note="Rule-based grouping only",
                        ),
                        select=True,
                    )
                else:
                    self.vault.select(None)
            else:
                self.vault.select(str(account_id))
            self.notify("accounts", self.accounts_payload())
        except ValueError as error:
            self.notify("error", str(error))

    def _handle_connect_local(self, endpoint: str, model: str):
        try:
            safe_url = validate_loopback_url(endpoint)
            model_name = model.strip() or "local-model"
            account_id = "local_model"
            self.vault.upsert_account(
                AccountMeta(
                    id=account_id,
                    provider="local_model",
                    label=f"Local model ({model_name})",
                    status="connected",
                    billing_note="$0 · stays on device",
                    usage_note=safe_url,
                    endpoint=safe_url,
                    model=model_name,
                ),
                select=True,
            )
            self.notify("accounts", self.accounts_payload())
        except ValueError as error:
            self.notify("error", str(error))

    def _handle_connect_prompt_pack(self):
        self.vault.upsert_account(
            AccountMeta(
                id="prompt_pack",
                provider="prompt_pack",
                label="Claude Prompt Pack (manual)",
                status="connected",
                billing_note="$0 extra · zero stored tokens",
                usage_note="Copy redacted prompt and import JSON reply",
            ),
            select=True,
        )
        self.notify("accounts", self.accounts_payload())

    def _handle_connect_chatgpt(self):
        callback_result = _CallbackResult()
        server = None
        try:
            client = ChatGPTPlanClient()
            server, redirect_uri = _start_loopback_callback(callback_result)
            client_id = client.register_client(redirect_uri)
            verifier, challenge = make_pkce_pair()
            state = secrets.token_urlsafe(24)
            auth_url = client.build_authorize_url(
                client_id=client_id,
                redirect_uri=redirect_uri,
                state=state,
                code_challenge=challenge,
            )
            webbrowser.open(auth_url)
            code = client.wait_for_callback(state, callback_result, timeout=180.0)
            secret_record, identity = client.exchange_code(
                client_id=client_id,
                code=code,
                redirect_uri=redirect_uri,
                code_verifier=verifier,
            )
            account_id = f"chatgpt:{identity['sub']}"
            label = identity["email"] or identity["name"] or "ChatGPT plan"
            self.vault.upsert_account(
                AccountMeta(
                    id=account_id,
                    provider="chatgpt_plan",
                    label=f"ChatGPT plan ({label})",
                    status="connected",
                    billing_note="Shares ChatGPT plan allowance; may draw enabled credits. Text only (store=false).",
                    usage_note=identity["plan"],
                    identity=label,
                    scopes=identity["scopes"],
                    model=client.config.model,
                ),
                secret_payload=secret_record,
                select=True,
            )
            GLib.idle_add(self.notify, "accounts", self.accounts_payload())
        except (ProviderError, ValueError, OSError) as error:
            GLib.idle_add(self.notify, "error", str(error))
        finally:
            if server is not None:
                server.shutdown()
                server.server_close()

    def _handle_disconnect_account(self, account_id: str):
        try:
            self.vault.disconnect(account_id)
            self.notify("accounts", self.accounts_payload())
        except (ValueError, OSError) as error:
            self.notify("error", str(error))

    def _handle_preview_consent(self, lecture_id, options):
        try:
            preview = prepare_consent_preview(self.library, int(lecture_id), options)
            self.notify("consent_preview", preview.to_dict())
        except (ValueError, TypeError, sqlite3.Error) as error:
            self.notify("error", str(error))

    def _handle_run_map(self, message: dict):
        try:
            result = run_mapping(
                self.library,
                self.vault,
                int(message["lecture"]),
                account_id=message.get("account_id"),
                redaction_options=message.get("options"),
                approved_sha256=str(message.get("approved_sha256", "")),
            )
            if isinstance(result, dict) and result.get("kind") == "prompt_pack":
                GLib.idle_add(self.notify, "prompt_pack_ready", result["pack"])
            else:
                GLib.idle_add(self.notify, "mapped", result)
        except (ProviderError, ValueError, TypeError, sqlite3.Error) as error:
            GLib.idle_add(self.notify, "map_error", str(error))
            GLib.idle_add(self.notify, "accounts", self.accounts_payload())
        finally:
            self.map_busy = False

    def _handle_import_prompt_pack(self, lecture_id, raw_json: str, consent_sha256: str):
        try:
            result = import_prompt_pack(self.library, int(lecture_id), raw_json, consent_sha256)
            self.notify("mapped", result)
        except (ProviderError, ValueError, TypeError, sqlite3.Error) as error:
            self.notify("error", str(error))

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
            GLib.idle_add(self.notify, "error", str(error))
        except (OSError, sqlite3.Error, wave.Error, EOFError):
            GLib.idle_add(
                self.notify,
                "error",
                "Cannot import this file. Check its format, FFmpeg and available disk space.",
            )
        else:
            GLib.idle_add(self.notify, "imported", lecture)

    def notify(self, event, value=None, **details):
        if event in ("imported", "error"):
            self.job = None
        payload = json.dumps(dict(event=event, value=value, **details))
        self.view.evaluate_javascript(f"window.receive({payload})", -1)

    def close(self, *_):
        if self.job:
            self.job.cancel()
        Gtk.main_quit()


def main():
    library = Library(Path(GLib.get_user_data_dir()) / "lecture-atlas")
    with serve(library) as url:
        Desktop(library, url)
        Gtk.main()


if __name__ == "__main__":
    main()
