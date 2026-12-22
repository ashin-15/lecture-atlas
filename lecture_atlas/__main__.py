import json
import sqlite3
import subprocess
import wave
from datetime import date
from pathlib import Path
from threading import Lock, Thread

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import GLib, Gtk, WebKit2

from .asr import FasterWhisper
from .intake import AUDIO, TRANSCRIPTS
from .library import Library
from .server import serve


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
    def __init__(self, library, url):
        self.library = library
        self.url = url
        self.pending = self.job = None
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

    def message(self, manager, result):
        if self.view.get_uri() != self.url or self.job:
            return
        message = json.loads(result.get_js_value().to_string())
        if message["action"] == "choose":
            self.pending = self.choose()
            if self.pending:
                self.notify(
                    "selected",
                    name=self.pending.name,
                    title=self.pending.stem,
                    day=date.today().isoformat(),
                    audio=self.pending.suffix.lower() in AUDIO,
                )
        elif message["action"] == "import" and self.pending:
            # JavaScript can name a chapter, never a path to open.
            path, self.pending = self.pending, None
            self.job = ImportJob()
            Thread(target=self.import_file, args=(path, message, self.job)).start()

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
