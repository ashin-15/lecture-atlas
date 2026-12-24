# Lecture Atlas

Read English lectures in class order, search the original words and replay the recording at a passage. This Linux desktop app keeps its library and audio transcription on the device. Optional cloud study notes and concept maps are written by one selected provider, a ChatGPT plan or a Claude API key, from approved transcript text only; a manual Claude Prompt Pack remains for plain maps.

## Install for one user (Linux x86-64)

Private repository readers signed in with the GitHub CLI can install, update, roll back and uninstall with one pinned command from the release notes. See [docs/INSTALLING.md](docs/INSTALLING.md). Missing system packages are offered with the exact command and your confirmation; nothing is downloaded beyond the app unless you choose optional English transcription.

## Open the reader

Run from this folder using **system Python**, not the speech environment:

```sh
python3 -m lecture_atlas
```

Requires Python 3.12 or newer with SQLite FTS5, PyGObject, GTK 3, WebKitGTK 4.1 and GStreamer WAV playback. Sign in with ChatGPT additionally requires the Python `cryptography` package for ID-token signature verification; the offline reader and manual Prompt Pack work without it. The two bundled chapters and text imports need no model or download. The short history and mathematics excerpts use original scripts narrated locally with Flite. Their timings refer to these recordings.

- Select a dated lecture under **Courses**. Toggle either side panel to give the reader more space.
- Select a passage or **Timeline** point in **Context** to move to that part of the recording. Press **Play** to listen, or drag the time slider. Switch to **Concept map** to inspect validated concepts, qualifications and gap flags and jump to their exact verified source times.
- Search all lectures for a phrase. The last word can be partial. Select a highlighted result to return to its place in the lecture. The reader shows up to 100 matches in relevance order.
- Choose **Import**, select a local file and enter a course, title and class date. Captions (UTF-8 SRT or WebVTT) retain their timestamps. Each nonempty line of a UTF-8 TXT file becomes an untimed note. Transcript-only chapters do not have a recording.

## Cloud study notes

Audio is transcribed on this computer with local Whisper, and audio is never sent anywhere. The app does no listening in the cloud. Open a lecture and choose **Create study notes** (or **Map**). One selected provider then writes the whole document, including the concept map, from the approved transcript text in a single request:

- **ChatGPT plan:** Sign in with ChatGPT (PKCE, `store=false`, text only). It uses your plan allowance and has no separate bill.
- **Claude:** Paste an Anthropic API key under **AI Accounts**. The key is checked against the model list (no lecture text), is stored only in the system keyring (if the keyring is unavailable the key is not saved and the app says so, it never falls back to a plain file), and is sent only to Anthropic. Claude is billed by Anthropic per token, and only models with a verified price can be used. The notes dialog shows a worst-case estimate (input counted at one token per byte, output at the full limit) and a per-lecture cap (default $3); a request whose worst case is above the cap is refused before anything leaves the computer. **Test with bundled sample** in **AI Accounts** sends only a bundled sample chapter to the selected provider, after showing its cost, and saves nothing.

There is no second stage, no automatic switching and no local generation. The app never falls back to another provider.

Before sending, the notes dialog shows the destination, model, redaction toggles (Q&A lines, emails, phones, URLs, IDs and custom names), the exact text that will be sent, its SHA-256 digest, retention note and cost, and requires confirming that you may share the text. Changing anything after the preview invalidates the approval. Lectures over 600,000 characters are refused instead of split.

The provider returns a structured document that the app checks against the real transcript: every quote must match a passage verbatim, time ranges are computed from the cited passages (never trusted from the model), formulas need spoken-word support in a cited quote, and anything unsupported is dropped or flagged. The document has a header with title, date and progression, an honest source note, a grouped timeline, a connected concept map, detailed topics with main ideas, centered formulas, tables and concepts to revise, key concepts and highlights, a formula sheet and a checklist. Structure follows each lecture; nothing is fixed in advance. Saved notes are stored in the local library and read offline.

### Retired local Gemma

Local Gemma, offline excerpts and local-model generation are retired. Existing files are never removed automatically. If you downloaded Gemma earlier, **AI Accounts** shows a **Delete downloaded Gemma files** button that removes the model files and their settings only after you click it twice to confirm.

## Plain concept map and Prompt Pack

The older plain concept map and Explanation view remain, reached from **Plain map or Prompt Pack…**. **AI Accounts** has:

- **ChatGPT plan** as above.
- **Claude Prompt Pack:** Manual export and JSON reply import. Stores zero credentials and makes no network calls. **Copy prompt** places only the approved prompt text on your clipboard.

Claude by API key is used only for study notes. OpenAI Platform and Gemini keys, Claude subscription login, inherited credentials from other apps or environment variables, and automatic provider switching are not supported. Accounts of retired types stay listed but cannot be selected.

Before any send or Prompt Pack export, the review dialog shows the destination, model, billing note, redaction toggles, the exact final prompt text and a SHA-256 digest, and requires confirming you have permission to share the text and that it excludes prohibited children's information.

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

The library lives in `lecture-atlas` under the XDG data directory (normally `~/.local/share`). It contains an unencrypted SQLite database (including saved concept maps with zero credentials), local replay copies, and `0600` `accounts.json` metadata. Claude API keys are kept only in the OS keyring. ChatGPT OAuth tokens are stored separately in the OS keyring (**Secret 1**) when available or a `0600` `credentials.vault.json` fallback, tracking the owning backend per credential so disconnect targets the right store. Protect that folder like the recordings.

## Checks

```sh
python3 -m unittest discover -s tests -v
```

Running the full suite requires the Python `cryptography` package (used by `tests/test_mapper.py` to test RS256/ES256 ID-token verification). Tests use disposable libraries, mock RSA/EC-signed OAuth/JWKS and Responses SSE servers over loopback, loopback ChatGPT and Claude stand-in servers, bundled audio, FFmpeg and a stand-in speech model. They make no external requests, use no real credentials and incur no spending.

## Checks and releases

`tools/check.sh` runs the full local gate that CI also runs. Release procedure, versioning and approval rules are in [docs/RELEASING.md](docs/RELEASING.md); changes are listed in [CHANGELOG.md](CHANGELOG.md).
