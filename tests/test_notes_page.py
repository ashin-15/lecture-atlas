"""The study notes page as a browser draws it, for new notes and for notes saved by the previous release.

Intent (the person's words): "Use KaTeX for all maths, including inline", "Replace the source buttons with one time range
per topic, and show exact sources on hover or in a Show sources mode", "Hide internal messages", "Make explanations about
16px in your main text colour" and "box only the key results". Their approval of KaTeX was for a bundled copy "with no
network request". README's promise: "Show sources lists the exact quotes and times behind each block". The new notes are a
real reply for the bundled sample chapter, with the related topic of test_related_topics added.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).parent))

import synthetic_notes as sn
from test_related_topics import RELATED, sample_notes

import lecture_atlas.server as srv
from lecture_atlas.cloud_notes import NOTES_MODE
from lecture_atlas.library import Library

UNREADABLE = r"\frac{a_0}{"

READER = """
// The app's page always has a bridge to its host; this one only reads.
window.webkit = {messageHandlers: {library: {postMessage() {}}}};
;(async () => {
  const wait = async check => { for (let i = 0; i < 300 && !check(); i++) await new Promise(r => setTimeout(r, 50)); };
  const seen = {};
  const look = async id => {
    await wait(() => chapter);
    await openChapter(id);
    await wait(() => chapter.id === id && currentNotes);
    setReaderMode('notes');
    await document.fonts.ready;
    const notes = $('#study-notes');
    const shown = sel => [...notes.querySelectorAll(sel)].filter(e => e.getClientRects().length);
    const page = {
      katex: notes.querySelectorAll('.katex').length,
      addedNodes: [...notes.querySelectorAll('.nt-map-node strong')].map(e => e.innerText).filter(t => t.endsWith('(added)')),
      mapKatex: notes.querySelectorAll('.nt-map-node .katex').length,
      unreadable: [...notes.querySelectorAll('.math-source')].map(e => e.textContent),
      text: notes.innerText,
      addedPerTopic: [...notes.querySelectorAll('.nt-topic')].map(t => [...t.querySelectorAll('.nt-origin-label')].filter(e => e.offsetWidth > 1 && e.innerText.startsWith('Added')).length),
      topics: notes.querySelectorAll('.nt-topic').length,
      times: notes.querySelectorAll('.nt-topic .nt-when').length,
      sourcesAtFirst: shown('.source-btn').length,
      explanation: [...new Set([...notes.querySelectorAll('.nt-topic .nt-block > p:not([class])')].map(p => getComputedStyle(p).fontSize + ' ' + getComputedStyle(p).color))],
      ink: getComputedStyle(document.body).color,
      boxed: shown('.nt-topic *').filter(e => getComputedStyle(e).borderTopWidth !== '0px' && e.tagName !== 'BUTTON' && !e.closest('.katex')).map(e => e.className),
    };
    const toggle = notes.querySelector('.sources-toggle');
    toggle.focus();
    page.toggleTakesFocus = document.activeElement === toggle;
    toggle.click();
    page.sourcesAfter = shown('.source-btn').map(e => e.innerText);
    page.sourcesPerBlock = [...notes.querySelectorAll('.nt-sources')].map(box => [...box.children].filter(e => e.getClientRects().length).map(e => e.innerText));
    notes.querySelector('.sources-toggle').click();
    page.sideMath = $('#concept-map').querySelectorAll('.katex').length;
    page.sideText = $('#concept-map').textContent;
    return page;
  };
  try {
    for (const id of %(lectures)s) seen[id] = await look(id);
    seen.requests = performance.getEntriesByType('resource').map(e => e.name);
    seen.mathFont = [...document.fonts].some(f => f.family === 'KaTeX_Math' && f.status === 'loaded');
  } catch (error) {
    seen.failed = String(error && error.stack || error);
  }
  await fetch('__seen', {method: 'POST', body: JSON.stringify(seen)});
})();
"""


@unittest.skipUnless(shutil.which("chromium"), "needs a Chromium browser")
class NotesPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        library = Library(root / "lib")
        cls.new = next(lec["id"] for lec in library.catalog() if "Symmetric matrix" in lec["title"])
        cls.document, map_data = sample_notes(library, RELATED)
        cls.document["topics"][0]["meaning"].append(
            {"type": "formula", "name": [], "latex": UNREADABLE, "conditions": [], "key_result": False, "origin": "standard", "matched": True, "sources": []})
        # The sample's own derivations cite few quotes, so one cites every quote of the lecture, as a long real one does.
        topics = cls.document["topics"]
        cited = [src for t in topics for b in (t["idea"], *t["meaning"], *t["working"]) for src in b["sources"]]
        cls.quotes = list(dict.fromkeys(src["quote"] for src in cited))
        long = next(b for b in topics[-1]["working"] if b["type"] == "derivation")
        long["sources"] = [next(src for src in cited if src["quote"] == quote) for quote in cls.quotes]
        cls.document["shortfalls"].append("No formula is marked as a key result.")
        cls.old, _ = sn.build_lecture(library)
        saved = json.loads((Path(__file__).parent / "saved_notes_v2.json").read_text())
        for lid, document, nodes in ((cls.new, cls.document, map_data), (cls.old, saved["document"], saved["map"])):
            library.save_study_notes(lid, mode=NOTES_MODE, provider="claude_code", model="claude-opus-5-6", consent_sha256="0" * 64,
                                     document=document, coverage={}, map_data=nodes)
        cls.seen = cls.open_in_browser(root, library)

    @classmethod
    def open_in_browser(cls, root: Path, library: Library) -> dict:
        web = root / "web"
        shutil.copytree(srv.WEB, web)
        (web / "app.js").write_text((web / "app.js").read_text() + READER % {"lectures": json.dumps([cls.new, cls.old])})
        seen: dict = {}
        finished = threading.Event()

        class Page(srv.Handler):
            def do_POST(self):
                if self.path != f"{self.server.prefix}__seen":
                    return self.send_error(404)
                seen.update(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                finished.set()
                self.reply("application/json", b"{}")

        with mock.patch.object(srv, "WEB", web), mock.patch.object(srv, "Handler", Page), srv.serve(library) as url:
            log = root / "browser.log"
            with log.open("wb") as errors:
                browser = subprocess.Popen(
                    ["chromium", "--headless=new", "--disable-gpu", "--no-sandbox", "--window-size=1440,1000",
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
        cls.url = url
        return seen

    def page(self, lecture: int) -> dict:
        return self.seen[str(lecture)]

    def test_katex_draws_every_formula_from_the_apps_own_files(self):
        page = self.page(self.new)
        self.assertGreater(page["katex"], 40)
        self.assertEqual(page["mapKatex"], sum(1 for n in self.document["map"]["nodes"] if n["latex"]))
        self.assertGreater(page["sideMath"], 0)
        self.assertTrue(self.seen["mathFont"])
        self.assertEqual([r for r in self.seen["requests"] if urlsplit(r).netloc != urlsplit(self.url).netloc], [])

    def test_only_the_related_node_is_marked_added_and_the_side_map_leaves_it_out(self):
        page = self.page(self.new)
        self.assertEqual(page["addedNodes"], [f"{RELATED['title']} (added)"])
        self.assertNotIn(RELATED["title"], page["sideText"])
        self.assertIn("Rayleigh quotient lower bound", page["sideText"])

    def test_a_formula_katex_cannot_read_stays_readable(self):
        self.assertEqual(self.page(self.new)["unreadable"], [UNREADABLE])

    def test_one_time_range_per_topic_and_exact_quotes_only_in_show_sources(self):
        page = self.page(self.new)
        # The related topic was not said in the lecture, so it has no time and says what needs it instead.
        self.assertEqual((page["times"], page["topics"]), (2, 3))
        self.assertIn("Needed for: The Rayleigh quotient bound and its nonzero condition", page["text"])
        self.assertEqual(page["sourcesAtFirst"], 0)
        self.assertTrue(page["toggleTakesFocus"])
        self.assertTrue(any("For any real symmetric matrix A, all eigenvalues remain real." in s for s in page["sourcesAfter"]))

    def test_show_sources_lists_every_quote_of_a_long_derivation(self):
        self.assertGreater(len(self.quotes), 6)
        listed = [[text.split("\n", 1)[-1].strip("“”") for text in block] for block in self.page(self.new)["sourcesPerBlock"]]
        self.assertIn(self.quotes, listed)

    def test_internal_messages_stay_hidden_and_added_text_is_labelled_once_per_topic(self):
        text = self.page(self.new)["text"]
        self.assertNotIn("No formula is marked as a key result", text)
        self.assertNotIn("Plain text", text)
        self.assertEqual(self.page(self.new)["addedPerTopic"], [1, 1, 1])

    def test_explanations_are_16px_in_the_main_colour_and_only_key_results_are_boxed(self):
        page = self.page(self.new)
        self.assertEqual(page["explanation"], [f"16px {page['ink']}"])
        self.assertEqual({c for c in page["boxed"] if "key-result" not in c}, set())
        self.assertGreater(len(page["boxed"]), 0)

    def test_notes_saved_by_the_previous_release_open_in_the_new_look(self):
        page = self.page(self.old)
        self.assertGreater(page["katex"], 5)
        self.assertEqual(page["unreadable"], [])
        self.assertEqual(page["sourcesAtFirst"], 0)
        self.assertGreater(len(page["sourcesAfter"]), 0)
        self.assertNotIn("Plain text", page["text"])
        self.assertEqual({c for c in page["boxed"] if "key-result" not in c}, set())


if __name__ == "__main__":
    unittest.main()
