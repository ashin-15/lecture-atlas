<img src="lecture_atlas/web/lecture-atlas.svg" alt="Lecture Atlas logo" width="96">

# Lecture Atlas

Read English lectures in class order, search the original words and replay the recording at a passage. This Linux desktop app keeps its library and audio transcription on the device. Optional cloud study notes and concept maps are written by one selected provider (your Claude plan or a Claude API key, or a ChatGPT plan) from approved transcript text only.

## Install for one user (Linux x86-64)

Anyone can install, update, roll back and uninstall with one pinned command from the release notes, with no GitHub account or sign-in. See [docs/INSTALLING.md](docs/INSTALLING.md). Missing system packages are offered with the exact command and your confirmation; nothing is downloaded beyond the app unless you choose optional English transcription.

## Open the reader

Run from this folder using **system Python**, not the speech environment:

```sh
python3 -m lecture_atlas
```

Requires Python 3.12 or newer with SQLite FTS5, PyGObject, GTK 3, WebKitGTK 4.1 and GStreamer WAV and Opus playback. Sign in with ChatGPT additionally requires the Python `cryptography` package for ID-token signature verification; the offline reader works without it. The Claude plan and Codex options need the Claude Code or Codex program, installed and signed in by you. The two bundled chapters and text imports need no model or download. The short history and mathematics excerpts use original scripts narrated locally with Flite. Their timings refer to these recordings.

- Lectures sit under one heading per course under **Courses**, oldest first, with courses in alphabetical order. Names that differ only in capitals or extra spaces count as the same course. A new course name at **Import** adds a heading.
- The app reopens on the lecture you read last, at its playback position. Starting it again while it is open brings that window forward; some desktops only mark it as wanting attention.
- To fix a title or move a lecture to another course, open it and choose **Edit class…** (or the pencil beside it). Its notes, map, checklist and recording stay with it.
- Click a heading to open or close it, then select a dated lecture. Only the course you are reading starts open, and opening a lecture opens its course. Fold either side panel away with the button in its heading to give the reader more space; the same button, left at the window's edge, opens it again.
- Select a passage or **Timeline** point in **Context** to move to that part of the recording. Press **Play** or the Space bar to listen, drag the time slider or step 10 seconds back and forward, and choose a speed from 1× to 2×. Space keeps its usual job in text fields, and on a button you reached with Tab. Switch to **Concept map** to inspect validated concepts, qualifications and gap flags and jump to their exact verified source times.
- Search all lectures. A passage matches when it holds all the words, in any order, and passages with the exact phrase come first. Put words in quotation marks to match them exactly. The last word can be partial. Select a highlighted result to return to its place in the lecture. The reader shows up to 100 matches in relevance order.
- Choose **Import**, select a local file and enter a course, title and class date. Captions (UTF-8 SRT or WebVTT) retain their timestamps. Each nonempty line of a UTF-8 TXT file becomes an untimed note. Transcript-only chapters do not have a recording.

## Cloud study notes

Audio is transcribed on this computer with local Whisper, and audio is never sent anywhere. The app does no listening in the cloud. Open a lecture and choose **Create study notes** (or **Map**). One selected provider then writes the whole document, including the concept map, from the approved transcript text in two requests: the first lists the lecture's topics, times and claims, and the second writes the notes from that list:

- **Claude plan (Claude Code):** The app runs the `claude` program on this computer, so it uses your Claude plan's usage limits and has no separate bill (extra usage is billed only if you turned it on). Install Claude Code and sign in to it with your Claude account first. It is run with no tools, no settings files and no saved session, and with API keys and cloud settings removed from its environment, so it cannot quietly bill something else. Signed out, or signed in with an API key or a cloud provider, it is refused before any text is sent. Choose Opus 5.6, Sonnet 5.6 or Haiku 5.5.
- **ChatGPT plan:** Sign in with ChatGPT (PKCE, `store=false`, text only). It uses your plan allowance and has no separate bill. OpenAI decides which accounts and plans may share their plan with another app; if yours may not, the app says so.
- **ChatGPT plan (Codex):** The app runs the `codex` program on this computer, signed in with ChatGPT. It is run in an empty temporary folder, with sub-agents, questions back to you and its other optional features turned off. Codex has no switch for its `exec` and `wait` tools, so the model is still offered them, but the part of Codex that would run code is off, and a reply that used any tool is thrown away. Codex still sends your global `~/.codex/AGENTS.md` instructions, if you have that file, together with the lecture text; the review dialog says so.
- **Claude (API key):** Paste an Anthropic API key under **AI Accounts**. The key is checked against the model list (no lecture text), is stored only in the system keyring (if the keyring is unavailable the key is not saved and the app says so, it never falls back to a plain file), and is sent only to Anthropic. Claude is billed by Anthropic per token, and only models with a verified price can be used. The dialog shows a worst-case estimate (input counted at one token per byte, output at the full limit) for both requests together and a per-lecture cap (default $3); if that worst case is above the cap, nothing leaves the computer.

