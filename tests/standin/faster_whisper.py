"""Offline speech stand-in: use the measured cues of the bundled history narration.

It works out from the samples which part of the narration it was given, so a window cut from the
wrong place comes back with the wrong words or times. With LECTURE_ATLAS_STANDIN_HOLD set, it stops
after the first segment until the process is killed, like a long transcription that is still running.
"""

import json
import os
import signal
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np

SAMPLES = Path(__file__).parents[2] / "lecture_atlas/samples"


def heard(audio):
    """Seconds into the narration where this audio begins."""
    with wave.open(str(SAMPLES / "history.wav")) as master:
        at = master.readframes(master.getnframes()).find(np.round(audio * 32768).astype("<i2").tobytes())
    if at >= 0 and at % 2 == 0:
        return at / 2 / 16000
    # A lossy copy differs sample for sample, so only the whole recording can be recognised.
    if len(audio) / 16000 < json.loads((SAMPLES / "history.json").read_text())["passages"][-1]["end"]:
        raise ValueError("The decoder lost the last passage.")
    return 0.0


class WhisperModel:
    def __init__(self, model, *, device, compute_type, local_files_only=False, cpu_threads=0, num_workers=1):
        if not local_files_only or os.environ.get("HF_HUB_OFFLINE") != "1":
            raise ValueError("The worker must be offline.")
        if Path(model).name != "base.en" or not Path(model).is_dir():
            raise ValueError("Expected a local English model directory.")

    def transcribe(self, audio, *, language):
        if language != "en":
            raise ValueError("Expected English speech.")
        # Require pre-decoded float32 PCM so regressing to a file path fails here too.
        if not isinstance(audio, np.ndarray) or audio.dtype != np.float32 or audio.ndim != 1:
            raise ValueError("Expected a 1-D float32 NumPy array.")
        offset, length = heard(audio), audio.shape[0] / 16000
        cues = json.loads((SAMPLES / "history.json").read_text())["passages"]
        # Replay two measured scores from SYSTRAN/faster-whisper issue 621;
        # these exercise the confidence rule, not this narration's recognition accuracy.
        doubtful, clear = -1.344815, -0.30678143220789295
        segments = [
            SimpleNamespace(
                start=max(p["start"] - offset, 0.0),
                # A cue that runs past the audio is cut off where the audio ends.
                end=min(p["end"] - offset, length),
                avg_logprob=doubtful if p["tag"] == "Tentative claim" else clear,
                text="" if p["tag"] == "Gap" else p["text"],
            )
            for p in cues
            if p["end"] > offset + 0.001 and p["start"] < offset + length
        ]

        def stream():
            for segment in segments:
                yield segment
                if os.environ.get("LECTURE_ATLAS_STANDIN_HOLD"):
                    signal.pause()

        return stream(), None
