"""Search in any word order, the replay controls, the narrow toolbar and the side panel buttons.

Intent (approved plan, "Find words in any order and replay faster"): "Search finds passages holding all the words in
any order (matrix eigenvalues finds the sample), exact phrases first and quoted text exact; the player has 1x to 2x
speed, 10 seconds back and forward and Space to play; toolbar names do not split mid-word down to 820 pixels wide."

Intent for the panel buttons (the person's words, pointing at Courses and Context in the top bar): "Move this to the
respective windows itself instead of it being in the top bar."
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import lecture_atlas.server as srv
from lecture_atlas.library import Library

# The first line says both words so often that relevance alone ranks it above the exact phrase in the second.
NOTES = (
    "Eigenvalues belong to a matrix: each matrix has eigenvalues, and those eigenvalues describe that matrix.\n"
    "Next week, after the break and the short quiz on last week's reading, we will look at why the matrix eigenvalues "
    "settle how a long running system behaves over time, which is the question the whole second half of this course "
    "keeps coming back to.\n"
)


class SearchTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.library = Library(root / "lib")
        self.root = root

    def found(self, query):
        return ["".join(hit["text"]) for hit in self.library.search(query)]

    def test_words_are_found_in_any_order_and_only_where_all_of_them_are(self):
        both = [
            "For any real symmetric matrix A, all eigenvalues remain real.",
            "Take a diagonal matrix with entries two and five. Those are its eigenvalues.",
        ]
        for query in ("matrix eigenvalues", "eigenvalues matrix", "eigenvalues matr", "matrix - eigenvalues"):
            with self.subTest(query=query):
                self.assertCountEqual(self.found(query), both)
        self.assertEqual(self.found("matrix railways"), [])

    def test_quoted_text_is_matched_exactly(self):
        self.assertEqual(self.found('"matrix eigenvalues"'), [])
        self.assertEqual(self.found('"diagonal matrix"'),
                         ["Take a diagonal matrix with entries two and five. Those are its eigenvalues."])
        self.assertEqual(self.found('"diagonal matr"'), [])

    def test_the_exact_phrase_comes_first(self):
        notes = self.root / "notes.txt"
        notes.write_text(NOTES)
        self.library.import_file(notes, "MATH 301", "Revision", "2026-11-02", speech=None)
        self.assertTrue(self.found("matrix eigenvalues")[0].startswith("Next week"))


# Drives the real page. Synthetic key events run the page's own handlers but never a control's native action,
# so for keys the driver reads whether the page took the key and whether playback changed.
DRIVER = """
// Stands in for the desktop window, which the page tells where the reader is.
window.webkit = {messageHandlers: {library: {postMessage: () => {}}}};
;(async () => {
  const wait = async check => {
    for (let i = 0; i < 200; i++) { if (check()) return; await new Promise(r => setTimeout(r, 25)); }
    throw new Error('timed out waiting for ' + check);
  };
  const tick = () => new Promise(r => setTimeout(r, 100));
  const press = async (target, key) => {
    const event = new KeyboardEvent('keydown', {key, bubbles: true, cancelable: true});
    const before = audio.paused;
    target.dispatchEvent(event);
    await tick();
    return {taken: event.defaultPrevented, toggled: audio.paused !== before};
  };
  const click = target => { target.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true})); target.click(); };
  const seen = {};
  try {
    await wait(() => chapter && !$('#search').disabled && audio.readyState > 0);
    const first = chapter.id;

    seen.skips = [];
    for (const id of ['#forward', '#forward', '#forward', '#back', '#back', '#back']) {
      click($(id));
      await wait(() => !audio.seeking);
      seen.skips.push(audio.currentTime);
    }
    seen.length = chapter.seconds;

    seen.speeds = [...$('#speed').options].map(o => Number(o.value));
    $('#speed').value = '1.5';
    $('#speed').dispatchEvent(new Event('change'));
    await openChapter(chapters.find(c => c.id !== first).id);
    await wait(() => chapter.id !== first && audio.readyState > 0);
    seen.rateOnNextLecture = audio.playbackRate;

    seen.body = await press(document.body, ' ');
    seen.again = await press(document.body, ' ');
    click($('#view-transcript'));
    seen.clickedButton = await press($('#view-transcript'), ' ');
    seen.clickedSpeed = await press($('#speed'), ' ');
    seen.searchField = await press($('#search'), ' ');
    await press(document.body, 'Tab');
    seen.tabbedButton = await press($('#view-transcript'), ' ');
    $('#delete-class').click();
    seen.dialog = await press(document.body, ' ');
    deleteDialog.close();

    seen.panels = ['courses', 'context'].map(name => {
      const panel = $('#' + name), button = panel.querySelector('[aria-controls=' + name + ']');
      const state = () => ({width: panel.offsetWidth, label: button.getAttribute('aria-label'),
                            button: button.offsetWidth > 0, heading: panel.querySelector('h2 small').offsetWidth > 0});
      const open = state();
      click(button);
      const folded = state();
      click(button);
      return {open, folded, again: state()};
    });
    $('#account-chip').textContent = 'Codex · GPT-5.2-Codex-Max';
    const header = $('header');
    seen.toolbar = {
      width: innerWidth,
      overflow: header.scrollWidth - header.clientWidth,
      // A one-line button is as tall as the search field; a split name makes it taller.
      heights: [...document.querySelectorAll('.tools button')].map(b => b.offsetHeight - $('#search').offsetHeight),
      searchWidth: $('#search').offsetWidth,
    };
  } catch (error) {
    seen.failed = String(error && error.stack || error);
  }
  await fetch('__seen', {method: 'POST', body: JSON.stringify(seen)});
})();
"""


@unittest.skipUnless(shutil.which("chromium"), "needs a Chromium browser")
class PlayerAndToolbarTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        library = Library(root / "lib")
        web = root / "web"
        shutil.copytree(srv.WEB, web)
        (web / "app.js").write_text((web / "app.js").read_text() + DRIVER)
        seen: dict = {}
        finished = threading.Event()

        class Page(srv.Handler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path.endswith("__seen"):
                    seen.update(json.loads(body))
                    finished.set()
                self.reply("application/json", b"{}")

        with mock.patch.object(srv, "WEB", web), mock.patch.object(srv, "Handler", Page), srv.serve(library) as url:
            log = root / "browser.log"
            with log.open("wb") as errors:
                browser = subprocess.Popen(
                    ["chromium", "--headless=new", "--disable-gpu", "--no-sandbox", "--password-store=basic",
                     "--mute-audio", "--autoplay-policy=no-user-gesture-required",
                     # The narrowest window the app allows.
                     "--window-size=820,700", f"--user-data-dir={root / 'profile'}", url],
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

    def test_back_and_forward_move_ten_seconds_within_the_recording(self):
        length = self.seen["length"]
        for got, want in zip(self.seen["skips"], [10, 20, length, length - 10, length - 20, 0], strict=True):
            self.assertAlmostEqual(got, want, delta=0.1)

    def test_speed_runs_from_1x_to_2x_and_stays_for_the_next_lecture(self):
        self.assertEqual(self.seen["speeds"], [1, 1.25, 1.5, 1.75, 2])
        self.assertEqual(self.seen["rateOnNextLecture"], 1.5)

    def test_space_plays_and_pauses_also_after_a_click_on_a_control(self):
        for where in ("body", "again", "clickedButton", "clickedSpeed"):
            with self.subTest(where=where):
                self.assertEqual(self.seen[where], {"taken": True, "toggled": True})

    def test_space_keeps_its_own_job_in_text_fields_dialogs_and_on_a_control_reached_by_tab(self):
        for where in ("searchField", "tabbedButton", "dialog"):
            with self.subTest(where=where):
                self.assertEqual(self.seen[where], {"taken": False, "toggled": False})

    def test_each_side_panel_is_folded_and_opened_by_its_own_button(self):
        for name, seen in zip(("courses", "context"), self.seen["panels"], strict=True):
            with self.subTest(panel=name):
                open_, folded = seen["open"], seen["folded"]
                self.assertEqual((open_["label"], folded["label"]), (f"Hide {name}", f"Show {name}"))
                self.assertLess(folded["width"], 60)
                self.assertEqual((folded["button"], folded["heading"]), (True, False))
                self.assertEqual(seen["again"], open_)

    def test_toolbar_names_stay_on_one_line_at_the_narrowest_window(self):
        toolbar = self.seen["toolbar"]
        self.assertEqual(toolbar["width"], 820)
        self.assertEqual(toolbar["overflow"], 0)
        self.assertTrue(all(extra <= 2 for extra in toolbar["heights"]), toolbar["heights"])
        self.assertGreaterEqual(toolbar["searchWidth"], 100)


if __name__ == "__main__":
    unittest.main()
