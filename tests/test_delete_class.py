"""Tests for safe individual class deletion (LEA-29, class_scope=all)."""

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from lecture_atlas import asr
from lecture_atlas.__main__ import Desktop
from lecture_atlas.library import SAMPLES, Library
from lecture_atlas.models import Passage
from lecture_atlas.server import serve


class DeleteClassTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.library = Library(self.root / "data")

    def _import_txt(self, name, contents, course="HIST 204", day="2026-10-09"):
        path = self.root / name
        path.write_text(contents)
        return self.library.import_file(path, course, path.stem, day, asr.FasterWhisper())

    def _import_audio(self, source_name="Freight costs.wav", course="HIST 204", title="Freight audio", day="2026-10-14"):
        venv = self.root / "venv"
        if not venv.exists():
            (venv / "bin").mkdir(parents=True)
            (venv / "bin/python").symlink_to(sys.executable)
            (venv / "base.en").mkdir()
            (venv / "base.en/tokenizer.json").touch()
        master = SAMPLES / "history.wav"
        source = self.root / source_name
        shutil.copy2(master, source)
        with (
            patch.object(asr, "VENV", venv),
            patch.dict(os.environ, PYTHONPATH=str(Path(__file__).parent / "standin")),
        ):
            lecture = self.library.import_file(source, course, title, day, asr.FasterWhisper())
        return lecture, source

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

    def test_delete_removes_dependent_rows_and_keeps_fts_consistent(self):
        # Intent: LEA-29 storage cleanup (notes, checklist, map, passages, FTS5 text/tag).
        lid = self._import_txt(
            "Zeppelin.txt",
            "Zeppelin airships crossed the Atlantic.\n[Board chart not captured.]",
            course="HIST 301",
            day="2026-11-01",
        )
        other = self._import_txt(
            "Railways.txt",
            "Railways carried inland freight quickly.",
            course="HIST 301",
            day="2026-11-02",
        )
        self._seed_notes_and_map(lid)
        self.assertTrue(self.library.search("Zeppelin"))
        self.assertIsNotNone(self.library.study_notes(lid))
        self.assertIsNotNone(self.library.concept_map(lid))

        result = self.library.delete_lecture(
            lid,
            expected_course="HIST 301",
            expected_title="Zeppelin",
            expected_day="2026-11-01",
            expected_sample=False,
        )
        self.assertEqual(result["status"], "deleted")
        self.assertEqual(result["cleanup_status"], "none")
        self.assertIsNone(self.library.get_lecture(lid))
        self.assertEqual(self.library.passages(lid), [])
        self.assertIsNone(self.library.study_notes(lid))
        self.assertIsNone(self.library.concept_map(lid))
        self.assertEqual(self.library.search("Zeppelin"), [])
        self.assertTrue(any(hit["lecture"] == other for hit in self.library.search("Railways")))
        self._fts_integrity_ok()

    def test_duplicate_title_course_date_deletes_only_targeted_id(self):
        # Intent: LEA-29 "a class is a single dated lecture, not every entry sharing a course, date or title."
        first = self._import_txt("Same.txt", "Unique alpha token.", course="CS 101", day="2026-10-10")
        second = self._import_txt("Same.txt", "Unique beta token.", course="CS 101", day="2026-10-10")
        self.assertNotEqual(first, second)

        res = self.library.delete_lecture(
            first,
            expected_course="CS 101",
            expected_title="Same",
            expected_day="2026-10-10",
            expected_sample=False,
        )
        self.assertEqual(res["status"], "deleted")
        self.assertIsNone(self.library.get_lecture(first))
        self.assertIsNotNone(self.library.get_lecture(second))
        self.assertEqual(self.library.search("alpha"), [])
        self.assertEqual([h["lecture"] for h in self.library.search("beta")], [second])
        self._fts_integrity_ok()

    def test_course_name_retained_and_served_after_last_class_deleted(self):
        # Intent: LEA-29 keep exact course name for Import even when final class is deleted.
        lid = self._import_txt("Only.txt", "Only passage in rare course.", course="BIO 499", day="2026-10-20")
        self.library.delete_lecture(lid, expected_course="BIO 499", expected_title="Only", expected_day="2026-10-20", expected_sample=False)
        self.assertIn("BIO 499", self.library.known_courses())
        reopened = Library(self.library.directory)
        self.assertIn("BIO 499", reopened.known_courses())
        with serve(reopened) as url:
            opener = build_opener(ProxyHandler({}))
            courses = json.loads(opener.open(f"{url}courses").read())
            self.assertIn("BIO 499", courses)

    def test_non_reused_lecture_ids_and_reimport_does_not_restore_work(self):
        # Intent: LEA-29 nonreused IDs across restarts; reimport is a new class.
        first = self._import_txt("First.txt", "First note text.", course="ECON 101", day="2026-10-01")
        self._seed_notes_and_map(first)
        self.library.delete_lecture(first, expected_course="ECON 101", expected_title="First", expected_day="2026-10-01", expected_sample=False)

        reopened = Library(self.library.directory)
        second = reopened.import_file(
            self.root / "First.txt", "ECON 101", "First", "2026-10-01", asr.FasterWhisper()
        )
        self.assertGreater(second, first)
        self.assertIsNone(reopened.study_notes(second))
        self.assertIsNone(reopened.concept_map(second))
        self._fts_integrity_ok(reopened)

    def test_sample_deletion_persists_across_reopen_and_allows_empty_library_import(self):
        # Intent: submitted class_scope=all removes samples per library without touching bundled files.
        history_wav = SAMPLES / "history.wav"
        math_wav = SAMPLES / "math.wav"
        history_bytes = history_wav.read_bytes()
        math_bytes = math_wav.read_bytes()

        catalog = self.library.catalog()
        self.assertEqual(len(catalog), 2)
        for entry in catalog:
            res = self.library.delete_lecture(
                entry["id"],
                expected_course=entry["course"],
                expected_title=entry["title"],
                expected_day=entry["day"],
                expected_sample=True,
            )
            self.assertEqual(res["status"], "deleted")
            self.assertEqual(res["cleanup_status"], "none")

        self.assertEqual(self.library.catalog(), [])
        self.assertEqual(history_wav.read_bytes(), history_bytes)
        self.assertEqual(math_wav.read_bytes(), math_bytes)

        reopened = Library(self.library.directory)
        self.assertEqual(reopened.catalog(), [])
        # A brand-new library still receives both bundled samples.
        fresh = Library(self.root / "other-data")
        self.assertEqual(len(fresh.catalog()), 2)

        # Importing into the empty library works cleanly.
        path = self.root / "AfterEmpty.txt"
        path.write_text("Fresh lecture after clearing library.")
        new_id = reopened.import_file(path, "HIST 204", "AfterEmpty", "2026-12-01", asr.FasterWhisper())
        self.assertEqual([c["id"] for c in reopened.catalog()], [new_id])
        self._fts_integrity_ok(reopened)

    def test_audio_deletion_removes_only_own_replay_and_protects_source_and_other_classes(self):
        # Intent: LEA-29 audio safety.
        lid1, src1 = self._import_audio("one.wav", title="One")
        lid2, src2 = self._import_audio("two.wav", title="Two")
        src1_bytes = src1.read_bytes()
        replay1 = self.library.audio(lid1)
        replay2 = self.library.audio(lid2)
        self.assertTrue(replay1.is_file())
        self.assertTrue(replay2.is_file())
        self.assertNotEqual(replay1, replay2)

        res = self.library.delete_lecture(
            lid1, expected_course="HIST 204", expected_title="One", expected_day="2026-10-14", expected_sample=False
        )
        self.assertEqual(res["status"], "deleted")
        self.assertEqual(res["cleanup_status"], "deleted")
        self.assertFalse(replay1.exists())
        self.assertTrue(replay2.is_file())
        self.assertEqual(src1.read_bytes(), src1_bytes)
        self.assertTrue(src2.is_file())

    def test_unsafe_replay_targets_are_refused(self):
        # Intent: LEA-29 refuse symlinks, hardlinks, non-UUID names.
        lid, _ = self._import_audio("link.wav", title="Linked")
        replay = self.library.audio(lid)
        hardlink = self.root / "hardlink.wav"
        os.link(replay, hardlink)
        res = self.library.delete_lecture(
            lid, expected_course="HIST 204", expected_title="Linked", expected_day="2026-10-14", expected_sample=False
        )
        self.assertEqual(res["status"], "deleted")
        self.assertEqual(res["cleanup_status"], "refused")
        self.assertTrue(replay.exists())
        self.assertTrue(hardlink.exists())

    def test_pending_cleanup_retries_safely_on_reopen(self):
        # Intent: LEA-29 durable cleanup record with retry on reopen.
        lid, _ = self._import_audio("retry.wav", title="Retry")
        replay = self.library.audio(lid)
        with patch.object(Path, "unlink", side_effect=PermissionError("busy")):
            res = self.library.delete_lecture(
                lid, expected_course="HIST 204", expected_title="Retry", expected_day="2026-10-14", expected_sample=False
            )
        self.assertEqual(res["status"], "deleted")
        self.assertEqual(res["cleanup_status"], "pending")
        self.assertTrue(replay.exists())

        reopened = Library(self.library.directory)
        self.assertFalse(replay.exists())
        with reopened.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pending_audio_cleanup").fetchone()[0], 0)

    def test_rollback_leaves_class_notes_fts_and_replay_intact(self):
        # Intent: LEA-29 atomic rollback on database failure.
        lid, _ = self._import_audio("rollback.wav", title="Rollback")
        replay = self.library.audio(lid)
        self._seed_notes_and_map(lid)
        with self.library.connect() as db:
            db.execute(
                "CREATE TRIGGER fail_del BEFORE DELETE ON lectures BEGIN "
                "SELECT RAISE(ABORT, 'simulated failure'); END"
            )
        with self.assertRaises(sqlite3.IntegrityError):
            self.library.delete_lecture(
                lid, expected_course="HIST 204", expected_title="Rollback", expected_day="2026-10-14", expected_sample=False
            )
        self.assertIsNotNone(self.library.get_lecture(lid))
        self.assertIsNotNone(self.library.study_notes(lid))
        self.assertIsNotNone(self.library.concept_map(lid))
        self.assertTrue(replay.exists())
        with self.library.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM pending_audio_cleanup").fetchone()[0], 0)
        self._fts_integrity_ok()

    def test_stale_repeated_and_invalid_requests_are_rejected(self):
        # Intent: LEA-29 stale/repeated/invalid request rejection.
        lid = self._import_txt("Guard.txt", "Guarded content.", course="PHY 101", day="2026-10-05")
        self.assertEqual(
            self.library.delete_lecture(
                lid, expected_course="PHY 102", expected_title="Guard", expected_day="2026-10-05", expected_sample=False
            )["status"],
            "stale",
        )
        self.assertIsNotNone(self.library.get_lecture(lid))
        self.assertEqual(
            self.library.delete_lecture(
                lid, expected_course="PHY 101", expected_title="Guard", expected_day="2026-10-05", expected_sample=False
            )["status"],
            "deleted",
        )
        self.assertEqual(
            self.library.delete_lecture(
                lid, expected_course="PHY 101", expected_title="Guard", expected_day="2026-10-05", expected_sample=False
            )["status"],
            "not_found",
        )
        for bad in (0, -5, True, "1", None):
            with self.assertRaises(ValueError):
                self.library.delete_lecture(bad)

    def test_foreign_keys_block_dependent_writes_after_deletion(self):
        # Intent: LEA-29 prevent reviving deleted study work.
        lid = self._import_txt("FK.txt", "Foreign key test.", course="MATH 101", day="2026-10-05")
        self.library.delete_lecture(lid, expected_course="MATH 101", expected_title="FK", expected_day="2026-10-05", expected_sample=False)
        with self.assertRaises(sqlite3.IntegrityError):
            self._seed_notes_and_map(lid)

    def test_existing_database_migration_installs_trigger_and_backfills(self):
        # Intent: LEA-29 existing database migration.
        old_dir = self.root / "legacy"
        old_dir.mkdir()
        db_path = old_dir / "library.sqlite3"
        with sqlite3.connect(db_path) as db:
            db.executescript("""
                CREATE TABLE lectures (
                    id INTEGER PRIMARY KEY, course TEXT NOT NULL, title TEXT NOT NULL,
                    day TEXT NOT NULL, seconds REAL, audio TEXT UNIQUE, sample INTEGER NOT NULL
                );
                CREATE TABLE passages (
                    id INTEGER PRIMARY KEY, lecture INTEGER NOT NULL REFERENCES lectures,
                    start REAL, end REAL, text TEXT NOT NULL, tag TEXT NOT NULL, label TEXT NOT NULL
                );
                CREATE VIRTUAL TABLE words USING fts5(text, tag, content=passages);
                CREATE TRIGGER index_passage AFTER INSERT ON passages BEGIN
                    INSERT INTO words(rowid, text, tag) VALUES(new.id, new.text, new.tag);
                END;
                CREATE TABLE concept_maps (
                    lecture INTEGER PRIMARY KEY REFERENCES lectures,
                    provider TEXT NOT NULL, model TEXT NOT NULL, consent_sha256 TEXT NOT NULL,
                    created_at TEXT NOT NULL, nodes_json TEXT NOT NULL,
                    verified_count INTEGER NOT NULL, flagged_count INTEGER NOT NULL
                );
                CREATE TABLE study_notes (
                    lecture INTEGER PRIMARY KEY REFERENCES lectures,
                    version INTEGER NOT NULL, mode TEXT NOT NULL, provider TEXT NOT NULL,
                    model TEXT NOT NULL, consent_sha256 TEXT NOT NULL, created_at TEXT NOT NULL,
                    document_json TEXT NOT NULL, coverage_json TEXT NOT NULL, checklist_state_json TEXT NOT NULL
                );
            """)
            sample = json.loads((SAMPLES / "history.json").read_text())
            db.execute(
                "INSERT INTO lectures(id, course, title, day, seconds, audio, sample) VALUES(?,?,?,?,?,?,?)",
                (1, sample["course"], sample["title"], sample["date"], 10.0, "history.wav", 1),
            )
            db.execute(
                "INSERT INTO passages(id, lecture, start, end, text, tag, label) VALUES(?,?,?,?,?,?,?)",
                (1, 1, 0.0, 2.0, "Legacy freight passage.", "", "Legacy"),
            )
        migrated = Library(old_dir)
        self.assertIn(sample["course"], migrated.known_courses())
        res = migrated.delete_lecture(
            1,
            expected_course=sample["course"],
            expected_title=sample["title"],
            expected_day=sample["date"],
            expected_sample=True,
        )
        self.assertEqual(res["status"], "deleted")
        reopened = Library(old_dir)
        titles = [c["title"] for c in reopened.catalog()]
        self.assertNotIn(sample["title"], titles)
        self._fts_integrity_ok(reopened)

    def test_server_audio_returns_404_when_file_vanishes_between_lookup_and_open(self):
        # Intent: LEA-29 audio disappearance handling.
        lid, _ = self._import_audio("vanish.wav", title="Vanish")
        replay = self.library.audio(lid)
        with serve(self.library) as url:
            opener = build_opener(ProxyHandler({}))
            replay.unlink()
            with self.assertRaises(HTTPError) as ctx:
                opener.open(Request(f"{url}audio/{lid}"))
            ctx.exception.close()
            self.assertEqual(ctx.exception.code, 404)

    def test_desktop_bridge_blocks_delete_during_active_operations(self):
        # Intent: LEA-29 active operation guards in both directions.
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

        payload = {
            "lecture": 1,
            "course": "HIST 204",
            "title": "Sample",
            "day": "2026-10-09",
            "sample": True,
            "request_id": "req-1",
        }
        for flag in ("job", "map_busy", "notes_busy", "delete_busy"):
            with self.subTest(busy_flag=flag):
                events.clear()
                setattr(desktop, flag, object() if flag == "job" else True)
                desktop._handle_delete_lecture(payload)
                setattr(desktop, flag, None if flag == "job" else False)
                self.assertEqual(events[0][0], "delete_error")
                self.assertEqual(events[0][2]["status"], "busy")
                self.assertIn(1, desktop.approved_packs)

        # Invalid request_id rejected.
        events.clear()
        desktop._handle_delete_lecture({**payload, "request_id": ""})
        self.assertEqual(events[0][2]["status"], "invalid")


if __name__ == "__main__":
    unittest.main()
