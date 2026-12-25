"""Edit class: changing a lecture's course after import, from the dialog down to the saved library.

Intent (the person's words): "let's group each courses right. So if I add a course name or if it's the same course name,
it should be under one group, so it's more easier to navigate through the lectures." Their approved plan adds: Edit
class saves title and course together, the lecture moves to that course's heading, its notes, map, checklist, recording
and playback position stay, the change survives a restart, and blank or unchanged input is refused.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from threading import Event
from unittest import mock

import lecture_atlas.__main__ as app
import lecture_atlas.server as srv
from lecture_atlas import asr
from lecture_atlas.library import Library


def desktop_for(library, events):
    """The app's own message handler, without a window."""
    desktop = app.Desktop.__new__(app.Desktop)
    desktop.__dict__.update(library=library, job=None, map_busy=False, notes_busy=False, delete_busy=False,
                            rename_busy=False, _notes_cancel=Event(), _start_critical_thread=lambda work: work())
    desktop.notify = lambda event, value=None, **details: events.append({"event": event, "value": value, **details})
    return desktop


def import_txt(library, folder, course, title, day):
    path = folder / f"{title}.txt"
    path.write_text(f"{title} is the topic today.")
    return library.import_file(path, course, title, day, asr.FasterWhisper())


def seed_study_work(library, lecture):
    library.save_study_notes(
        lecture, mode="notes_offline", provider="offline", model="deterministic-rules", consent_sha256="abc123",
        document={"label": "Test notes", "sections": [{"id": "s1", "title": "Canals", "items": []}],
                  "learning_checklist": [{"id": "c1", "text": "Review canal tolls"}]},
        coverage={},
        map_data={"nodes": [{"title": "Tolls", "kind": "concept", "summary": "Canal tolls", "spans": [], "verified": True}],
                  "verified_count": 1, "flagged_count": 0},
    )
    library.set_checklist_tick(lecture, "c1", True)


def study_work(library, lecture):
    return (library.passages(lecture), library.audio(lecture), library.study_notes(lecture), library.concept_map(lecture))


class SavingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.library = Library(self.root / "data")
        self.lecture = import_txt(self.library, self.root, "HSIT 310", "Canal tolls", "2026-10-06")

    def row(self, library=None):
        row = (library or self.library).get_lecture(self.lecture)
        return row["course"], row["title"]

    def test_course_and_title_change_together_and_survive_a_restart_with_the_study_work(self):
        seed_study_work(self.library, self.lecture)
        before = study_work(self.library, self.lecture)

        result = self.library.rename_lecture(self.lecture, "Canal tolls and freight", new_course="  HIST 310 ")

        self.assertEqual((result["status"], result["course"]), ("renamed", "HIST 310"))
        reopened = Library(self.root / "data")
        self.assertEqual(self.row(reopened), ("HIST 310", "Canal tolls and freight"))
        self.assertEqual(study_work(reopened, self.lecture), before)
        # The name is still suggested by Import once no lecture carries it.
        reopened.delete_lecture(self.lecture)
        self.assertIn("HIST 310", reopened.known_courses())

    def test_a_failure_while_saving_keeps_both_the_old_course_and_the_old_title(self):
        with self.library.connect() as db:
            db.execute("CREATE TRIGGER fail_course BEFORE INSERT ON known_courses BEGIN "
                       "SELECT RAISE(ABORT, 'simulated failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.library.rename_lecture(self.lecture, "New title", new_course="HIST 310")
        self.assertEqual(self.row(), ("HSIT 310", "Canal tolls"))

    def test_course_names_follow_import_up_to_80_characters(self):
        self.assertEqual(self.library.rename_lecture(self.lecture, "Canal tolls", new_course="h" * 80)["status"], "renamed")
        for bad in ("h" * 81, "📚" * 41, "   ", "HIST\n310"):
            with self.subTest(course=bad), self.assertRaises(ValueError):
                self.library.rename_lecture(self.lecture, "Canal tolls", new_course=bad)
        self.assertEqual(self.row(), ("h" * 80, "Canal tolls"))

    def test_the_app_refuses_blank_unchanged_stale_missing_and_busy_edits(self):
        events: list = []
        desktop = desktop_for(self.library, events)
        message = {"lecture": self.lecture, "course": "HSIT 310", "title": "Canal tolls", "day": "2026-10-06",
                   "sample": False, "new_title": "Canal tolls", "new_course": "HIST 310", "request_id": "edit-1"}

        def refusal(**changes):
            events.clear()
            with mock.patch.object(app.GLib, "idle_add", lambda deliver: deliver()):
                desktop._handle_rename_lecture({**message, **changes})
            self.assertEqual([e["event"] for e in events], ["rename_error"])
            self.assertEqual(self.row(), ("HSIT 310", "Canal tolls"))
            return events[0]["status"]

        self.assertEqual(refusal(new_course="  "), "invalid")
        self.assertEqual(refusal(new_course=None), "invalid")
        self.assertEqual(refusal(new_course=" HSIT 310 "), "unchanged")
        desktop.notes_busy = True
        self.assertEqual(refusal(), "busy")
        desktop.notes_busy = False
        self.assertEqual(refusal(course="MATH 301"), "stale")
        self.assertEqual(refusal(lecture=self.lecture + 100), "not_found")


# Stands in for the desktop window: it posts what the page sends and hands back the app's reply.
READER = """
window.webkit = {messageHandlers: {library: {postMessage: async raw => {
  for (const reply of await (await fetch('__bridge', {method: 'POST', body: raw})).json()) window.receive(reply);
}}}};
;(async () => {
  const wait = async check => {
    for (let i = 0; i < 200; i++) { if (check()) return; await new Promise(r => setTimeout(r, 25)); }
    throw new Error('timed out waiting for ' + check);
  };
  const tick = () => new Promise(r => setTimeout(r, 50));
  const panel = () => [...document.querySelectorAll('#chapters details')].map(g => ({
    name: g.querySelector('.course-name').textContent,
    open: g.open,
    titles: [...g.querySelectorAll('.chapter-title')].map(e => e.textContent),
  }));
  const form = () => ({title: $('#rename-title-input').value, course: $('#rename-course-input').value});
  const save = async (course) => {
    $('#rename-course-input').value = course;
    $('#confirm-rename').click();
    await tick();
    return {open: $('#rename-dialog').open, feedback: $('#rename-feedback').textContent};
  };
  const seen = {};
  try {
    await wait(() => chapter && !$('#search').disabled);
    await openChapter(chapters.find(c => c.course === 'HIST 204').id);
    await wait(() => audio.readyState > 0);
    audio.currentTime = 3;
    await wait(() => !audio.seeking);
    const pencil = `sidebar-rename-${chapter.id}`;

    document.getElementById(pencil).click();
    seen.dialog = {
      form: form(),
      suggested: [...$('#rename-course-input').list.options].map(o => o.value),
      limit: $('#rename-course-input').maxLength,
    };
    seen.blank = await save('   ');
    seen.unchanged = await save('HIST 204');
    await save('ECON 110');
    await wait(() => !$('#rename-dialog').open);
    await tick();
    seen.moved = {
      panel: panel(),
      kicker: $('#kicker').textContent,
      position: audio.currentTime,
      focusReturned: document.activeElement.id === pencil,
      suggested: [...$('#known').options].map(o => o.value),
    };
    $('#delete-class').click();
    seen.deleteTarget = $('#delete-dialog-target').textContent;
    $('#cancel-delete').click();

    $('#rename-class').click();
    await save('Art History 7');
    await wait(() => !$('#rename-dialog').open);
    await tick();
    seen.newCourse = panel();
  } catch (error) {
    seen.failed = String(error && error.stack || error);
  }
  await fetch('__seen', {method: 'POST', body: JSON.stringify(seen)});
})();
"""


@unittest.skipUnless(shutil.which("chromium"), "needs a Chromium browser")
class EditClassPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        library = Library(root / "lib")
        import_txt(library, root, "ECON 110", "Supply and demand", "2026-10-21")
        web = root / "web"
        shutil.copytree(srv.WEB, web)
        (web / "app.js").write_text((web / "app.js").read_text() + READER)
        seen: dict = {}
        finished = threading.Event()
        events: list = []
        desktop = desktop_for(library, events)

        class Page(srv.Handler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                events.clear()
                if self.path.endswith("__seen"):
                    seen.update(body)
                    finished.set()
                elif body["action"] == "rename_lecture":
                    desktop._handle_rename_lecture(body)
                self.reply("application/json", json.dumps(events).encode())

        with mock.patch.object(app.GLib, "idle_add", lambda deliver: deliver()), mock.patch.object(srv, "WEB", web), \
                mock.patch.object(srv, "Handler", Page), srv.serve(library) as url:
            log = root / "browser.log"
            with log.open("wb") as errors:
                browser = subprocess.Popen(
                    ["chromium", "--headless=new", "--disable-gpu", "--no-sandbox", "--password-store=basic",
                     f"--user-data-dir={root / 'profile'}", url],
                    stdout=subprocess.DEVNULL, stderr=errors,
                )
            try:
                if not finished.wait(60):
                    raise AssertionError(f"the page never reported; stderr: {log.read_text(errors='replace')[-1500:]}")
            finally:
                browser.kill()
                browser.wait()
        if "failed" in seen:
            raise AssertionError(seen["failed"])
        cls.seen = seen

    def test_the_dialog_offers_the_title_and_course_with_imports_suggestions_and_limit(self):
        dialog = self.seen["dialog"]
        self.assertEqual(dialog["form"]["course"], "HIST 204")
        self.assertEqual(sorted(dialog["suggested"]), ["ECON 110", "HIST 204", "MATH 301"])
        self.assertEqual(dialog["limit"], 80)

    def test_blank_or_unchanged_input_stays_in_the_dialog_with_a_reason(self):
        self.assertEqual(self.seen["blank"], {"open": True, "feedback": "Enter a course name."})
        self.assertEqual(self.seen["unchanged"], {"open": True, "feedback": "Change the title or course before saving."})

    def test_saving_moves_the_lecture_under_its_open_course_and_updates_the_reader(self):
        moved = self.seen["moved"]
        panel = {g["name"]: g for g in moved["panel"]}
        self.assertNotIn("HIST 204", panel)
        self.assertTrue(panel["ECON 110"]["open"])
        self.assertEqual(len(panel["ECON 110"]["titles"]), 2)
        self.assertTrue(moved["kicker"].startswith("ECON 110 · "), moved["kicker"])
        self.assertTrue(self.seen["deleteTarget"].startswith("ECON 110 · "), self.seen["deleteTarget"])
        self.assertTrue(moved["focusReturned"])

    def test_the_recording_keeps_its_place(self):
        self.assertAlmostEqual(self.seen["moved"]["position"], 3, places=1)

    def test_a_new_course_name_adds_an_open_heading_and_a_suggestion(self):
        self.assertEqual(self.seen["newCourse"][0]["name"], "Art History 7")
        self.assertTrue(self.seen["newCourse"][0]["open"])


if __name__ == "__main__":
    unittest.main()
