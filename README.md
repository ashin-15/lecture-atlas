# Lecture Atlas

Read English lectures in class order, search the original words and replay the recording at a passage. This Linux desktop app keeps its library and audio transcription on the device. Optional AI concept mapping supports eligible ChatGPT plans, loopback local models, manual Claude Prompt Pack export/import, and offline deterministic grouping.

## Install for one user (Linux x86-64)

Private repository readers signed in with the GitHub CLI can install, update, roll back and uninstall with one pinned command from the release notes. See [docs/INSTALLING.md](docs/INSTALLING.md). Missing system packages are offered with the exact command and your confirmation; nothing is downloaded beyond the app unless you choose optional English transcription or Gemma notes.

## Open the reader

Run from this folder using **system Python**, not the speech environment:

```sh
python3 -m lecture_atlas
```

Requires Python 3.12 or newer with SQLite FTS5, PyGObject, GTK 3, WebKitGTK 4.1 and GStreamer WAV playback. Sign in with ChatGPT additionally requires the Python `cryptography` package for ID-token signature verification; the offline reader, local models and manual Prompt Pack work without it. The two bundled chapters and text imports need no model or download. The short history and mathematics excerpts use original scripts narrated locally with Flite. Their timings refer to these recordings.

- Select a dated lecture under **Courses**. Toggle either side panel to give the reader more space.
- Select a passage or **Timeline** point in **Context** to move to that part of the recording. Press **Play** to listen, or drag the time slider. Switch to **Concept map** to inspect validated concepts, qualifications and gap flags and jump to their exact verified source times.
- Search all lectures for a phrase. The last word can be partial. Select a highlighted result to return to its place in the lecture. The reader shows up to 100 matches in relevance order.
- Choose **Import**, select a local file and enter a course, title and class date. Captions (UTF-8 SRT or WebVTT) retain their timestamps. Each nonempty line of a UTF-8 TXT file becomes an untimed note. Transcript-only chapters do not have a recording.

## Study notes and local Gemma 4 E4B

Open any lecture on the **Notes** tab and choose **Create study notes**. Paired **Audio + transcript** notes run locally through an app-managed, offline `llama-server` (`127.0.0.1`, `--offline`, `--no-webui`, `--log-disable`, `--ctx-size 8192`, `--parallel 1`, `--cache-ram 0`, `--reasoning off`) with no automatic downloads or cloud fallback.

In **AI Accounts**, the **Local Gemma 4 E4B (audio + text)** card offers:

- **In-app download (explicit only):** Pinned public Apache 2.0 release `google/gemma-4-E4B-it-qat-q4_0-gguf` at revision `4b4a2c1d584be7264f87aac328a1bc739ce81b6c`:
  - `gemma-4-E4B_q4_0-it.gguf` (5,154,941,280 bytes)
  - `gemma-4-E4B-it-mmproj.gguf` (991,552,256 bytes)
  - Total: 6.15 GB (5.72 GiB), plus a 1 GiB free-space buffer during download.
- Stored privately under `lecture-atlas/models/gemma-4/<revision>/` in the XDG data directory with restricted HTTPS redirects to reviewed Hugging Face delivery hosts, resumable partials, full SHA-256 verification, and atomic publication. Hugging Face sees only the model request and network address, never credentials, recordings, transcripts, or notes.
- **Offline joint-input readiness check:** Before **Ready** or activation, **Test offline** starts the managed server offline (Vulkan auto-fit by default, with an explicit **Retry on CPU** option if needed), confirms `/props` audio support, and sends the bundled math sample WAV with a text-first prompt withholding the spoken numbers and including a text marker. Both spoken values and the marker must appear in the structured reply. Once **Test offline** passes, click **Use this pair** to activate it explicitly. Changing files or `llama-server` invalidates readiness and requires retesting.
- **Manual paths:** Existing manual Gemma 4 E4B GGUF and `mmproj` paths remain available under **Manual Gemma 4 E4B paths** (staged until tested and activated).
- **Explicit alternatives:** **Offline excerpts** (rule-based, zero network) is always available. **Transcript only** (no audio sent) requires a connected account or local model that supports text generation.

## Optional AI concept mapping

Open **AI Accounts** (starts with **No account** selected):

