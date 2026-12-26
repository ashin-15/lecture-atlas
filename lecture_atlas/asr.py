"""Stage A runs outside the GTK interpreter so its native dependencies stay isolated."""

import json
import math
import os
import subprocess
import sys
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Lock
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


def pause_in(samples) -> int:
    """The middle of the quietest half second in the last 30 seconds, the latest one if several are silent.

    The cut must be found in the sound: Whisper's own end times can be a second out, and a window that
    starts inside a phrase there can lose the whole phrase.
    """
    import numpy as np

    step, width = SAMPLE_RATE // 20, 10
    first = max(len(samples) // 2, len(samples) - 30 * SAMPLE_RATE)
    levels = np.abs(samples[first:first + (len(samples) - first) // step * step]).reshape(-1, step).mean(axis=1)
    if len(levels) < width:
        return len(samples)
    loudness = np.convolve(levels, np.ones(width), "valid")
    latest = len(loudness) - 1 - int(np.argmin(loudness[::-1]))
    return first + (latest + width // 2) * step


def recognize(audio: Path, model: Path, progress=lambda percent: None) -> list[dict]:
    from faster_whisper import WhisperModel

    # Without a local tokenizer, faster-whisper falls back to a remote pretrained one.
    if not (model / "tokenizer.json").is_file():
        raise ValueError(SETUP)
    with wave.open(str(audio), "rb") as source:
        total = source.getnframes()
    window = WINDOW_SECONDS * SAMPLE_RATE
    # Every cut is found before the model starts, so windows can be transcribed in any order.
    cuts = [0]
    while cuts[-1] < total:
        samples = load_wav(audio, cuts[-1], window)
        final = cuts[-1] + len(samples) >= total
        cuts.append(total if final else cuts[-1] + pause_in(samples))
    spans = list(zip(cuts, cuts[1:]))
    # Three at once keeps the speech program under 1.5 GB; each needs two threads to be worth running.
    cores = len(os.sched_getaffinity(0))
    workers = max(1, min(3, cores // 2, len(spans)))
    engine = WhisperModel(str(model), device="cpu", compute_type="int8", local_files_only=True,
                          cpu_threads=max(1, min(4, cores // workers)), num_workers=workers)
    lock, heard, shown = Lock(), [0.0] * len(spans), 0

    def report(index, seconds):
        """Progress is the audio heard in all windows together, not the position in any one."""
        nonlocal shown
        with lock:
            heard[index] = seconds
            percent = min(99, int(100 * sum(heard) * SAMPLE_RATE / total))
            if percent > shown:
                shown = percent
                progress(percent)

    def transcribe(index):
        start, end = spans[index]
        length = (end - start) / SAMPLE_RATE
        # Pass PCM samples directly so faster-whisper skips PyAV decoding (av.open rejects
        # metadata_errors in newer PyAV releases).
        segments, _ = engine.transcribe(load_wav(audio, start, end - start), language="en")
        found = []
        for segment in segments:
            found.append(segment)
            report(index, min(segment.end, length))
        # Silence after the last words still counts. The last window ends the recording, where 100
        # would claim the lecture is saved.
        if index < len(spans) - 1:
            report(index, length)
        return found

    rows = []
    with ThreadPoolExecutor(workers) as pool:
        for (start, end), segments in zip(spans, pool.map(transcribe, range(len(spans)))):
            offset, length = start / SAMPLE_RATE, (end - start) / SAMPLE_RATE
            for s in segments:
                # The model can time a segment past the end of its window, where the next one begins.
                begins = max(offset + min(s.start, length), rows[-1]["end"] if rows else 0.0)
                ends = max(offset + min(s.end, length), begins)
                rows.append({"start": begins, "end": ends, "text": s.text, "avg_logprob": s.avg_logprob})
    return rows


def report_progress(percent: int) -> None:
    print(json.dumps({"progress": percent}), flush=True)


if __name__ == "__main__":
    json.dump(recognize(Path(sys.argv[1]), Path(sys.argv[2]), report_progress), sys.stdout)
