"""Stage A runs outside the GTK interpreter so its native dependencies stay isolated."""

import json
import math
import os
import subprocess
import sys
from pathlib import Path
from typing import Protocol

from .models import Passage

ROOT = Path(__file__).resolve().parent.parent
VENV = ROOT / ".venv"
SETUP = "Local English transcription needs faster-whisper and base.en. Run ./setup-asr from the project folder, then import again."


class TranscriptionHook(Protocol):
    def check_ready(self) -> None: ...

    def transcribe(self, audio: Path) -> list[Passage]: ...


class FasterWhisper:
    def __init__(self, run=subprocess.run):
        self.run = run

    def check_ready(self) -> None:
        if not (VENV / "bin/python").is_file() or not (VENV / "base.en/tokenizer.json").is_file():
            raise ValueError(SETUP)

    def transcribe(self, audio: Path) -> list[Passage]:
        self.check_ready()
        result = self.run(
            [VENV / "bin/python", "-m", "lecture_atlas.asr", audio.resolve(), VENV / "base.en"],
            cwd=ROOT,
            env={
                **os.environ,
                "HF_HUB_OFFLINE": "1",
                "HF_HUB_DISABLE_TELEMETRY": "1",
                "HF_HUB_DISABLE_IMPLICIT_TOKEN": "1",
            },
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
        )
        if result.returncode:
            raise ValueError(
                "Local transcription failed. Check the audio and the base.en installation."
            )
        return parse_segments(json.loads(result.stdout))


def parse_segments(rows: list[dict]) -> list[Passage]:
    passages = []
    for row in rows:
        start, end = row["start"], row["end"]
        if not (0 <= start <= end and math.isfinite(end)):
            raise ValueError("Invalid speech timestamp.")
        text = row["text"].strip()
        # Keep doubtful words for inspection rather than treating them as a confident quote.
        confidence = row["avg_logprob"]
        gap = not text or (confidence is not None and confidence < -1.2)
        passages.append(Passage(text or "[Unclear speech]", start, end, "Gap" if gap else ""))
    if not passages:
        raise ValueError("No speech detected. Check the recording or import a transcript instead.")
    return passages


def recognize(audio: Path, model: Path) -> list[dict]:
    from faster_whisper import WhisperModel

    # Without a local tokenizer, faster-whisper falls back to a remote pretrained one.
    if not (model / "tokenizer.json").is_file():
        raise ValueError(SETUP)
    engine = WhisperModel(str(model), device="cpu", compute_type="int8", local_files_only=True)
    segments, _ = engine.transcribe(str(audio), language="en")
    return [
        {"start": s.start, "end": s.end, "text": s.text, "avg_logprob": s.avg_logprob}
        for s in segments
    ]


if __name__ == "__main__":
    json.dump(recognize(Path(sys.argv[1]), Path(sys.argv[2])), sys.stdout)
