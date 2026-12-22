# Lecture Atlas

Read English lectures in class order, search the original words and replay the recording at a passage. This Linux desktop app keeps its library on the device. It does not use a microphone, a cloud transcription service or an AI mapping account.

## Open the reader

Run from this folder using **system Python**, not the speech environment:

```sh
python3 -m lecture_atlas
```

Requires Python 3.12 or newer with SQLite FTS5, PyGObject, GTK 3, WebKitGTK 4.1 and GStreamer WAV playback. The two bundled chapters and text imports need no model or download. The short history and mathematics excerpts use original scripts narrated locally with Flite. Their timings refer to these recordings.

- Select a dated lecture under **Courses**. Toggle either side panel to give the reader more space.
- Select a passage or **Context** point to move to that part of the recording. Press **Play** to listen, or drag the time slider. Context is a read-only index, not an inferred graph.
- Search all lectures for a phrase. The last word can be partial. Select a highlighted result to return to its place in the lecture. The reader shows up to 100 matches in relevance order.
- Choose **Import file**, select a local file and enter a course, title and class date. Captions (UTF-8 SRT or WebVTT) retain their timestamps. Each nonempty line of a UTF-8 TXT file becomes an untimed note. Transcript-only chapters do not have a recording. For a recording with replay, import the audio itself.

## Enable English audio import

Once, with internet access and `uv` installed, run:

```sh
./setup-asr
```

This separate setup step installs faster-whisper in the project's `.venv` and downloads the public `Systran/faster-whisper-base.en` model from Hugging Face, without a sign-in. The desktop app never downloads weights. On an offline machine, provision the same environment and model directory (`.venv/base.en`, including `tokenizer.json`) before importing audio.

WAV, MP3 and M4A imports need FFmpeg with the `fd` input protocol. Lecture Atlas makes a mono 16 kHz WAV copy for replay (about 115 MB per hour), then runs the English model locally on the CPU. You can keep reading during transcription. The app adds the chapter only after transcription succeeds. The original stays untouched.

Speech recognition can be wrong. Check uncertain wording against the audio. The reader flags low-confidence or empty speech segments and recognizes explicit cues such as `[inaudible]`, `[board chart not captured]` and `[missing code]`. It cannot recover missing visuals or detect every omission. Imported context points use source excerpts grouped by time or note order.

## Local data

The library lives in `lecture-atlas` under the XDG data directory (normally `~/.local/share`). It contains an unencrypted SQLite database and local replay copies. Protect that folder like the recordings. The embedded window uses a private WebKit session and a temporary loopback address for its own files, search and HTTP byte-range playback. No external service or credentials are needed while using it.

## Checks

```sh
python3 -m unittest discover -s tests -v
```

Tests use disposable libraries, the bundled audio, FFmpeg and a stand-in for the speech model. They exercise the local worker process without downloading weights, making external requests or measuring recognition accuracy.
