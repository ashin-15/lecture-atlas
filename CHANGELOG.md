# Changelog

All notable changes are recorded here. Versions follow [Semantic Versioning](https://semver.org):
a patch for fixes, a minor for features and for clearly flagged breaking changes before 1.0, and a
major for breaking changes after 1.0. A release tag is `vMAJOR.MINOR.PATCH` and must match
`pyproject.toml`, `lecture_atlas/__init__.py` and the newest entry below. Mark a breaking change
under a `### Breaking` heading. Replace `Unreleased` with the release date when a release is approved.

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
- Reproducible model-free release archive with a manifest and SHA256SUMS, and continuous checks
  for pull requests and the main branch.
