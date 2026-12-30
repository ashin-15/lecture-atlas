# Changelog

All notable changes are recorded here. Versions follow [Semantic Versioning](https://semver.org):
a patch for fixes, a minor for features and for clearly flagged breaking changes before 1.0, and a
major for breaking changes after 1.0. A release tag is `vMAJOR.MINOR.PATCH` and must match
`pyproject.toml`, `lecture_atlas/__init__.py` and the newest entry below. Mark a breaking change
under a `### Breaking` heading. Pending changes go under `## [Unreleased]`, which belongs to no
release. Replace `Unreleased` in a version entry with the release date when that release is
approved.

## [Unreleased]

### Breaking

- **A library holding a YouTube lecture cannot be opened by an older version.** Adding one raises the library format.

### Added

- **YouTube link** makes a lecture from one video, with its timestamps: captions through your own copy of yt-dlp, a pasted transcript, or your own captions or recording. The app never opens or plays the video.

## [0.5.0] - 2026-12-31

### Breaking

- **Every note photo in a lecture is now sent.** When you create or update study notes with Claude Code or Codex, every note photo in that lecture goes to Anthropic or OpenAI. You no longer tick photos one by one. To keep a photo on your computer, remove it from the lecture first.

### Added

- The foot of the **Courses** panel shows the running version and a **Check for updates** button. It asks GitHub only when you press it, and never downloads or installs anything.

### Changed

- The notes dialog has no permission box and no **Include all** button. One button, such as **Create notes with 4 photos**, confirms and sends. Personal-detail settings and the exact outgoing text are folded.
- Sending note photos has worked with the live Claude Code service in 0.4.0. It is not yet confirmed with Codex.

### Installation

Run this one command in a terminal on CachyOS or Ubuntu 24.04 (x86-64). It downloads the pinned installer over HTTPS and runs it without a GitHub sign-in:

```sh
curl -qfsSm 120 --create-dirs -o ~/.cache/lecture-atlas-install.py https://raw.githubusercontent.com/ashin-15/lecture-atlas/7490427c8475bde0dc5a41514fc9dce95145d1ca/install.py && /usr/bin/python3 -I ~/.cache/lecture-atlas-install.py
```

## [0.4.0] - 2026-12-30

### Breaking

- Once a library holds a note photo, earlier versions refuse to open it, and the installer blocks rolling back to them. Removing the photo later does not lower the library's format, so the block stays. Back up the library before you add the first photo.

### Added

- Keep up to 20 note photos with each lecture (turned upright, capped at 2,000 px, without location data) and choose which ones to send as context when creating study notes with Claude Code or Codex.
- Sending note photos to Claude Code or Codex has not yet been confirmed with the live services. The checks so far used stand-ins.
- Add images from the Create study notes and Update notes dialogs without leaving them.

### Changed

- The AI accounts window is much simpler. Each account is one row with its model; details and actions
  are behind an arrow, and ways to connect are behind **Add account**.
- Importing a recording is faster, with the same transcript. It transcribes two stretches at once and
  makes the replay copy meanwhile, using more of the processor and about 0.3 GB more memory while it
  runs. On the laptop measured, it took about half as long on battery and about a quarter less time on
  mains power.
- The README is shorter and shows the app and the full install command. Feature details moved to
  `docs/USER-GUIDE.md`.

### Removed

- The "Local audio · cloud notes" badge in the top bar.

### Installation

Run this one command in a terminal on CachyOS or Ubuntu 24.04 (x86-64). It downloads the pinned installer over HTTPS, checks its sha256, and runs it without a GitHub sign-in:

```sh
( set -eu
d=$(mktemp -d)
trap 'rm -rf -- "$d"' EXIT
cd "$d"
curl -qfsS --proto '=https' --max-time 120 \
  'https://raw.githubusercontent.com/ashin-15/lecture-atlas/7490427c8475bde0dc5a41514fc9dce95145d1ca/install.py' -o install.py
echo '435dafb7788d5757320800956726390b40307184bd5c7e5db4ebb63b0bdbe985  install.py' | sha256sum -c -
/usr/bin/python3 -I install.py )
```

## [0.3.1] - 2026-12-26

### Fixed

- In 0.3.0, importing a recording longer than five minutes could lose a phrase where one five-minute
  stretch of transcription meets the next. New imports no longer do. Lectures already transcribed stay
  as they are unless you import the recording again.

### Installation

Run this one command in a terminal on CachyOS or Ubuntu 24.04 (x86-64). It downloads the pinned installer over HTTPS, checks its sha256, and runs it without a GitHub sign-in:

```sh
( set -eu
d=$(mktemp -d)
trap 'rm -rf -- "$d"' EXIT
cd "$d"
curl -qfsS --proto '=https' --max-time 120 \
  'https://raw.githubusercontent.com/ashin-15/lecture-atlas/7490427c8475bde0dc5a41514fc9dce95145d1ca/install.py' -o install.py
echo '435dafb7788d5757320800956726390b40307184bd5c7e5db4ebb63b0bdbe985  install.py' | sha256sum -c -
/usr/bin/python3 -I install.py )
```

## [0.3.0] - 2026-12-26

### Breaking

- The manual Claude Prompt Pack is removed, along with its export and reply import. Maps saved with it
  still open. Choose another option in AI Accounts for new maps.
- New audio imports keep a 24 kbit/s Opus copy for replay, about 10 MB an hour instead of 115, with a
  slight loss of sound quality. Once a library holds one, earlier versions refuse to open it and the
  installer blocks rolling back to them. Recordings already imported stay as WAV and still play and
  delete, and your original files are not touched.

### Added

- Lecture Atlas is licensed under the GNU General Public License, version 3 (`GPL-3.0-only`).
- A Lecture Atlas logo in the app header, as the window icon and at the top of the README. The window now
  identifies itself as `lecture-atlas`.
- The installed app's menu entry shows the new logo in place of the book, and the open window is matched to it.
- Starting the app again brings the open window forward instead of opening a second copy on the same
  library. Some desktops only mark the window as wanting attention.
- The app reopens on the lecture you read last, at its playback position, instead of the oldest one.
- Study notes whose second request fails or is cancelled can be retried without sending the first again:
  approving exactly the same text, provider, model and redactions sends only the second request, until
  notes are saved or the app closes.
- The first study notes request no longer lists clock times, which the app never read back, so it is
  shorter.
- The player has 10 seconds back and forward, playback speed from 1× to 2×, and Space to play or pause.
- Choosing an audio file before transcription is set up now offers to set it up in the app, listing each
  download's size, host and licence, with progress and Cancel. Nothing downloads until you choose it. Setup,
  in the app or a terminal, no longer needs `uv` installed first.
- Importing a recording shows the percentage transcribed and **Cancel import**, and closing the window
  during an import now asks first.
- Transcribing a long recording no longer needs memory in proportion to its length: it is read five
  minutes at a time.
- The Courses panel groups lectures under one collapsible heading per course, with a lecture count. Only
  the course you are reading starts open.
- **Edit class…** replaces Rename class and also changes a lecture's course, moving it under that heading
  without touching its notes, map, checklist or recording.
- Claude on your own Claude plan, through the installed Claude Code, writes the study document and the
  plain map. Text goes to Anthropic, which keeps it 30 days, or 5 years if you allow model
  improvement in your Claude settings.
- A ChatGPT plan can also be used through the installed Codex, signed in with ChatGPT. Text goes to
  OpenAI, together with your global Codex instructions file if you have one.
- The Claude API key option also writes the plain map, under the same spending cap.
- The ChatGPT, Codex and API key model lists show what your account lists, with names and a Refresh
  models button. The Claude plan offers three fixed models. A chosen model that is withdrawn is
  reported and never swapped for another.
- A plain map or a sample test can be cancelled. Claude Code and Codex stop at once; the other
  routes discard the reply when it arrives.
- Study notes mark each block as said in the lecture, added standard knowledge, or uncertain. Standard
  knowledge can correct a garbled transcript and is never presented as said in the lecture.
- A **Show sources** switch in the study notes lists the exact quotes and times behind each block.

### Changed

- The installer and the install command download from GitHub over HTTPS with no sign-in and no longer
  use the GitHub CLI. They no longer check GitHub's separate release signature; the pinned command,
  the immutable-release requirement and the checksums stay.
- The Courses and Context buttons moved from the top bar into the headings of their own side panels. A
  folded panel leaves a narrow strip with the button that opens it again.
- Search finds passages holding all the words in any order, with exact phrases first. Quoted text is still
  matched exactly.
- Study notes teach the lecture's material: the idea, main formula, meaning, derivation or example and
  underlying principle of each topic. The concept map follows what each idea depends on.
- Study notes can add up to three related topics for ideas the lecture depends on but never explains,
  labelled as added and placed before first use. The instructions sent for notes are much shorter.
- Study notes are written in two requests to the same provider and model, so they use about twice as
  much of a plan or key as before. You approve both together, the spending cap covers both, and a
  failure or cancel in either keeps the notes and map you had.
- Formulas are drawn with a bundled copy of KaTeX 0.19.1, offline. The notes page shows one time range
  per topic, boxes only key results and keeps checking messages under **Show sources**. Notes saved by
  earlier versions open in the new layout; an earlier version of the app shows new notes as empty.
- A refused ChatGPT plan request says why where OpenAI gives a reason, and keeps only the error code.
  Free and other plans are not ruled out in advance; OpenAI decides which accounts may share their plan.

### Fixed

- Toolbar names no longer split mid-word in narrow windows. Below 880 pixels wide the badge beside the app
  name is hidden to make room.
- In the study notes review, the spending cap label and its field have their own line instead of running
  on from the redaction field.

### Installation

Run this one command in a terminal on CachyOS or Ubuntu 24.04 (x86-64). It downloads the pinned installer over HTTPS, checks its sha256, and runs it without a GitHub sign-in:

```sh
( set -eu
d=$(mktemp -d)
trap 'rm -rf -- "$d"' EXIT
cd "$d"
curl -qfsS --proto '=https' --max-time 120 \
  'https://raw.githubusercontent.com/ashin-15/lecture-atlas/7490427c8475bde0dc5a41514fc9dce95145d1ca/install.py' -o install.py
echo '435dafb7788d5757320800956726390b40307184bd5c7e5db4ebb63b0bdbe985  install.py' | sha256sum -c -
/usr/bin/python3 -I install.py )
```

## [0.2.0] - 2026-12-24

### Added

- Reproducible model-free Linux release archive with a manifest and SHA256SUMS, continuous checks
  for pull requests and the main branch, and an approval-only release process
  (see docs/RELEASING.md).
- One-link Linux installer for CachyOS and Ubuntu 24.04 (x86-64): a pinned bootstrap command, verified
  immutable releases, user launcher, menu entry and icon, upgrades, rollback with database backups and
  uninstall that keeps all your data (see docs/INSTALLING.md).
- `lecture-atlas --setup-asr` and `./setup-asr` now show sizes and ask for confirmation, install locked
  hash-checked packages and verify the four pinned base.en files; installed copies keep the speech
  environment outside the replaceable code.
- The library records its data format, and an older release refuses to open a library from a newer one.
- One selected cloud provider (ChatGPT plan or a Claude API key) writes the whole study document and
  concept map from the approved transcript text in a single request, with a per-lecture spending cap
  for Claude and a bundled sample test.

### Changed

- Study notes and the concept map no longer use local models, offline grouping or audio listening;
  transcription stays local and audio is never sent.

### Removed

- Local Gemma audio notes and the in-app Gemma download. Downloaded Gemma files are never removed
  automatically; a Delete downloaded Gemma files button removes them on request.

### Installation

Run this one command in a terminal on CachyOS or Ubuntu 24.04 (x86-64). It needs the GitHub CLI
(`gh`) signed in to an account that can read this private repository. It fetches `install.py` from
reviewed commit `a71c86b304d905947bc95cfc0e4e671a5cb715f9`, checks its sha256 and only then runs it:

```sh
( set -eu
d=$(mktemp -d)
trap 'rm -rf -- "$d"' EXIT
cd "$d"
gh auth token --hostname github.com | sed 's/^/Authorization: Bearer /' | curl -qfsS --proto '=https' --max-time 120 -H @- \
  -H 'Accept: application/vnd.github.raw+json' \
  'https://api.github.com/repos/ashin-15/lecture-atlas/contents/install.py?ref=a71c86b304d905947bc95cfc0e4e671a5cb715f9' -o install.py
echo '8771d65d0f047b04efd8a177df4f0f691b1e04e0631e99d8641b641ea673dc38  install.py' | sha256sum -c -
/usr/bin/python3 -I install.py )
```

## [0.1.0] - Unreleased

### Added

- Offline Linux desktop reader: lectures in class order, full-text search of the original words and
  replay of the recording at a chosen passage.
- Imports of WAV, MP3 and M4A recordings (local transcription through the optional speech
  environment), SRT and WebVTT captions, and plain-text notes.
- Concept map and study notes through eligible ChatGPT plans, loopback local models, a manual
  Claude Prompt Pack, or offline deterministic grouping.
- Optional local Gemma 4 E4B audio notes with a pinned in-app download and offline verification.
  No model weights are bundled or downloaded without consent.
