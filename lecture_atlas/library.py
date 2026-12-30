import json
import os
import re
import sqlite3
import stat
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from uuid import uuid4

from . import DATA_FORMAT
from .asr import TranscriptionHook
from .intake import AUDIO, TRANSCRIPTS, decode_audio, duration, encode_replay, read_transcript
from .models import Passage, annotate
from .photos import MAX_PHOTOS_PER_LECTURE, is_safe_photo_id, is_safe_photo_name, save_normalized_jpeg
from .youtube import join, remove_leftover_downloads

SAMPLES = Path(__file__).parent / "samples"
REPLAY_NAME_RE = re.compile(r"^[0-9a-f]{32}\.(?:wav|opus)$")
MAX_TITLE_UTF16 = 240
MAX_COURSE_UTF16 = 80  # Import's maxlength on the course field.

SCHEMA = """
CREATE TABLE IF NOT EXISTS lectures (
    id INTEGER PRIMARY KEY, course TEXT NOT NULL, title TEXT NOT NULL,
    day TEXT NOT NULL, seconds REAL, audio TEXT UNIQUE, sample INTEGER NOT NULL,
    sample_key TEXT
);
CREATE TABLE IF NOT EXISTS passages (
    id INTEGER PRIMARY KEY, lecture INTEGER NOT NULL REFERENCES lectures,
    start REAL, end REAL, text TEXT NOT NULL, tag TEXT NOT NULL, label TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS class_order ON passages(lecture, id);
CREATE VIRTUAL TABLE IF NOT EXISTS words USING fts5(text, tag, content=passages);
CREATE TRIGGER IF NOT EXISTS index_passage AFTER INSERT ON passages BEGIN
    INSERT INTO words(rowid, text, tag) VALUES(new.id, new.text, new.tag);
END;
CREATE TRIGGER IF NOT EXISTS unindex_passage AFTER DELETE ON passages BEGIN
    INSERT INTO words(words, rowid, text, tag) VALUES('delete', old.id, old.text, old.tag);
END;
CREATE TABLE IF NOT EXISTS concept_maps (
    lecture INTEGER PRIMARY KEY REFERENCES lectures,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    consent_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    nodes_json TEXT NOT NULL,
    verified_count INTEGER NOT NULL,
    flagged_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS study_notes (
    lecture INTEGER PRIMARY KEY REFERENCES lectures,
    version INTEGER NOT NULL,
    mode TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    consent_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    document_json TEXT NOT NULL,
    coverage_json TEXT NOT NULL,
    checklist_state_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS library_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS known_courses (
    name TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS excluded_samples (
    sample_key TEXT PRIMARY KEY,
    removed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_audio_cleanup (
    id INTEGER PRIMARY KEY,
    audio_name TEXT NOT NULL UNIQUE,
    lecture_id INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS photos (
    id TEXT PRIMARY KEY,
    lecture INTEGER NOT NULL REFERENCES lectures,
    filename TEXT NOT NULL UNIQUE,
    sha256 TEXT NOT NULL,
    position INTEGER NOT NULL,
    added_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS photos_lecture_order ON photos(lecture, position, id);
CREATE TABLE IF NOT EXISTS youtube_videos (
    lecture INTEGER PRIMARY KEY REFERENCES lectures,
    video TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS pending_photo_cleanup (
    id INTEGER PRIMARY KEY,
    filename TEXT NOT NULL UNIQUE,
    lecture_id INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
"""


class AlreadyInLibrary(ValueError):
    def __init__(self, lecture: int):
        super().__init__("This video is already in your library.")
        self.lecture = lecture


def _details(course: str, title: str, day: str) -> tuple[str, str, str]:
    course, title = course.strip(), title.strip()
    if not course or not title:
        raise ValueError("Enter a course and lecture title.")
    return course, title, date.fromisoformat(day).isoformat()


