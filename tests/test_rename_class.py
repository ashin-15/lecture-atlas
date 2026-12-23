"""Tests for open-class Rename class (LEA-38) and Desktop mutual-exclusion guards."""

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from lecture_atlas import asr
from lecture_atlas.__main__ import Desktop
from lecture_atlas.library import MAX_TITLE_UTF16, SAMPLES, Library
from lecture_atlas.mapper import prepare_consent_preview, prepare_notes_consent_preview


class RenameClassTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.library = Library(self.root / "data")

    def _import_txt(self, name, contents, course="HIST 204", title=None, day="2026-10-14"):
        path = self.root / name
        path.write_text(contents)
        return self.library.import_file(path, course, title if title is not None else path.stem, day, asr.FasterWhisper())

    def _seed_notes_and_map(self, lecture_id):
        map_data = {
            "nodes": [{"title": "Freight", "kind": "concept", "summary": "Test", "spans": [], "verified": True}],
            "verified_count": 1,
            "flagged_count": 0,
        }
        doc = {
            "label": "Test notes",
            "sections": [{"id": "s1", "title": "Freight", "items": []}],
            "learning_checklist": [{"id": "c1", "text": "Review freight"}],
        }
        self.library.save_study_notes(
            lecture_id,
            mode="notes_offline",
            provider="offline",
            model="deterministic-rules",
            consent_sha256="abc123",
            document=doc,
            coverage={},
            map_data=map_data,
        )
        self.library.set_checklist_tick(lecture_id, "c1", True)

    def _fts_integrity_ok(self, lib=None):
        target = lib or self.library
        with target.connect() as db:
            db.execute("INSERT INTO words(words, rank) VALUES('integrity-check', 1)")

    def test_rename_sample_and_duplicate_import_persist_and_preserve_data(self):
        # Intent: LEA-38 rename sample & import without altering IDs, order, study work, audio, search or consent.
        history_wav = SAMPLES / "history.wav"
        history_bytes = history_wav.read_bytes()
        catalog_before = self.library.catalog()
        hist = next(c for c in catalog_before if c["sample"] and c["course"] == "HIST 204")
        math = next(c for c in catalog_before if c["sample"] and c["course"] != "HIST 204")

        dup_id = self._import_txt(
            "Freight.txt",
            "Rail freight tariffs shaped inland towns.",
            course=hist["course"],
            title=hist["title"],
            day=hist["day"],
        )
        self._seed_notes_and_map(hist["id"])

        order_before = [c["id"] for c in self.library.catalog()]
        courses_before = self.library.known_courses()
        passages_before = self.library.passages(hist["id"])
        audio_before = self.library.audio(hist["id"])
        notes_before = self.library.study_notes(hist["id"])
        map_before = self.library.concept_map(hist["id"])
        search_before = self.library.search("freight")
        prompt_before = prepare_consent_preview(
            self.library, hist["id"], None, provider="prompt_pack", account_id="prompt_pack"
        )
        notes_preview_before = prepare_notes_consent_preview(
            self.library, hist["id"], None, mode="notes_offline", provider="offline", account_id="offline"
        )

        new_title = "  Railways   and regional freight tariffs  "
        expected_trimmed = "Railways   and regional freight tariffs"
        res = self.library.rename_lecture(
            hist["id"],
            new_title,
            expected_course=hist["course"],
            expected_title=hist["title"],
            expected_day=hist["day"],
            expected_sample=True,
        )
        self.assertEqual(res["status"], "renamed")
        self.assertEqual(res["lecture_id"], hist["id"])
        self.assertEqual(res["title"], expected_trimmed)
        self.assertEqual(res["old_title"], hist["title"])

        # Duplicate import with same original title/course/day must remain untouched.
        self.assertEqual(self.library.get_lecture(dup_id)["title"], hist["title"])
        self.assertEqual(self.library.get_lecture(math["id"])["title"], math["title"])

        # Reopen from disk to confirm persistence for both sample and import.
        reopened = Library(self.library.directory)
        self.assertEqual(reopened.get_lecture(hist["id"])["title"], expected_trimmed)
        self.assertEqual(reopened.get_lecture(dup_id)["title"], hist["title"])
        self.assertEqual([c["id"] for c in reopened.catalog()], order_before)
        self.assertEqual(reopened.known_courses(), courses_before)
        self.assertEqual(reopened.passages(hist["id"]), passages_before)
        self.assertEqual(reopened.audio(hist["id"]), audio_before)
        self.assertEqual(reopened.study_notes(hist["id"]), notes_before)
        self.assertEqual(reopened.concept_map(hist["id"]), map_before)
        self.assertEqual(history_wav.read_bytes(), history_bytes)

        # Search still matches passage words and tags only, not titles.
        self.assertEqual(reopened.search("freight"), search_before)
        self.assertEqual(reopened.search("regional freight tariffs"), [])

        # Outgoing consent previews and digests must not change.
        prompt_after = prepare_consent_preview(
            reopened, hist["id"], None, provider="prompt_pack", account_id="prompt_pack"
        )
        notes_preview_after = prepare_notes_consent_preview(
            reopened, hist["id"], None, mode="notes_offline", provider="offline", account_id="offline"
        )
        self.assertEqual(prompt_after.sha256, prompt_before.sha256)
        self.assertEqual(prompt_after.outgoing_text, prompt_before.outgoing_text)
        self.assertEqual(notes_preview_after.sha256, notes_preview_before.sha256)
        self.assertEqual(notes_preview_after.outgoing_text, notes_preview_before.outgoing_text)

        # Stale delete with old title must be rejected.
        stale_del = reopened.delete_lecture(
            hist["id"],
            expected_course=hist["course"],
            expected_title=hist["title"],
            expected_day=hist["day"],
            expected_sample=True,
        )
        self.assertEqual(stale_del["status"], "stale")
        self._fts_integrity_ok(reopened)

    def test_title_validation_boundaries_unicode_and_utf16(self):
        # Intent: LEA-38 enforce single-line non-blank trimmed title within 240 UTF-16 code units.
        lid = self._import_txt("Valid.txt", "Some passage.", course="CS 101", title="Original", day="2026-10-01")

        # Exactly 240 BMP chars allowed.
        exact_240 = "a" * MAX_TITLE_UTF16
        res = self.library.rename_lecture(lid, exact_240)
        self.assertEqual(res["status"], "renamed")
        self.assertEqual(res["title"], exact_240)

        # 241 BMP chars rejected.
        with self.assertRaises(ValueError):
            self.library.rename_lecture(lid, "a" * (MAX_TITLE_UTF16 + 1))

        # Supplementary plane character (U+1F4DA) is 2 UTF-16 code units.
        emoji_240 = "📚" * 120
        res = self.library.rename_lecture(lid, emoji_240)
        self.assertEqual(res["status"], "renamed")
        self.assertEqual(res["title"], emoji_240)

        emoji_242 = "📚" * 121
        with self.assertRaises(ValueError):
            self.library.rename_lecture(lid, emoji_242)

        # Blank, whitespace-only, multiline and non-string rejected.
        for bad in ("", "   \t ", "Line one\nLine two", "Line one\rLine two", 123, None):
            with self.assertRaises(ValueError):
                self.library.rename_lecture(lid, bad)

        # Duplicate title with different case/punctuation/Unicode retained verbatim.
        special = "Lecture 4: <script>alert(1)</script> — naïve café"
        res = self.library.rename_lecture(lid, f"  {special}  ")
        self.assertEqual(res["status"], "renamed")
        self.assertEqual(res["title"], special)

        # Invalid lecture IDs rejected.
        for bad_id in (0, -1, True, "1", None):
            with self.assertRaises(ValueError):
                self.library.rename_lecture(bad_id, "Valid")

    def test_unchanged_stale_missing_and_rollback(self):
        # Intent: LEA-38 reject unchanged, stale, missing and preserve old title on DB failure.
        lid = self._import_txt("Guard.txt", "Guarded passage.", course="PHY 101", title="Initial", day="2026-10-05")

        unchanged = self.library.rename_lecture(
            lid,
            "  Initial  ",
            expected_course="PHY 101",
            expected_title="Initial",
            expected_day="2026-10-05",
            expected_sample=False,
        )
        self.assertEqual(unchanged["status"], "unchanged")

        # Stale rename across a second connection.
        second = Library(self.library.directory)
        second.rename_lecture(
            lid,
            "Updated Elsewhere",
            expected_course="PHY 101",
            expected_title="Initial",
            expected_day="2026-10-05",
            expected_sample=False,
        )
        stale = self.library.rename_lecture(
            lid,
            "Should Not Overwrite",
            expected_course="PHY 101",
            expected_title="Initial",
            expected_day="2026-10-05",
            expected_sample=False,
        )
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(self.library.get_lecture(lid)["title"], "Updated Elsewhere")

        # Simulated DB error rolls back cleanly.
        with self.library.connect() as db:
            db.execute(
                "CREATE TRIGGER fail_upd BEFORE UPDATE ON lectures BEGIN "
                "SELECT RAISE(ABORT, 'simulated rename failure'); END"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.library.rename_lecture(lid, "Blocked Update")
        self.assertEqual(self.library.get_lecture(lid)["title"], "Updated Elsewhere")
        with self.library.connect() as db:
            db.execute("DROP TRIGGER fail_upd")

        # Missing target returns not_found.
        self.library.delete_lecture(lid)
        missing = self.library.rename_lecture(lid, "Ghost")
        self.assertEqual(missing["status"], "not_found")

    def test_desktop_bridge_blocks_rename_and_validates_payload(self):
        # Intent: LEA-38 mutual exclusion between rename, delete, import, map, notes and payload checks.
        events = []
        desktop = Desktop.__new__(Desktop)
        desktop.library = self.library
        desktop.url = "http://127.0.0.1:1/test/"
        desktop.job = None
        desktop.map_busy = False
        desktop.notes_busy = False
        desktop.delete_busy = False
        desktop.rename_busy = False
        desktop._notes_cancel = Event()
        desktop.approved_packs = {1: {"pack_id": "p1", "prompt_text": "hello"}}
        desktop.notify = lambda event, value=None, **details: events.append((event, value, details))

        hist = next(c for c in self.library.catalog() if c["sample"])
        payload = {
            "lecture": hist["id"],
            "course": hist["course"],
            "title": hist["title"],
            "day": hist["day"],
            "sample": True,
            "new_title": "New valid title",
            "request_id": "ren-1",
        }
        for flag in ("job", "map_busy", "notes_busy", "delete_busy", "rename_busy"):
            with self.subTest(busy_flag=flag):
                events.clear()
                setattr(desktop, flag, object() if flag == "job" else True)
                desktop._handle_rename_lecture(payload)
                setattr(desktop, flag, None if flag == "job" else False)
                self.assertEqual(events[0][0], "rename_error")
                self.assertEqual(events[0][2]["status"], "busy")
                self.assertIn(1, desktop.approved_packs)

        # Delete is also blocked when rename_busy is True.
        events.clear()
        desktop.rename_busy = True
        desktop._handle_delete_lecture({k: v for k, v in payload.items() if k != "new_title"})
        desktop.rename_busy = False
        self.assertEqual(events[0][0], "delete_error")
        self.assertEqual(events[0][2]["status"], "busy")

        # Invalid request_id, blank, unchanged and overlong new_title are rejected before worker launch.
        for bad_patch, expected_status in [
            ({"request_id": ""}, "invalid"),
            ({"lecture": True}, "invalid"),
            ({"new_title": "   "}, "invalid"),
            ({"new_title": "two\nlines"}, "invalid"),
            ({"new_title": "x" * 241}, "invalid"),
            ({"new_title": f"  {hist['title']}  "}, "unchanged"),
        ]:
            with self.subTest(bad=bad_patch):
                events.clear()
                desktop._handle_rename_lecture({**payload, **bad_patch})
                self.assertEqual(events[0][0], "rename_error")
                self.assertEqual(events[0][2]["status"], expected_status)


if __name__ == "__main__":
    unittest.main()
