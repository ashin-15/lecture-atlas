"""Fail with a named capability when the desktop's system dependencies are not usable.

Run with PYTHONPATH set to the app tree. Uses only the bundled sample recordings.
"""

import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path


def probe_python():
    assert sys.version_info >= (3, 12), f"Python {sys.version.split()[0]} is older than 3.12"


def probe_gi():
    import gi

    gi.require_version("Gtk", "3.0")
    gi.require_version("WebKit2", "4.1")
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst, Gtk, WebKit2  # noqa: F401

    Gst.init(None)


def probe_fts5():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
    db.execute("INSERT INTO t VALUES ('freight rates before trunk lines')")
    assert db.execute("SELECT count(*) FROM t WHERE t MATCH '\"freig\"*'").fetchone()[0] == 1
    from lecture_atlas.library import Library

    with tempfile.TemporaryDirectory() as tmp:
        hits = Library(Path(tmp) / "library").search("freight")
    assert hits, "the library search found nothing in the bundled sample"


def probe_wav_playback():
    from gi.repository import Gst

    from lecture_atlas.library import SAMPLES

    pipeline = Gst.parse_launch(
        f'filesrc location="{SAMPLES / "history.wav"}" ! wavparse ! audioconvert '
        "! audioresample ! fakesink sync=false"
    )
    pipeline.set_state(Gst.State.PLAYING)
    message = pipeline.get_bus().timed_pop_filtered(
        30 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR
    )
    pipeline.set_state(Gst.State.NULL)
    assert message and message.type == Gst.MessageType.EOS, "GStreamer did not play the WAV to its end"


def probe_opus_replay():
    from gi.repository import Gst

    from lecture_atlas.intake import encode_replay
    from lecture_atlas.library import SAMPLES

    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(shutil.copy(SAMPLES / "history.wav", tmp))
        replay = encode_replay(wav)
        assert replay != wav, "FFmpeg could not encode Opus"
        pipeline = Gst.parse_launch(
            f'filesrc location="{replay}" ! oggdemux ! opusdec ! audioconvert ! fakesink sync=false'
        )
        pipeline.set_state(Gst.State.PLAYING)
        message = pipeline.get_bus().timed_pop_filtered(
            30 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR
        )
        pipeline.set_state(Gst.State.NULL)
        assert message and message.type == Gst.MessageType.EOS, "GStreamer did not play the Opus copy to its end"


def probe_ffmpeg_fd():
    from lecture_atlas.intake import decode_audio, duration
    from lecture_atlas.library import SAMPLES

    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "decoded.wav"
        decode_audio(SAMPLES / "history.wav", target)
        assert duration(target) > 1.0, "FFmpeg decoded no audio through its file descriptor"


def probe_python_packages():
    import cryptography  # noqa: F401
    import numpy  # noqa: F401


PROBES = [probe_python, probe_gi, probe_fts5, probe_wav_playback, probe_opus_replay, probe_ffmpeg_fd, probe_python_packages]


def main() -> int:
    failed = 0
    for probe in PROBES:
        try:
            probe()
            print(f"ok   {probe.__name__[6:]}")
        except Exception as error:  # noqa: BLE001 - report every missing capability
            failed += 1
            print(f"FAIL {probe.__name__[6:]}: {type(error).__name__}: {error}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