**Who receives the text:** Anthropic for the two Claude options, OpenAI for the two ChatGPT options. On a Claude plan, Anthropic keeps it 30 days, or 5 years if you allow model improvement in your Claude settings; Claude Code also adds short details of its own, such as the date, your operating system and possibly your account email. With an API key, your Console organization's retention terms apply. For ChatGPT, your data controls apply.

**Models:** The ChatGPT, Codex and API key lists show what your account lists, with **Refresh models** in **AI Accounts**; the Claude plan offers the three fixed models above. If the model you chose is no longer listed, the app stops and asks you to choose again; it never switches for you. **Test with bundled sample** sends only a bundled sample chapter to the selected provider and saves nothing.

Both requests go to the same provider and model. The first sends the transcript text. The second sends the topic list made from the first reply, after the same redaction; it does not send the transcript again. You approve both together, and **Cancel** works during and between them. If either fails, the notes and map you already saved stay as they were. The checked topic list from the first reply stays in memory until notes are saved or you close the app, so approving the identical text, provider, model and redactions again sends only the second request, and the dialog says so. There is no automatic switching and no local generation. The app never falls back to another provider.

Before sending, the notes dialog shows the destination, model, redaction toggles (Q&A lines, emails, phones, URLs, IDs and custom names), the exact text of the first request, the instructions of the second, a SHA-256 digest of both, retention note and cost, and requires confirming that you may share the text. Changing anything after the preview invalidates the approval. Lectures over 600,000 characters are refused instead of split.

### What the notes contain

The notes teach the material to a student who missed the lecture. Each topic has the idea in one sentence, its main formula, what it means, a derivation or example, and the principle behind it. A topic shows one time range, and only key results are boxed. When a step, formula or condition depends on an idea the lecture never explains, such as orthogonality behind Fourier coefficients, the model can teach that idea as a related topic of its own. The app keeps at most three, places each before the first topic that needs it, names those topics, and always labels it as added. The document also has an overview, a concept map built from what each idea depends on, a formula sheet and remarks such as exam hints.

Every block records where it came from:

- **Lecture:** said in the transcript. The app checks the quote behind it word for word, and takes times from the passages, never from the model. A lecture formula whose spoken words are not in its quote is not boxed and is left out of the formula sheet. A lecture example or remark without a real quote is left out.
- **Standard:** textbook knowledge added to complete the explanation or to correct a garbled transcript. It is kept and marked "Added: standard knowledge, not said in the lecture". **The app cannot check that it is correct.**
- **Uncertain:** could not be recovered even with subject knowledge.

**Show sources** lists the exact quotes and times behind each block, along with anything the checks found missing. Resting the pointer on a block shows its first four quotes and how many more there are. Notes saved by earlier versions still open.

