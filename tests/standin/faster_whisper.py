"""Offline speech stand-in: use the measured cues of the bundled history narration."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import numpy as np


class WhisperModel:
    def __init__(self, model, *, device, compute_type, local_files_only=False):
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
        length = audio.shape[0] / 16000
        sample = Path(__file__).parents[2] / "lecture_atlas/samples/history.json"
        cues = json.loads(sample.read_text())["passages"]
        if length < cues[-1]["end"]:
            raise ValueError("The decoder lost the last passage.")
        # Replay two measured scores from SYSTRAN/faster-whisper issue 621;
        # these exercise the confidence rule, not this narration's recognition accuracy.
        doubtful, clear = -1.344815, -0.30678143220789295
        segments = (
            SimpleNamespace(
                start=p["start"],
                end=p["end"],
                avg_logprob=doubtful if p["tag"] == "Tentative claim" else clear,
                text="" if p["tag"] == "Gap" else p["text"],
            )
            for p in cues
        )
        return segments, None
