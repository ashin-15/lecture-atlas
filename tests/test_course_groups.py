"""The Courses panel as a browser draws it, with one heading per course.

Intent (the person's words): "let's group each courses right. So if I add a course name or if it's the same course name,
it should be under one group, so it's more easier to navigate through the lectures." Their approved plan adds: names
match ignoring capitals and extra spaces, courses are alphabetical, lectures stay oldest first, and only the course
being read starts open. Rename, Delete and search keep working.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import threading
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

import lecture_atlas.server as srv
from lecture_atlas import asr
from lecture_atlas.library import Library

LONG_COURSE = "Introduction to the Comparative History of Scientific Instrumentation"

# (course as typed at Import, title, class date), in import order.
LECTURES = [
    ("MATH 220", "Fourier series", "2026-10-05"),
    ("  math   220 ", "Fourier series continued", "2026-10-12"),
    ("Math 220", "Parseval's identity", "2026-10-01"),
    ("CS 10", "Graph search", "2026-10-07"),
    ("CS 9", "Binary search", "2026-10-20"),
    ("Économie", "Supply", "2026-10-21"),
    (unicodedata.normalize("NFD", "Économie"), "Demand", "2026-10-22"),
    (LONG_COURSE, "Astrolabes", "2026-10-23"),
]

# Stands in for the desktop window: it posts what the page sends and hands back the window's reply.
READER = """
window.webkit = {messageHandlers: {library: {postMessage: async raw => {
  const reply = await (await fetch('__bridge', {method: 'POST', body: raw})).json();
  if (reply.event) window.receive(reply);
}}}};
;(async () => {
  const wait = async check => {
    for (let i = 0; i < 200; i++) { if (check()) return; await new Promise(r => setTimeout(r, 25)); }
    throw new Error('timed out waiting for ' + check);
  };
  const tick = () => new Promise(r => setTimeout(r, 50));
  const groups = () => [...document.querySelectorAll('#chapters details')];
  const panel = () => groups().map(g => ({
    name: g.querySelector('.course-name').textContent,
    count: g.querySelector('summary small').textContent,
    open: g.open,
    titles: [...g.querySelectorAll('.chapter-title')].map(e => e.textContent),
  }));
  const open = () => panel().filter(g => g.open).map(g => g.name);
  const heading = name => groups().find(g => g.querySelector('.course-name').textContent === name).querySelector('summary');
  const idOf = title => chapters.find(c => c.title === title).id;
  const reading = () => $('main h1').textContent;
  // Its heading takes the next lecture's spelling once the first one imported is deleted.
  const math = () => panel().find(g => /^\\s*math\\s+220\\s*$/i.test(g.name));
  const read = async title => { await openChapter(idOf(title)); await tick(); };
  const press = async name => { heading(name).click(); await tick(); };
  const searchFor = async (words) => {
    $('#search').value = words;
    await filter();
    $('#passages .passage').click();
    await wait(() => !$('#search').value);
    await tick();
  };
  const seen = {};
  try {
    await wait(() => chapter && !$('#search').disabled);
    await tick();
    seen.start = panel();
    seen.startReading = reading();

    await press('CS 9');
    await press('MATH 220');
    await read('Binary search');
    seen.kept = open();

    await read('Fourier series');
    await press('MATH 220');
    await searchFor('Fourier series');
    seen.sameLectureFromSearch = open();
    await press('CS 10');
    await press('CS 10');
    await searchFor('Graph search');
    seen.otherCourseFromSearch = open();

    await read('Fourier series');
    $('#delete-class').click();
    $('#confirm-delete').click();
    await wait(() => chapters.length === %(after_delete)d && reading() !== 'Fourier series' && reading());
    await tick();
    seen.afterDelete = {reading: reading(), math: math()};

    const pencil = `sidebar-rename-${chapter.id}`;
    document.getElementById(pencil).click();
    $('#rename-title-input').value = 'Fourier transforms';
    $('#confirm-rename').click();
    await wait(() => reading() === 'Fourier transforms');
    await tick();
    seen.afterRename = {math: math(), focusReturned: document.activeElement.id === pencil};

    const add = async (course, title) => {
      window.receive({event: 'selected', name: title + '.txt', title, day: '2026-11-02', audio: false});
      $('#details').elements.course.value = course;
      $('#details').requestSubmit();
      await wait(() => reading() === title);
      await tick();
    };
    await add('ART 1', 'Perspective');
    await add('cs 9', 'Heaps');
    seen.afterImport = panel();

    groups().forEach(g => g.open = true);
    await tick();
    const lines = e => Math.round(e.getBoundingClientRect().height / parseFloat(getComputedStyle(e).lineHeight));
    const long = heading('%(long)s');
    seen.narrow = {
      panelWidth: $('#courses').offsetWidth,
      overflow: $('#courses').scrollWidth - $('#courses').clientWidth,
      shortNameLines: lines(heading(math().name).querySelector('.course-name')),
      longNameShare: long.querySelector('.course-name').offsetWidth / long.offsetWidth,
    };
  } catch (error) {
    seen.failed = String(error && error.stack || error);
  }
  await fetch('__seen', {method: 'POST', body: JSON.stringify(seen)});
})();
"""


@unittest.skipUnless(shutil.which("chromium"), "needs a Chromium browser")
class CourseGroupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        library = Library(root / "lib")

        def import_txt(course, title, day):
            path = root / f"{title}.txt"
            path.write_text(f"{title} is the topic today.")
            return library.import_file(path, course, title, day, asr.FasterWhisper())

        for lecture in LECTURES:
            import_txt(*lecture)
        script = READER % {"after_delete": len(library.catalog()) - 1, "long": LONG_COURSE}
        web = root / "web"
        shutil.copytree(srv.WEB, web)
        (web / "app.js").write_text((web / "app.js").read_text() + script)
        seen: dict = {}
        finished = threading.Event()

        class Page(srv.Handler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                reply = {}
                if self.path.endswith("__seen"):
                    seen.update(body)
                    finished.set()
                elif body["action"] == "import":
                    reply = {"event": "imported", "value": import_txt(body["course"], body["title"], body["day"])}
                elif body["action"] in ("rename_lecture", "delete_lecture"):
                    expected = {f"expected_{key}": body[key] for key in ("course", "title", "day", "sample")}
                    reply = {"request_id": body["request_id"], "lecture": body["lecture"]}
                    if body["action"] == "rename_lecture":
                        result = library.rename_lecture(body["lecture"], body["new_title"], **expected)
                        reply |= {"event": "lecture_renamed", "value": {"title": result["title"]}}
                    else:
                        library.delete_lecture(body["lecture"], **expected)
                        reply |= {"event": "lecture_deleted", "value": {"cleanup_status": "none"}}
                self.reply("application/json", json.dumps(reply).encode())

        with mock.patch.object(srv, "WEB", web), mock.patch.object(srv, "Handler", Page), srv.serve(library) as url:
            log = root / "browser.log"
            with log.open("wb") as errors:
                # Under 1000px wide, the side panels are at their narrowest.
                browser = subprocess.Popen(
                    ["chromium", "--headless=new", "--disable-gpu", "--no-sandbox", "--password-store=basic", "--window-size=900,900",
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

    def test_same_named_courses_share_one_heading_in_alphabetical_order_oldest_lecture_first(self):
        panel = self.seen["start"]
        self.assertEqual(
            [(g["name"], g["count"]) for g in panel],
            [("CS 9", "1 lecture"), ("CS 10", "1 lecture"), ("Économie", "2 lectures"), ("HIST 204", "1 lecture"),
             (LONG_COURSE, "1 lecture"), ("MATH 220", "3 lectures"), ("MATH 301", "1 lecture")],
        )
        self.assertEqual(panel[5]["titles"], ["Parseval's identity", "Fourier series", "Fourier series continued"])

    def test_only_the_course_being_read_starts_open(self):
        self.assertEqual(self.seen["startReading"], "Parseval's identity")
        self.assertEqual([g["name"] for g in self.seen["start"] if g["open"]], ["MATH 220"])

    def test_opened_and_closed_headings_stay_so_when_the_list_is_redrawn(self):
        self.assertEqual(self.seen["kept"], ["CS 9"])

    def test_opening_a_lecture_from_search_opens_its_course(self):
        self.assertIn("MATH 220", self.seen["sameLectureFromSearch"])
        self.assertIn("CS 10", self.seen["otherCourseFromSearch"])

    def test_delete_moves_to_the_next_lecture_of_the_course_however_its_name_is_typed(self):
        after = self.seen["afterDelete"]
        self.assertEqual(after["reading"], "Fourier series continued")
        self.assertEqual((after["math"]["count"], after["math"]["open"]), ("2 lectures", True))

    def test_rename_keeps_the_course_open_and_returns_focus_to_the_pencil(self):
        after = self.seen["afterRename"]
        self.assertEqual(after["math"]["titles"], ["Parseval's identity", "Fourier transforms"])
        self.assertTrue(after["math"]["open"])
        self.assertTrue(after["focusReturned"])

    def test_a_new_course_name_at_import_adds_a_heading_and_a_known_one_joins_it(self):
        panel = {g["name"]: g for g in self.seen["afterImport"]}
        self.assertEqual(list(panel)[0], "ART 1")
        self.assertEqual((panel["ART 1"]["titles"], panel["ART 1"]["open"]), (["Perspective"], True))
        self.assertEqual((panel["CS 9"]["count"], panel["CS 9"]["titles"]), ("2 lectures", ["Binary search", "Heaps"]))

    def test_long_and_short_names_fit_the_narrow_panel(self):
        narrow = self.seen["narrow"]
        self.assertEqual((narrow["panelWidth"], narrow["overflow"]), (190, 0))
        self.assertEqual(narrow["shortNameLines"], 1)
        # A long name gets the width beside the arrow; its count moves to the next line.
        self.assertGreater(narrow["longNameShare"], 0.7)


if __name__ == "__main__":
    unittest.main()