- **ChatGPT plan:** Independent Sign in with ChatGPT (PKCE, `store=false`, text only) using `/api/accounts/authorize` and `/api/accounts/oauth/token`. Verifies the OpenAI ID token signature, issuer, audience, expiry and nonce separately from the `chatgpt.tokens.use.direct` scope. Shares your ChatGPT plan allowance and may draw enabled credits; use the **Usage** button to review plan settings. Disconnect attempts remote session revocation and removes the local credential (reporting if removal was local-only).
- **Local model:** OpenAI-compatible loopback URL (`127.0.0.1`, `localhost`, or `::1` only). Remote hosts and redirects are blocked. Traffic stays on this computer unless your local server forwards it elsewhere.
- **Claude Prompt Pack:** Manual export and JSON reply import. Stores zero Claude credentials and makes no network calls. Clicking **Copy prompt** places only the approved prompt text on your clipboard.
- **Offline grouping:** Built-in deterministic rule-based grouping at $0 with zero network calls or accounts.

Paid API keys (Claude Console, OpenAI Platform, Gemini API), Claude subscription login, inherited credentials from other apps or environment variables, and automatic provider switching are excluded.

Before any send or Prompt Pack export, **Map** opens a pre-send review showing the destination, model, billing note, redaction toggles (Q&A lines, emails, phones, URLs, IDs and custom names), the exact final prompt text, and a SHA-256 digest. Cloud and Prompt Pack destinations require confirming you have permission to share the text and that it excludes prohibited children's information. Raw audio never leaves this device.

Every mapped concept, span, qualification and gap is checked against real lecture passages. Quotes must match verbatim (case- and symbol-sensitive), timestamps must fall inside real passage and recording bounds, qualifications must not precede their source passage, and gaps must cite supported gap evidence. Flagged links stay visibly marked and disabled for seeking; malformed JSON never overwrites a saved map.

## Enable English audio import

Once, with internet access and `uv` installed, run (installed copies: `lecture-atlas --setup-asr`):

```sh
./setup-asr
```

This separate setup step shows the sizes, licence and hosts and asks you to confirm. It then installs the locked, hash-checked faster-whisper 1.2.1 packages in the project's `.venv` and downloads the four pinned `Systran/faster-whisper-base.en` files (147,769,510 bytes, MIT) from Hugging Face, each verified by SHA-256, without a sign-in. The desktop app never downloads speech transcription weights. On an offline machine, provision the same environment and model directory (`.venv/base.en`, including `tokenizer.json`) before importing audio.

WAV, MP3 and M4A imports need FFmpeg with the `fd` input protocol. Lecture Atlas makes a mono 16 kHz WAV copy for replay (about 115 MB per hour), then runs the English model locally on the CPU. You can keep reading during transcription. The app adds the chapter only after transcription succeeds. The original stays untouched.

Speech recognition can be wrong. Check uncertain wording against the audio. The reader flags low-confidence or empty speech segments and recognizes explicit cues such as `[inaudible]`, `[board chart not captured]` and `[missing code]`.

## Local data

The library lives in `lecture-atlas` under the XDG data directory (normally `~/.local/share`). It contains an unencrypted SQLite database (including saved concept maps with zero credentials), local replay copies, and `0600` `accounts.json` metadata. ChatGPT OAuth tokens are stored separately in the OS keyring (**Secret 1**) when available or a `0600` `credentials.vault.json` fallback, tracking the owning backend per credential so disconnect targets the right store. Protect that folder like the recordings.

## Checks

```sh
python3 -m unittest discover -s tests -v
```

Running the full suite requires the Python `cryptography` package (used by `tests/test_mapper.py` to test RS256/ES256 ID-token verification). Tests use disposable libraries, mock RSA/EC-signed OAuth/JWKS and Responses SSE servers over loopback, a loopback local model stand-in, bundled audio, FFmpeg and a stand-in speech model. They make no external requests, use no real credentials and incur no spending.

## Checks and releases

`tools/check.sh` runs the full local gate that CI also runs. Release procedure, versioning and approval rules are in [docs/RELEASING.md](docs/RELEASING.md); changes are listed in [CHANGELOG.md](CHANGELOG.md).
