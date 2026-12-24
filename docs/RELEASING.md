# Releasing Lecture Atlas

Releases are manual and approval-gated. Nothing publishes on a commit, tag push or pull request.

## What runs on every change

`tools/check.sh` is the one gate, locally and in `.github/workflows/ci.yml` (Ubuntu 24.04, system
Python, contents: read, no secrets, 20-minute timeout, actions pinned to full commits). It runs in a
disposable HOME and XDG tree under Xvfb and a private D-Bus, and checks:

1. version guard and workflow policy (`tools/release.py check-version`, `check-workflows`);
2. Python compilation, `node --check`, `sh -n` and shellcheck;
3. capability probes: GTK 3, WebKit 4.1, GStreamer, SQLite FTS5 search, WAV playback to the end,
   FFmpeg decoding through a file descriptor, NumPy and cryptography;
4. every unit test, including the Gemma tests (`python3 -m unittest discover -s tests`);
5. the model-free archive: built twice and compared byte for byte, verified against its manifest and
   `SHA256SUMS`, extracted with link and path checks, probed again, and launched as a real window that
   must show the bundled lectures;
6. a release rehearsal against a recording stand-in for `gh`: guards pass, publication without an
   approved digest is refused, and no write call is made.

Run it from a clean, committed tree: `tools/check.sh` (the archive refuses a dirty tree).

## Versions and the changelog

Versions are `MAJOR.MINOR.PATCH`; the tag is `vMAJOR.MINOR.PATCH`. `pyproject.toml`,
`lecture_atlas/__init__.py`, the newest `CHANGELOG.md` entry and the tag must agree. Use a patch for
fixes, a minor for features and for changes flagged under `### Breaking` before 1.0, and a major for
breaking changes after 1.0. The guard rejects a version that is not higher than the previous entry,
a feature on a patch bump and a break on too small a bump. Tags are never moved or reused.

## Release procedure

1. Update the version fields and the changelog entry in one commit. Replace `Unreleased` with the
   release date in that entry. Merge to `main` after the checks pass.
2. Run the **Release** workflow from `main` with the version and an empty `approved_sha256`. This is
   a rehearsal: it repeats every check, builds the archive and runs the guards, including the
   remote tag check, and prints the archive sha256. Nothing is published.
3. Review the rehearsal's archive, `MANIFEST.json` and sha256.
4. Run **Release** again with the same version and `approved_sha256` set to that digest. The `publish`
   job waits for a reviewer to approve the `release` environment. It builds and tests the bytes
   again, refuses unless they match the approved digest, creates a draft release containing exactly
   those three assets, targeting the tested commit, and then publishes it.
5. The `verify-published` job re-downloads every attachment and checks `SHA256SUMS`, the approved
   digest, that the release is published and immutable, and that the tag points at the tested commit.

The archive is compressed with the runner's zlib, so a digest is promoted only within one workflow
run's toolchain; a rebuild that produces other bytes fails the digest check and needs a new
rehearsal.

## One-time repository settings (owner only; not changed by this repository)

- Create the `release` environment with required reviewers and a deployment rule limited to `main`.
- Enable immutable releases, then set the repository variable `RELEASE_IMMUTABILITY_CONFIRMED` to
  `true`. Publication refuses without it.
- Keep the default workflow token read-only and pull requests from forks without secrets.

## Rules the policy checker enforces

Every workflow holds `contents: read` at the top level; only the `publish` job in `release.yml` may
write, it needs an environment and the verified job, and `release.yml` runs only on
`workflow_dispatch`. Actions are pinned to 40-character commits, checkouts do not persist
credentials, jobs have timeouts, artifacts are kept at most seven days, check workflows read no
secrets and no step interpolates event data into a script.
