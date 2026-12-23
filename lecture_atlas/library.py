import json
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from datetime import date
from pathlib import Path
from uuid import uuid4

from .asr import TranscriptionHook
from .intake import AUDIO, TRANSCRIPTS, decode_audio, duration, read_transcript
from .models import Passage, annotate

SAMPLES = Path(__file__).parent / "samples"

SCHEMA = """
CREATE TABLE IF NOT EXISTS lectures (
    id INTEGER PRIMARY KEY, course TEXT NOT NULL, title TEXT NOT NULL,
    day TEXT NOT NULL, seconds REAL, audio TEXT UNIQUE, sample INTEGER NOT NULL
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
"""


class Library:
    def __init__(self, directory: Path):
        self.directory = directory
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript(SCHEMA)
            for path in sorted(SAMPLES.glob("*.json")):
                sample = json.loads(path.read_text())
                rows = [Passage(**row) for row in sample["passages"]]
                self._insert(
                    db,
                    sample["course"],
                    sample["title"],
                    sample["date"],
                    rows,
                    path.with_suffix(".wav"),
                    sample=True,
                )

    @contextmanager
    def connect(self):
        # HTTP readers and the transcription worker must not share a connection.
        with closing(sqlite3.connect(self.directory / "library.sqlite3")) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def import_file(
        self,
        path: Path,
        course: str,
        title: str,
        day: str,
        speech: TranscriptionHook,
        *,
        run=subprocess.run,
    ) -> int:
        course, title = course.strip(), title.strip()
        if not course or not title:
            raise ValueError("Enter a course and lecture title.")
        day = date.fromisoformat(day).isoformat()
        if not path.is_file():
            raise ValueError("Choose a local file.")
        extension = path.suffix.lower()
        if extension in TRANSCRIPTS:
            passages = read_transcript(path)
            with self.connect() as db:
                return self._insert(db, course, title, day, passages)
        if extension not in AUDIO:
            raise ValueError("Choose a WAV, MP3, M4A, SRT, VTT or TXT file.")

        speech.check_ready()
        target = self.directory / f"{uuid4().hex}.wav"
        try:
            decode_audio(path, target, run)
            passages = speech.transcribe(target)
            with self.connect() as db:
                return self._insert(db, course, title, day, passages, target)
        except Exception:
            target.unlink(missing_ok=True)
            raise

    @staticmethod
    def _insert(db, course, title, day, passages, audio=None, sample=False):
        seconds = duration(audio) if audio else None
        if not passages:
            raise ValueError("No passages to import.")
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
                       sum(tag='Gap') AS gaps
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

    def search(self, query: str):
        # A literal phrase with a partial last word; no FTS operators from input.
        phrase = '"' + query.strip().replace('"', '""') + '"*'
        marker = uuid4().hex
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT p.id, p.lecture, p.start,
                       highlight(words,0,?1,?1) AS text, highlight(words,1,?1,?1) AS tag
                FROM words JOIN passages p ON p.id=words.rowid
                WHERE words MATCH ?2 ORDER BY rank, p.id LIMIT 100
            """,
                (marker, phrase),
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