class Library:
    def __init__(self, directory: Path):
        self.directory = directory
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.connect() as db:
            self._refuse_newer_format(db)
            db.executescript(SCHEMA)
            # Format 1 until an import keeps an Opus copy; see DATA_FORMAT.
            db.execute("INSERT OR IGNORE INTO library_meta(key, value) VALUES('data_format', '1')")
            cols = {r["name"] for r in db.execute("PRAGMA table_info(lectures)")}
            if "sample_key" not in cols:
                db.execute("ALTER TABLE lectures ADD COLUMN sample_key TEXT")
            db.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS lectures_sample_key "
                "ON lectures(sample_key) WHERE sample_key IS NOT NULL"
            )
            sample_keys_by_audio = {
                path.with_suffix(".wav").name: path.stem for path in sorted(SAMPLES.glob("*.json"))
            }
            for row in db.execute(
                "SELECT id, audio FROM lectures WHERE sample = 1 AND (sample_key IS NULL OR sample_key = '')"
            ).fetchall():
                inferred = sample_keys_by_audio.get(row["audio"] or "")
                if inferred:
                    db.execute("UPDATE lectures SET sample_key = ? WHERE id = ?", (inferred, row["id"]))
            # Seed known courses and high-water mark from existing rows.
            db.execute(
                "INSERT OR IGNORE INTO known_courses(name) "
                "SELECT DISTINCT course FROM lectures WHERE TRIM(course) != ''"
            )
            current_max = db.execute("SELECT COALESCE(MAX(id), 0) FROM lectures").fetchone()[0]
            stored_row = db.execute(
                "SELECT value FROM library_meta WHERE key = 'max_lecture_id'"
            ).fetchone()
            stored_max = int(stored_row["value"]) if stored_row else 0
            high_water = max(int(current_max), stored_max)
            db.execute(
                "INSERT INTO library_meta(key, value) VALUES('max_lecture_id', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(high_water),),
            )
            excluded = {
                r["sample_key"]
                for r in db.execute("SELECT sample_key FROM excluded_samples").fetchall()
            }
            for path in sorted(SAMPLES.glob("*.json")):
                sample_key = path.stem
                if sample_key in excluded:
                    continue
                sample = json.loads(path.read_text())
                rows = [Passage(**row) for row in sample["passages"]]
                self._insert(
                    db,
                    sample["course"],
                    sample["title"],
                    sample["date"],
                    rows,
                    path.with_suffix(".wav"),
                    duration(path.with_suffix(".wav")),
                    sample=True,
                    sample_key=sample_key,
                )
        self.retry_pending_cleanups()
        remove_leftover_downloads(directory)

    @staticmethod
    def _refuse_newer_format(db):
        has_meta = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='library_meta'"
        ).fetchone()
        row = has_meta and db.execute(
            "SELECT value FROM library_meta WHERE key = 'data_format'"
        ).fetchone()
        # A library from before the format was recorded is format 1.
        if row and int(row["value"]) > DATA_FORMAT:
            raise ValueError(
                "This library was written by a newer Lecture Atlas. Update the app; "
                "opening it with this version could lose data."
            )

    @contextmanager
    def connect(self):
        # HTTP readers and the transcription worker must not share a connection.
        with closing(sqlite3.connect(self.directory / "library.sqlite3")) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA busy_timeout = 5000")
            yield db

    @contextmanager
    def _write_transaction(self):
        # Explicit BEGIN IMMEDIATE serializes concurrent desktop instances before reading target state.
        db = sqlite3.connect(self.directory / "library.sqlite3", isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA busy_timeout = 5000")
        try:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.execute("COMMIT")
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
        finally:
            db.close()

    def import_file(
        self,
        path: Path,
        course: str,
        title: str,
        day: str,
        speech: TranscriptionHook,
        *,
        run=subprocess.run,
        before_save=lambda: None,
        video: str | None = None,
        keep_replay: bool = True,
    ) -> int:
        """`video` is the YouTube ID these words belong to; `keep_replay` False keeps only the words."""
        course, title, day = _details(course, title, day)
        if not path.is_file():
            raise ValueError("Choose a local file.")
        extension = path.suffix.lower()
        if extension in TRANSCRIPTS:
            passages = read_transcript(path)
            if video:
                if extension == ".txt":
                    raise ValueError("Choose an SRT or VTT file, which has times.")
                passages = join(passages)
            with self._write_transaction() as db:
                return self._save(db, video, course, title, day, passages)
        if extension not in AUDIO:
            raise ValueError("Choose a WAV, MP3, M4A, SRT, VTT or TXT file.")

        speech.check_ready()
        target = self.directory / f"{uuid4().hex}.wav"
        try:
            decode_audio(path, target, run)
            # The replay copy is made while the model listens. Leaving this block waits for the
            # encoder, so the cleanup below never removes files it is still writing.
            with ThreadPoolExecutor(1) as beside:
                encoding = beside.submit(encode_replay, target, run) if keep_replay else None
                passages = speech.transcribe(target)
                seconds = duration(target)
                replay = encoding.result() if encoding else target
            before_save()
            with self._write_transaction() as db:
                lecture = self._save(db, video, course, title, day, passages,
                                     replay if keep_replay else None, seconds if keep_replay else None)
                if replay != target:
                    # Opus replay copies require format 2; format 3 is reserved for libraries holding photos.
                    db.execute(
                        "UPDATE library_meta SET value = CAST(MAX(CAST(value AS INTEGER), 2) AS TEXT) "
                        "WHERE key = 'data_format'"
                    )
        except Exception:
            target.unlink(missing_ok=True)
            target.with_suffix(".opus").unlink(missing_ok=True)
            raise
        # Only after the lecture is committed: until then the WAV is the only finished copy.
        if replay != target or not keep_replay:
            target.unlink()
        return lecture

    def import_passages(self, passages: list[Passage], course: str, title: str, day: str, *,
                        video: str, before_save=lambda: None) -> int:
        course, title, day = _details(course, title, day)
        before_save()
        with self._write_transaction() as db:
            return self._save(db, video, course, title, day, passages)

    def youtube_lecture(self, video: str) -> int | None:
        with self.connect() as db:
            row = db.execute("SELECT lecture FROM youtube_videos WHERE video=?", (video,)).fetchone()
        return row["lecture"] if row else None

    def _save(self, db, video, course, title, day, passages, audio=None, seconds=None) -> int:
        """Inside a write transaction, so two imports of one video cannot both be saved."""
        if video and (row := db.execute("SELECT lecture FROM youtube_videos WHERE video=?", (video,)).fetchone()):
            raise AlreadyInLibrary(row["lecture"])
        lecture = self._insert(db, course, title, day, passages, audio, seconds)
        if video:
            db.execute("INSERT INTO youtube_videos(lecture, video) VALUES(?,?)", (lecture, video))
            db.execute(
                "UPDATE library_meta SET value = CAST(MAX(CAST(value AS INTEGER), 4) AS TEXT) "
                "WHERE key = 'data_format'"
            )
        return lecture

    @staticmethod
    def _next_lecture_id(db) -> int:
        # Non-reused lecture IDs across deletions and restarts prevent stale requests hitting replacements.
        table_max = db.execute("SELECT COALESCE(MAX(id), 0) FROM lectures").fetchone()[0]
        row = db.execute("SELECT value FROM library_meta WHERE key = 'max_lecture_id'").fetchone()
        stored_max = int(row["value"]) if row else 0
        next_id = max(int(table_max), stored_max) + 1
        return next_id

    @staticmethod
    def _insert(db, course, title, day, passages, audio=None, seconds=None, sample=False, sample_key=None):
        if not passages:
            raise ValueError("No passages to import.")
        has_meta = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='library_meta'"
        ).fetchone()
        has_sample_key = any(r[1] == "sample_key" for r in db.execute("PRAGMA table_info(lectures)"))
        if has_meta:
            lecture_id = Library._next_lecture_id(db)
            if has_sample_key:
                cursor = db.execute(
                    """
                    INSERT INTO lectures(id, course, title, day, seconds, audio, sample, sample_key)
                    VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(audio) DO NOTHING
                """,
                    (lecture_id, course, title, day, seconds, audio.name if audio else None, sample, sample_key),
                )
            else:
                cursor = db.execute(
                    """
                    INSERT INTO lectures(id, course, title, day, seconds, audio, sample)
                    VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(audio) DO NOTHING
                """,
                    (lecture_id, course, title, day, seconds, audio.name if audio else None, sample),
                )
            if not cursor.rowcount:
                return
            lecture = lecture_id
            db.execute(
                "INSERT INTO library_meta(key, value) VALUES('max_lecture_id', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(lecture_id),),
            )
            if course.strip():
                db.execute("INSERT OR IGNORE INTO known_courses(name) VALUES(?)", (course,))
        else:
            cursor = db.execute(
                """
                INSERT INTO lectures(course, title, day, seconds, audio, sample) VALUES(?,?,?,?,?,?)
                ON CONFLICT(audio) DO NOTHING
            """,
                (course, title, day, seconds, audio.name if audio else None, sample),
            )
            if not cursor.rowcount:
                return
            lecture = cursor.lastrowid
        for raw in sorted(passages, key=lambda p: p.start or 0):
            p = annotate(raw)
            if audio and (p.start is None or not 0 <= p.start < seconds):
                raise ValueError("A speech timestamp falls outside the audio.")
            db.execute(
                """INSERT INTO passages(lecture,start,end,text,tag,label)
                          VALUES(?,?,?,?,?,?)""",
                (lecture, p.start, min(seconds, p.end) if audio else p.end, p.text, p.tag, p.label),
            )
        return lecture

    def last_read(self) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT value FROM library_meta WHERE key = 'last_read'").fetchone()
        return json.loads(row["value"]) if row else None

    def save_last_read(self, lecture: int, position: int):
        with self.connect() as db:
            db.execute(
                "INSERT INTO library_meta(key, value) VALUES('last_read', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps({"lecture": lecture, "position": position}),),
            )

    def known_courses(self) -> list[str]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT name FROM known_courses "
                "UNION SELECT DISTINCT course FROM lectures WHERE TRIM(course) != '' "
                "ORDER BY name COLLATE NOCASE"
            ).fetchall()
            return [r[0] for r in rows]

    @staticmethod
    def is_safe_replay_name(audio_name: str | None) -> bool:
        return isinstance(audio_name, str) and bool(REPLAY_NAME_RE.fullmatch(audio_name))

    def _validate_and_unlink_replay(self, audio_name: str) -> tuple[str, str | None]:
        """Validate ownership, regular file type, single link and location before unlinking."""
        if not self.is_safe_replay_name(audio_name):
            return "refused", "Refused to delete an unsafe replay filename."
        with self.connect() as db:
            ref = db.execute("SELECT 1 FROM lectures WHERE audio = ?", (audio_name,)).fetchone()
        if ref is not None:
            return "refused", "Replay file is still referenced by another class."
        try:
            lib_dir = self.directory.resolve(strict=True)
        except OSError as error:
            return "pending", f"Could not access the library directory: {error}"
        target = lib_dir / audio_name
        if target.parent != lib_dir:
            return "refused", "Refused to delete a file outside the library directory."
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            return "absent", None
        except OSError as error:
            return "pending", f"Could not inspect the local replay copy: {error}"
        if not stat.S_ISREG(st.st_mode):
            return "refused", "Refused to delete a non-regular file or symbolic link."
        if st.st_nlink != 1:
            return "refused", "Refused to delete a linked replay file."
        try:
            target.unlink()
        except FileNotFoundError:
            return "absent", None
        except OSError as error:
            return "pending", f"Could not remove the local replay copy: {error}"
        return "deleted", None

    def _clear_cleanup_record(self, audio_name: str) -> None:
        with self._write_transaction() as db:
            db.execute("DELETE FROM pending_audio_cleanup WHERE audio_name = ?", (audio_name,))

    def _validate_and_unlink_photo(self, filename: str) -> tuple[str, str | None]:
        """Validate ownership, regular file type, single link and location before unlinking a photo copy."""
        if not is_safe_photo_name(filename):
            return "refused", "Refused to delete an unsafe photo filename."
        with self.connect() as db:
            ref = db.execute("SELECT 1 FROM photos WHERE filename = ?", (filename,)).fetchone()
        if ref is not None:
            return "refused", "Photo file is still referenced by another class."
        try:
            lib_dir = self.directory.resolve(strict=True)
        except OSError as error:
            return "pending", f"Could not access the library directory: {error}"
        target = lib_dir / filename
        if target.parent != lib_dir:
            return "refused", "Refused to delete a file outside the library directory."
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            return "absent", None
        except OSError as error:
            return "pending", f"Could not inspect the local photo copy: {error}"
        if not stat.S_ISREG(st.st_mode):
            return "refused", "Refused to delete a non-regular file or symbolic link."
        if st.st_nlink != 1:
            return "refused", "Refused to delete a linked photo file."
        try:
            target.unlink()
        except FileNotFoundError:
            return "absent", None
        except OSError as error:
            return "pending", f"Could not remove the local photo copy: {error}"
        return "deleted", None

    def _clear_photo_cleanup_record(self, filename: str) -> None:
        with self._write_transaction() as db:
            db.execute("DELETE FROM pending_photo_cleanup WHERE filename = ?", (filename,))

    def retry_pending_cleanups(self) -> dict:
        with self.connect() as db:
            pending_rows = [
                r["audio_name"]
                for r in db.execute(
                    "SELECT audio_name FROM pending_audio_cleanup ORDER BY id"
                ).fetchall()
            ]
            pending_photos = [
                r["filename"]
                for r in db.execute(
                    "SELECT filename FROM pending_photo_cleanup ORDER BY id"
                ).fetchall()
            ]
        summary = {"cleaned": [], "pending": [], "refused": []}
        for audio_name in pending_rows:
            status, _ = self._validate_and_unlink_replay(audio_name)
            if status in ("deleted", "absent"):
                self._clear_cleanup_record(audio_name)
                summary["cleaned"].append(audio_name)
            elif status == "refused":
                summary["refused"].append(audio_name)
            else:
                summary["pending"].append(audio_name)
        for filename in pending_photos:
            status, _ = self._validate_and_unlink_photo(filename)
            if status in ("deleted", "absent"):
                self._clear_photo_cleanup_record(filename)
                summary["cleaned"].append(filename)
            elif status == "refused":
                summary["refused"].append(filename)
            else:
                summary["pending"].append(filename)
        return summary

    def delete_lecture(
        self,
        lecture_id: int,
        *,
        expected_course: str | None = None,
        expected_title: str | None = None,
        expected_day: str | None = None,
        expected_sample: bool | None = None,
    ) -> dict:
        if isinstance(lecture_id, bool) or not isinstance(lecture_id, int) or lecture_id <= 0:
            raise ValueError("Invalid class identifier.")

        audio_to_clean: str | None = None
        photos_to_clean: list[str] = []
        cleanup_status = "none"
        cleanup_error: str | None = None
        now = datetime.now(timezone.utc).isoformat()

        with self._write_transaction() as db:
            row = db.execute(
                "SELECT id, course, title, day, seconds, audio, sample, sample_key "
                "FROM lectures WHERE id = ?",
                (lecture_id,),
            ).fetchone()
            if row is None:
                return {"status": "not_found", "lecture_id": lecture_id}
            if (
                (expected_course is not None and row["course"] != expected_course)
                or (expected_title is not None and row["title"] != expected_title)
                or (expected_day is not None and row["day"] != expected_day)
                or (expected_sample is not None and bool(row["sample"]) != bool(expected_sample))
            ):
                return {"status": "stale", "lecture_id": lecture_id}

            is_sample = bool(row["sample"])
            audio_name = row["audio"]
            course = row["course"]
            title = row["title"]
            day = row["day"]

            # Keep exact course name available for future Import suggestions even when last class is deleted.
            if course.strip():
                db.execute("INSERT OR IGNORE INTO known_courses(name) VALUES(?)", (course,))

            # class_scope=all: exclude deleted bundled sample by stable key so next launch will not recreate it.
            if is_sample:
                sample_key = row["sample_key"]
                if not sample_key and audio_name:
                    sample_key = Path(audio_name).stem
                if sample_key:
                    db.execute(
                        "INSERT OR IGNORE INTO excluded_samples(sample_key, removed_at) VALUES(?, ?)",
                        (sample_key, now),
                    )
            elif audio_name:
                other_ref = db.execute(
                    "SELECT 1 FROM lectures WHERE audio = ? AND id != ?",
                    (audio_name, lecture_id),
                ).fetchone()
                if other_ref is not None:
                    cleanup_status = "refused"
                    cleanup_error = "Replay file is referenced by another class; file kept."
                elif not self.is_safe_replay_name(audio_name):
                    cleanup_status = "refused"
                    cleanup_error = "Replay file did not pass ownership checks; file kept."
                else:
                    db.execute(
                        "INSERT OR IGNORE INTO pending_audio_cleanup(audio_name, lecture_id, created_at) "
                        "VALUES(?, ?, ?)",
                        (audio_name, lecture_id, now),
                    )
                    audio_to_clean = audio_name

            photo_rows = db.execute(
                "SELECT filename FROM photos WHERE lecture = ? ORDER BY position, id",
                (lecture_id,),
            ).fetchall()
            for prow in photo_rows:
                filename = prow["filename"]
                other_photo_ref = db.execute(
                    "SELECT 1 FROM photos WHERE filename = ? AND lecture != ?",
                    (filename, lecture_id),
                ).fetchone()
                if other_photo_ref is not None:
                    cleanup_status = "refused"
                    cleanup_error = cleanup_error or "A photo file is referenced by another class; file kept."
                elif not is_safe_photo_name(filename):
                    cleanup_status = "refused"
                    cleanup_error = cleanup_error or "A photo file did not pass ownership checks; file kept."
                else:
                    db.execute(
                        "INSERT OR IGNORE INTO pending_photo_cleanup(filename, lecture_id, created_at) "
                        "VALUES(?, ?, ?)",
                        (filename, lecture_id, now),
                    )
                    photos_to_clean.append(filename)

            db.execute("DELETE FROM photos WHERE lecture = ?", (lecture_id,))
            db.execute("DELETE FROM study_notes WHERE lecture = ?", (lecture_id,))
            db.execute("DELETE FROM concept_maps WHERE lecture = ?", (lecture_id,))
            db.execute("DELETE FROM passages WHERE lecture = ?", (lecture_id,))
            db.execute("DELETE FROM youtube_videos WHERE lecture = ?", (lecture_id,))
            db.execute("DELETE FROM lectures WHERE id = ?", (lecture_id,))

        if audio_to_clean is not None:
            cleanup_status, cleanup_error = self._validate_and_unlink_replay(audio_to_clean)
            if cleanup_status in ("deleted", "absent"):
                self._clear_cleanup_record(audio_to_clean)

        photo_cleanup_status = "none"
        photo_cleanup_error: str | None = None
        for filename in photos_to_clean:
            status, error = self._validate_and_unlink_photo(filename)
            if status in ("deleted", "absent"):
                self._clear_photo_cleanup_record(filename)
                if photo_cleanup_status == "none":
                    photo_cleanup_status = status
            elif status == "refused":
                photo_cleanup_status = "refused"
                photo_cleanup_error = photo_cleanup_error or error
            elif status == "pending" and photo_cleanup_status != "refused":
                photo_cleanup_status = "pending"
                photo_cleanup_error = photo_cleanup_error or error

        if photo_cleanup_status == "refused" and cleanup_status != "refused":
            cleanup_status = "refused"
            cleanup_error = photo_cleanup_error or cleanup_error
        elif photo_cleanup_status == "pending" and cleanup_status not in ("refused", "pending"):
            cleanup_status = "pending"
            cleanup_error = photo_cleanup_error or cleanup_error
        elif cleanup_status == "none" and photo_cleanup_status != "none":
            cleanup_status = photo_cleanup_status

        return {
            "status": "deleted",
            "lecture_id": lecture_id,
            "course": course,
            "title": title,
            "day": day,
            "sample": is_sample,
            "had_audio": bool(audio_name),
            "had_photos": bool(photo_rows),
            "cleanup_status": cleanup_status,
            "cleanup_error": cleanup_error,
        }

    @staticmethod
    def validate_title(raw_title) -> str:
        """Validate a single-line class title against Import's 240 UTF-16 code unit limit."""
        if not isinstance(raw_title, str):
            raise ValueError("Enter a class title.")
        if "\r" in raw_title or "\n" in raw_title:
            raise ValueError("Class title must be a single line.")
        trimmed = raw_title.strip()
        if not trimmed:
            raise ValueError("Enter a class title.")
        # Match HTML maxlength's UTF-16 code unit counting (supplementary characters count as 2).
        if len(trimmed.encode("utf-16-le")) // 2 > MAX_TITLE_UTF16:
            raise ValueError(f"Class title must be {MAX_TITLE_UTF16} characters or fewer.")
        return trimmed

    @staticmethod
    def validate_course(raw_course) -> str:
        """Validate a single-line course name against Import's 80 UTF-16 code unit limit."""
        if not isinstance(raw_course, str) or not raw_course.strip():
            raise ValueError("Enter a course name.")
        if "\r" in raw_course or "\n" in raw_course:
            raise ValueError("Course name must be a single line.")
        trimmed = raw_course.strip()
        if len(trimmed.encode("utf-16-le")) // 2 > MAX_COURSE_UTF16:
            raise ValueError(f"Course name must be {MAX_COURSE_UTF16} characters or fewer.")
        return trimmed

    def rename_lecture(
        self,
        lecture_id: int,
        new_title: str,
        *,
        new_course: str | None = None,
        expected_course: str | None = None,
        expected_title: str | None = None,
        expected_day: str | None = None,
        expected_sample: bool | None = None,
    ) -> dict:
        if isinstance(lecture_id, bool) or not isinstance(lecture_id, int) or lecture_id <= 0:
            raise ValueError("Invalid class identifier.")
        trimmed = self.validate_title(new_title)
        if new_course is not None:
            new_course = self.validate_course(new_course)

        with self._write_transaction() as db:
            row = db.execute(
                "SELECT id, course, title, day, seconds, audio, sample "
                "FROM lectures WHERE id = ?",
                (lecture_id,),
            ).fetchone()
            if row is None:
                return {"status": "not_found", "lecture_id": lecture_id}
            if (
                (expected_course is not None and row["course"] != expected_course)
                or (expected_title is not None and row["title"] != expected_title)
                or (expected_day is not None and row["day"] != expected_day)
                or (expected_sample is not None and bool(row["sample"]) != bool(expected_sample))
            ):
                return {"status": "stale", "lecture_id": lecture_id}
            course = row["course"] if new_course is None else new_course
            if row["title"] == trimmed and row["course"] == course:
                return {
                    "status": "unchanged",
                    "lecture_id": lecture_id,
                    "course": row["course"],
                    "title": row["title"],
                    "day": row["day"],
                    "sample": bool(row["sample"]),
                }
            db.execute(
                "UPDATE lectures SET title = ?, course = ? WHERE id = ?",
                (trimmed, course, lecture_id),
            )
            # Keeps the name in Import's suggestions after its last lecture is deleted or moved.
            db.execute("INSERT OR IGNORE INTO known_courses(name) VALUES(?)", (course,))
            return {
                "status": "renamed",
                "lecture_id": lecture_id,
                "course": course,
                "old_title": row["title"],
                "title": trimmed,
                "day": row["day"],
                "sample": bool(row["sample"]),
            }

    def get_lecture(self, lecture: int) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT id, course, title, day, seconds, sample FROM lectures WHERE id=?",
                (lecture,),
            ).fetchone()
            return dict(row) if row else None

    def save_concept_map(
        self,
        lecture: int,
        *,
        provider: str,
        model: str,
        consent_sha256: str,
        data: dict,
    ) -> dict:
        from datetime import datetime, timezone

        created_at = datetime.now(timezone.utc).isoformat()
        nodes_json = json.dumps(data["nodes"], allow_nan=False)
        with self.connect() as db:
            db.execute(
                """
                INSERT INTO concept_maps(
                    lecture, provider, model, consent_sha256, created_at,
                    nodes_json, verified_count, flagged_count
                ) VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(lecture) DO UPDATE SET
                    provider=excluded.provider,
                    model=excluded.model,
                    consent_sha256=excluded.consent_sha256,
                    created_at=excluded.created_at,
                    nodes_json=excluded.nodes_json,
                    verified_count=excluded.verified_count,
                    flagged_count=excluded.flagged_count
                """,
                (
                    lecture,
                    provider,
                    model,
                    consent_sha256,
                    created_at,
                    nodes_json,
                    int(data["verified_count"]),
                    int(data["flagged_count"]),
                ),
            )
        return self.concept_map(lecture)

    def concept_map(self, lecture: int) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                """SELECT lecture, provider, model, consent_sha256, created_at,
                          nodes_json, verified_count, flagged_count
                   FROM concept_maps WHERE lecture=?""",
                (lecture,),
            ).fetchone()
        if not row:
            return None
        nodes = json.loads(row["nodes_json"])
        return {
            "lecture": row["lecture"],
            "provider": row["provider"],
            "model": row["model"],
            "consent_sha256": row["consent_sha256"],
            "created_at": row["created_at"],
            "nodes": nodes,
            "verified_count": row["verified_count"],
            "flagged_count": row["flagged_count"],
            "has_explanations": any(isinstance(n, dict) and bool(n.get("steps")) for n in nodes),
        }

    def save_study_notes(
        self,
        lecture: int,
        *,
        mode: str,
        provider: str,
        model: str,
        consent_sha256: str,
        document: dict,
        coverage: dict | None = None,
        map_data: dict | None = None,
    ) -> dict:
        from datetime import datetime, timezone

        created_at = datetime.now(timezone.utc).isoformat()
        doc_json = json.dumps(document, allow_nan=False)
        cov_json = json.dumps(coverage or {}, allow_nan=False)
        with self.connect() as db:
            prev = db.execute(
                "SELECT version FROM study_notes WHERE lecture=?",
                (lecture,),
            ).fetchone()
            next_version = (int(prev["version"]) + 1) if prev else 1
            # Save matching study notes version and concept map atomically in one transaction.
            db.execute(
                """
                INSERT INTO study_notes(
                    lecture, version, mode, provider, model, consent_sha256,
                    created_at, document_json, coverage_json, checklist_state_json
                ) VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(lecture) DO UPDATE SET
                    version=excluded.version,
                    mode=excluded.mode,
                    provider=excluded.provider,
                    model=excluded.model,
                    consent_sha256=excluded.consent_sha256,
                    created_at=excluded.created_at,
                    document_json=excluded.document_json,
                    coverage_json=excluded.coverage_json,
                    checklist_state_json='{}'
                """,
                (
                    lecture,
                    next_version,
                    mode,
                    provider,
                    model,
                    consent_sha256,
                    created_at,
                    doc_json,
                    cov_json,
                    "{}",
                ),
            )
            if map_data is not None:
                nodes_json = json.dumps(map_data["nodes"], allow_nan=False)
                db.execute(
                    """
                    INSERT INTO concept_maps(
                        lecture, provider, model, consent_sha256, created_at,
                        nodes_json, verified_count, flagged_count
                    ) VALUES(?,?,?,?,?,?,?,?)
                    ON CONFLICT(lecture) DO UPDATE SET
                        provider=excluded.provider,
                        model=excluded.model,
                        consent_sha256=excluded.consent_sha256,
                        created_at=excluded.created_at,
                        nodes_json=excluded.nodes_json,
                        verified_count=excluded.verified_count,
                        flagged_count=excluded.flagged_count
                    """,
                    (
                        lecture,
                        provider,
                        model,
                        consent_sha256,
                        created_at,
                        nodes_json,
                        int(map_data["verified_count"]),
                        int(map_data["flagged_count"]),
                    ),
                )
        return self.study_notes(lecture)

    def study_notes(self, lecture: int) -> dict | None:
        with self.connect() as db:
            row = db.execute(
                """SELECT lecture, version, mode, provider, model, consent_sha256,
                          created_at, document_json, coverage_json, checklist_state_json
                   FROM study_notes WHERE lecture=?""",
                (lecture,),
            ).fetchone()
        if not row:
            return None
        return {
            "lecture": row["lecture"],
            "version": int(row["version"]),
            "mode": row["mode"],
            "provider": row["provider"],
            "model": row["model"],
            "consent_sha256": row["consent_sha256"],
            "created_at": row["created_at"],
            "document": json.loads(row["document_json"]),
            "coverage": json.loads(row["coverage_json"]),
            "checklist_state": json.loads(row["checklist_state_json"]),
        }

    def set_checklist_tick(self, lecture: int, item_id: str, checked: bool) -> dict | None:
        if not item_id or not isinstance(item_id, str):
            raise ValueError("Invalid checklist item identifier.")
        with self.connect() as db:
            row = db.execute(
                "SELECT checklist_state_json FROM study_notes WHERE lecture=?",
                (lecture,),
            ).fetchone()
            if not row:
                raise ValueError("No study notes saved for this lecture.")
            state = json.loads(row["checklist_state_json"])
            if checked:
                state[item_id] = True
            else:
                state.pop(item_id, None)
            db.execute(
                "UPDATE study_notes SET checklist_state_json=? WHERE lecture=?",
                (json.dumps(state, allow_nan=False), lecture),
            )
        return self.study_notes(lecture)

    def catalog(self):
        with self.connect() as db:
            return [
                dict(r)
                for r in db.execute("""
                SELECT l.id, course, title, day, seconds, sample, count(*) AS passages,
                       sum(tag='Gap') AS gaps,
                       EXISTS(SELECT 1 FROM youtube_videos y WHERE y.lecture=l.id) AS youtube
                FROM lectures l JOIN passages p ON p.lecture=l.id
                GROUP BY l.id ORDER BY day, l.id""")
            ]

    def passages(self, lecture: int):
        with self.connect() as db:
            return [
                dict(r)
                for r in db.execute(
                    "SELECT * FROM passages WHERE lecture=? ORDER BY id", (lecture,)
                )
            ]

    def audio(self, lecture: int) -> Path | None:
        with self.connect() as db:
            row = db.execute("SELECT audio,sample FROM lectures WHERE id=?", (lecture,)).fetchone()
        if row and row["audio"]:
            return (SAMPLES if row["sample"] else self.directory) / row["audio"]

    def photos(self, lecture: int) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT id, lecture, position, added_at FROM photos WHERE lecture=? ORDER BY position, id",
                (lecture,),
            ).fetchall()
        return [dict(r) for r in rows]

    def selected_photos(self, lecture_id: int, photo_ids: list[str] | tuple[str, ...] | None) -> list[dict]:
        """Resolve ordered note photos belonging to a lecture, numbered by their place in the lecture."""
        if not photo_ids:
            return []
        ordered_ids: list[str] = []
        seen: set[str] = set()
        for raw in photo_ids:
            if not is_safe_photo_id(raw):
                raise ValueError("Invalid photo selection.")
            if raw not in seen:
                seen.add(raw)
                ordered_ids.append(raw)
        with self.connect() as db:
            rows = db.execute(
                "SELECT id, sha256 FROM photos WHERE lecture=? ORDER BY position, id",
                (lecture_id,),
            ).fetchall()
        by_id = {row["id"]: (idx, str(row["sha256"])) for idx, row in enumerate(rows, 1)}
        selected: list[dict] = []
        for photo_id in ordered_ids:
            entry = by_id.get(photo_id)
            if entry is None:
                raise ValueError("A chosen photo no longer belongs to this lecture. Review and approve again.")
            number, digest = entry
            target = self.photo_file(photo_id)
            if target is None:
                raise ValueError("A chosen photo file is missing. Remove it and add it again.")
            selected.append(
                {
                    "id": photo_id,
                    "number": number,
                    "sha256": digest,
                    "path": str(target),
                }
            )
        return selected

    def photo_file(self, photo_id: str) -> Path | None:
        if not is_safe_photo_id(photo_id):
            return None
        with self.connect() as db:
            row = db.execute("SELECT filename FROM photos WHERE id=?", (photo_id,)).fetchone()
        if not row or not is_safe_photo_name(row["filename"]):
            return None
        try:
            lib_dir = self.directory.resolve(strict=True)
        except OSError:
            return None
        target = lib_dir / row["filename"]
        if target.parent != lib_dir:
            return None
        try:
            st = os.lstat(target)
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return None
        return target

    def add_photos(self, lecture_id: int, paths: list[Path]) -> list[dict]:
        if isinstance(lecture_id, bool) or not isinstance(lecture_id, int) or lecture_id <= 0:
            raise ValueError("Invalid class identifier.")
        if not paths:
            return self.photos(lecture_id)
        with self.connect() as db:
            exists = db.execute("SELECT 1 FROM lectures WHERE id=?", (lecture_id,)).fetchone()
            if not exists:
                raise ValueError("This class no longer exists.")
            count = db.execute("SELECT COUNT(*) FROM photos WHERE lecture=?", (lecture_id,)).fetchone()[0]
        remaining = MAX_PHOTOS_PER_LECTURE - int(count)
        if len(paths) > remaining:
            if remaining <= 0:
                raise ValueError(f"This class already has the maximum of {MAX_PHOTOS_PER_LECTURE} photos.")
            noun = "photo" if remaining == 1 else "photos"
            raise ValueError(f"A class can hold up to {MAX_PHOTOS_PER_LECTURE} photos. You can add {remaining} more {noun}.")

        prepared: list[tuple[str, str, str, Path]] = []
        try:
            for source in paths:
                photo_id = uuid4().hex
                filename = f"{photo_id}.jpg"
                target = self.directory / filename
                digest = save_normalized_jpeg(Path(source), target)
                prepared.append((photo_id, filename, digest, target))

            now = datetime.now(timezone.utc).isoformat()
            with self._write_transaction() as db:
                exists = db.execute("SELECT 1 FROM lectures WHERE id=?", (lecture_id,)).fetchone()
                if not exists:
                    raise ValueError("This class no longer exists.")
                row = db.execute(
                    "SELECT COUNT(*) AS cnt, COALESCE(MAX(position), -1) AS max_pos FROM photos WHERE lecture=?",
                    (lecture_id,),
                ).fetchone()
                if int(row["cnt"]) + len(prepared) > MAX_PHOTOS_PER_LECTURE:
                    raise ValueError(f"A class can hold up to {MAX_PHOTOS_PER_LECTURE} photos.")
                position = int(row["max_pos"]) + 1
                for photo_id, filename, digest, _ in prepared:
                    db.execute(
                        "INSERT INTO photos(id, lecture, filename, sha256, position, added_at) VALUES(?,?,?,?,?,?)",
                        (photo_id, lecture_id, filename, digest, position, now),
                    )
                    position += 1
                # Record format 3 only once a library holds at least one note photo.
                db.execute(
                    "UPDATE library_meta SET value = CAST(MAX(CAST(value AS INTEGER), 3) AS TEXT) "
                    "WHERE key = 'data_format'"
                )
        except BaseException:
            for _, _, _, target in prepared:
                target.unlink(missing_ok=True)
            raise
        return self.photos(lecture_id)

    def delete_photo(self, lecture_id: int, photo_id: str) -> dict:
        if isinstance(lecture_id, bool) or not isinstance(lecture_id, int) or lecture_id <= 0:
            raise ValueError("Invalid class identifier.")
        if not is_safe_photo_id(photo_id):
            raise ValueError("Invalid photo identifier.")

        filename_to_clean: str | None = None
        cleanup_status = "none"
        cleanup_error: str | None = None
        now = datetime.now(timezone.utc).isoformat()

        with self._write_transaction() as db:
            row = db.execute(
                "SELECT id, filename FROM photos WHERE id=? AND lecture=?",
                (photo_id, lecture_id),
            ).fetchone()
            if row is None:
                return {"status": "not_found", "photo_id": photo_id, "lecture_id": lecture_id}
            filename = row["filename"]
            other_ref = db.execute(
                "SELECT 1 FROM photos WHERE filename=? AND id!=?",
                (filename, photo_id),
            ).fetchone()
            if other_ref is not None:
                cleanup_status = "refused"
                cleanup_error = "Photo file is referenced by another class; file kept."
            elif not is_safe_photo_name(filename):
                cleanup_status = "refused"
                cleanup_error = "Photo file did not pass ownership checks; file kept."
            else:
                db.execute(
                    "INSERT OR IGNORE INTO pending_photo_cleanup(filename, lecture_id, created_at) "
                    "VALUES(?, ?, ?)",
                    (filename, lecture_id, now),
                )
                filename_to_clean = filename
            db.execute("DELETE FROM photos WHERE id=? AND lecture=?", (photo_id, lecture_id))

        if filename_to_clean is not None:
            cleanup_status, cleanup_error = self._validate_and_unlink_photo(filename_to_clean)
            if cleanup_status in ("deleted", "absent"):
                self._clear_photo_cleanup_record(filename_to_clean)

        return {
            "status": "deleted",
            "photo_id": photo_id,
            "lecture_id": lecture_id,
            "cleanup_status": cleanup_status,
            "cleanup_error": cleanup_error,
        }

    def search(self, query: str):
        # (word or quoted text, may be partial). Every term is quoted, so input never acts as an FTS operator;
        # terms without a letter or digit are dropped, because an empty FTS phrase matches nothing.
        terms = []
        for found in re.finditer(r'"([^"]*)("?)|[^\s"]+', query):
            quoted = found[1] is not None
            text = found[1] if quoted else found[0]
            if any(c.isalnum() for c in text):
                # Only what is still being typed is partial: the last word, or an unclosed quote.
                typing = found.end() == len(query.rstrip()) and not found[2]
                terms.append((text, "*" if typing else ""))
        if not terms:
            return []
        every = " AND ".join(f'"{text}"{star}' for text, star in terms)
        phrase = '"' + " ".join(text for text, _ in terms) + '"' + terms[-1][1]
        # The phrase is also in the match so that highlight() marks an exact hit as one run.
        match = f"{phrase} OR ({every})"
        marker = uuid4().hex
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT p.id, p.lecture, p.start,
                       highlight(words,0,?1,?1) AS text, highlight(words,1,?1,?1) AS tag
                FROM words JOIN passages p ON p.id=words.rowid
                WHERE words MATCH ?2
                ORDER BY p.id IN (SELECT rowid FROM words WHERE words MATCH ?3) DESC, rank, p.id LIMIT 100
            """,
                (marker, match, phrase),
            )
            return [
                {
                    "id": r["id"],
                    "lecture": r["lecture"],
                    "start": r["start"],
                    "text": r["text"].split(marker),
                    "tag": r["tag"].split(marker),
                }
                for r in rows
            ]