Formulas are drawn by a bundled copy of [KaTeX](https://katex.org) 0.19.1 (MIT, licence in `lecture_atlas/web/katex/LICENSE`), so they need no network. A formula it cannot draw is shown as its source text. Saved notes are stored in the local library and read offline.

### Retired local Gemma

Local Gemma, offline excerpts and local-model generation are retired. Existing files are never removed automatically. If you downloaded Gemma earlier, **AI Accounts** shows a **Delete downloaded Gemma files** button that removes the model files and their settings only after you click it twice to confirm.

## Plain concept map

The older plain concept map and Explanation view remain, reached from **Plain map…**, and use the same four options. **Cancel mapping** keeps the saved map. Claude Code and Codex are stopped at once; Sign in with ChatGPT and the Claude key cannot be interrupted, so their request is still used or billed and the reply is discarded when it arrives.

OpenAI Platform and Gemini keys, keys found in environment variables or in other programs' files, and automatic provider switching are not supported. Lecture Atlas never opens another program's sign-in files. The manual Claude Prompt Pack has been removed; maps you saved with it still open, and its account entry stays listed as retired.

Before any send, the review dialog shows the destination, model, billing note, redaction toggles, the exact final prompt text and a SHA-256 digest, and requires confirming you have permission to share the text and that it excludes prohibited children's information.

Every mapped concept, span, qualification and gap is checked against real lecture passages. Quotes must match verbatim (case- and symbol-sensitive), timestamps must fall inside real passage and recording bounds, qualifications must not precede their source passage, and gaps must cite supported gap evidence. Flagged links stay visibly marked and disabled for seeking; malformed JSON never overwrites a saved map.

## Enable English audio import

Once, with internet access. Choose an audio file with **Import**: if transcription is not set up, the app first lists each download with its size, host and licence. Nothing is downloaded until you choose **Download and set up**. It shows progress and has **Cancel**, and opens the import form when it finishes.

The same setup runs from a terminal (installed copies: `lecture-atlas --setup-asr`), which also shows the list and asks you to confirm:

```sh
./setup-asr
```

Setup installs the locked, hash-checked faster-whisper 1.2.1 packages (in a checkout, in the project's `.venv`) and downloads the four pinned `Systran/faster-whisper-base.en` files (147,769,510 bytes, MIT) from Hugging Face, each verified by SHA-256, without a sign-in. It uses your `uv`; only if none is installed, it first downloads a pinned, hash-checked `uv` from PyPI and removes it afterwards. The app never downloads speech files without that click. On an offline machine, provision the same environment and model directory (`.venv/base.en`, including `tokenizer.json`) before importing audio.

WAV, MP3 and M4A imports need FFmpeg with the `fd` input protocol. Lecture Atlas makes a temporary mono 16 kHz WAV copy (about 115 MB per hour), runs the English model on it locally on the CPU, then keeps a 24 kbit/s Opus copy for replay (about 10 MB per hour, with a slight loss of sound quality). If FFmpeg cannot encode Opus, the WAV copy is kept instead. Recordings imported by earlier versions stay as WAV. You can keep reading during transcription. The recording is read five minutes at a time, so memory does not grow with the length of the lecture. A strip under the toolbar shows the percentage transcribed and **Cancel import**, and closing the window during an import asks first. The app adds the chapter only after transcription succeeds; a cancelled import adds nothing and removes its copy. The original stays untouched.

Speech recognition can be wrong. Check uncertain wording against the audio. The reader flags low-confidence or empty speech segments and recognizes explicit cues such as `[inaudible]`, `[board chart not captured]` and `[missing code]`.

## Local data

The library lives in `lecture-atlas` under the XDG data directory (normally `~/.local/share`). It contains an unencrypted SQLite database (including saved concept maps with zero credentials), local replay copies, and `0600` `accounts.json` metadata. Claude API keys are kept only in the OS keyring. The Claude Code and Codex options store no sign-in here; those programs keep their own. ChatGPT OAuth tokens are stored separately in the OS keyring (**Secret 1**) when available or a `0600` `credentials.vault.json` fallback, tracking the owning backend per credential so disconnect targets the right store. Protect that folder like the recordings.

## Checks

```sh
python3 -m unittest discover -s tests -v
```

Running the full suite requires the Python `cryptography` package (used by `tests/test_mapper.py` to test RS256/ES256 ID-token verification). Tests use disposable libraries, mock RSA/EC-signed OAuth/JWKS and Responses SSE servers over loopback, loopback ChatGPT and Claude stand-in servers, stand-in `claude` and `codex` programs, bundled audio, FFmpeg and a stand-in speech model. They make no external requests, use no real credentials and incur no spending.

## Checks and releases

`tools/check.sh` runs the full local gate that CI also runs. Release procedure, versioning and approval rules are in [docs/RELEASING.md](docs/RELEASING.md); changes are listed in [CHANGELOG.md](CHANGELOG.md).

## Licence

Lecture Atlas is free software under the GNU General Public License, version 3 (`GPL-3.0-only`); see [LICENSE](LICENSE). The bundled KaTeX copy keeps its own MIT licence in `lecture_atlas/web/katex/LICENSE`.
