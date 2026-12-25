"""Stage A runs outside the GTK interpreter so its native dependencies stay isolated."""

import json
import math
import os
import subprocess
import sys
import wave
from pathlib import Path
from typing import Protocol

from .models import Passage

ROOT = Path(__file__).resolve().parent.parent
# The installer keeps the speech environment outside the replaceable code and names it here; a
# checkout keeps its own .venv. Either way the layout is bin/python plus base.en/.
VENV = Path(os.environ["LECTURE_ATLAS_SPEECH"]) if os.environ.get("LECTURE_ATLAS_SPEECH") else ROOT / ".venv"
SAMPLE_RATE = 16000
# faster-whisper holds features for everything it is given, so memory grows with this many seconds.
WINDOW_SECONDS = 300
SETUP = "Local English transcription needs faster-whisper and base.en. Run ./setup-asr from the project folder (or lecture-atlas --setup-asr when installed), then import again."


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
        # Progress lines come first; the segments are the last line.
        return parse_segments(json.loads(result.stdout.splitlines()[-1]))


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


def load_wav(audio: Path, start: int = 0, limit: int | None = None):
    """Samples from frame `start`, at most `limit` of them, so a long recording is never all in memory."""
    import numpy as np

    with wave.open(str(audio), "rb") as source:
        channels = source.getnchannels()
        sample_width = source.getsampwidth()
        frame_rate = source.getframerate()
        comptype = source.getcomptype()
        total = source.getnframes()
        if channels != 1 or sample_width != 2 or frame_rate != SAMPLE_RATE or comptype != "NONE":
            raise ValueError("Expected mono 16 kHz signed 16-bit PCM WAV audio.")
        count = total - start if limit is None else min(limit, total - start)
        if count > 0:
            source.setpos(start)
        raw = source.readframes(max(count, 0))
    if count <= 0 or len(raw) != count * 2:
        raise ValueError("WAV audio is empty or truncated.")
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0


def recognize(audio: Path, model: Path, progress=lambda percent: None) -> list[dict]:
    from faster_whisper import WhisperModel

    # Without a local tokenizer, faster-whisper falls back to a remote pretrained one.
    if not (model / "tokenizer.json").is_file():
        raise ValueError(SETUP)
    with wave.open(str(audio), "rb") as source:
        total = source.getnframes()
    window = WINDOW_SECONDS * SAMPLE_RATE
    engine = WhisperModel(str(model), device="cpu", compute_type="int8", local_files_only=True)
    rows, start, shown = [], 0, 0
    while True:
        # Pass PCM samples directly so faster-whisper skips PyAV decoding (av.open rejects
        # metadata_errors in newer PyAV releases).
        samples = load_wav(audio, start, window)
        offset, length = start / SAMPLE_RATE, len(samples) / SAMPLE_RATE
        final = start + len(samples) >= total
        segments, _ = engine.transcribe(samples, language="en")
        found = []
        for s in segments:
            found.append(s)
            percent = min(99, int(100 * (start + min(s.end, length) * SAMPLE_RATE) / total))
            if percent > shown:
                shown = percent
                progress(percent)
        # A window can end mid-sentence, so its last segment is heard again from the next window,
        # which starts where the last kept one ended.
        resume = length
        if not final and found:
            if len(found) > 1:
                found.pop()
                resume = found[-1].end
            elif found[0].start > 0:
                resume = found.pop().start
        rows += [
            {"start": offset + s.start, "end": offset + s.end, "text": s.text, "avg_logprob": s.avg_logprob}
            for s in found
        ]
        if final:
            return rows
        # A kept end can round past the window, or to nothing; either way the next window must move on.
        step = round(min(resume, length) * SAMPLE_RATE)
        start += step if step > 0 else len(samples)


def report_progress(percent: int) -> None:
    print(json.dumps({"progress": percent}), flush=True)


if __name__ == "__main__":
    json.dump(recognize(Path(sys.argv[1]), Path(sys.argv[2]), report_progress), sys.stdout)
