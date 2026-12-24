# Changelog

All notable changes are recorded here. Versions follow [Semantic Versioning](https://semver.org):
a patch for fixes, a minor for features and for clearly flagged breaking changes before 1.0, and a
major for breaking changes after 1.0. A release tag is `vMAJOR.MINOR.PATCH` and must match
`pyproject.toml`, `lecture_atlas/__init__.py` and the newest entry below. Mark a breaking change
under a `### Breaking` heading. Pending changes go under `## [Unreleased]`, which belongs to no
release. Replace `Unreleased` in a version entry with the release date when that release is
approved.

## [Unreleased]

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
