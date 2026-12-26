# Releasing Lecture Atlas

Releases are manual and approval-gated. Nothing publishes on a commit, tag push or pull request.

## What runs on every change

`tools/check.sh` is the one gate, locally and in `.github/workflows/ci.yml` (Ubuntu 24.04, system
Python, contents: read, no secrets, 20-minute timeout, actions pinned to full commits). The whole
run starts inside a network namespace that holds only loopback (`tools/isolate.sh`), so every child
process, FFmpeg and WebKit included, is cut off from the network; if the kernel forbids an
unprivileged namespace the script uses passwordless `sudo` and drops back to the caller. Inside it,
every step runs in a clean environment (`env -i` plus a short allowlist) with a disposable HOME and
XDG tree and a private D-Bus session, so no inherited token, keyring or account is reachable.
`tools/netguard` additionally makes Python processes refuse non-loopback sockets. Dependencies must
already be installed; the gate downloads nothing. The gate checks:

1. version guard and workflow policy (`tools/release.py check-version`, `check-workflows`);
2. Python compilation, `node --check`, `sh -n` and shellcheck;
3. capability probes: GTK 3, WebKit 4.1, GStreamer, SQLite FTS5 search, WAV and Opus playback to the end,
   FFmpeg decoding through a file descriptor, NumPy and cryptography;
4. every unit test (`python3 -m unittest discover -s tests`);
5. the model-free archive `lecture-atlas-X.Y.Z-linux-x86_64.tar.gz`: built twice and compared byte for
   byte, verified against its manifest and `SHA256SUMS`, extracted with link and path checks,
   probed again, and launched as a real window that must show the bundled lectures;
6. a release rehearsal against a recording stand-in for `gh`: guards pass, staging without an
   approved digest is refused, and no write call is made.

Run it from a clean, committed tree: `tools/check.sh` (the archive refuses a dirty tree).

## The archive

Only these files ship: `README.md`, `CHANGELOG.md`, `pyproject.toml`, `setup-asr` (mode 0755),
the modules directly under `lecture_atlas/`, the two named samples and the three web assets. Any other
tracked file under `lecture_atlas/` fails the build. Inside the archive, `MANIFEST.json` lists every
file with size, sha256 and mode. The external `MANIFEST.json` release asset describes the finished
archive (name, size, sha256, target, commit) and pins the inside inventory by digest; `SHA256SUMS`
lists the archive and that manifest.

## Versions and the changelog

Versions are `MAJOR.MINOR.PATCH`; the tag is `vMAJOR.MINOR.PATCH`. `pyproject.toml`,
`lecture_atlas/__init__.py`, the newest `CHANGELOG.md` entry and the tag must agree. Use a patch for
fixes, a minor for features and for changes flagged under `### Breaking` before 1.0, and a major for
breaking changes after 1.0. The guard rejects a version that is not higher than the previous entry,
a feature on a patch bump and a break on too small a bump. Pending notes live under `## [Unreleased]`
and are never copied into a release. Tags are never moved or reused.

## Release procedure

1. Update the version fields and the changelog entry in one commit. Replace `Unreleased` with the
   release date in that entry. Merge to `main` after the checks pass.
2. Run the **Release** workflow from `main` with the version and an empty `approved_sha256`. This is
   a rehearsal: it repeats every check, builds the archive and runs the read-only guards (manual
   dispatch on `main`, version agreement, unused tag and release names, the commit is on
   `main`), and then the run's first job ends. The archive sha256 is in its
   `release-assets` artifact and the job log. Nothing is written.
3. Review the rehearsal's archive and manifest.
4. Run **Release** again with the same version and `approved_sha256` set to that digest. After a
   reviewer approves the `release` environment, `stage` first reads the current immutable-release and
   reviewer settings, then creates a **draft** from exactly those bytes, targeting the tested
   commit, re-downloads it, compares every attachment with the tested originals and prints the
   release id and fingerprints.
5. A different approval, of the `release-publish` environment, runs `publish` for that release id.
   It reads the settings again, compares the draft with the originals once more (same id, same
   target, byte-identical attachments, tag still unused) and only then publishes that id.
6. `verify-published` uses a read-only token to confirm the release is immutable and its tag is at
   the tested commit, to verify GitHub's signature of the release and of
   each asset, and to re-download every attachment and compare it with `SHA256SUMS`, the approved
   digest and the commit. A separate step then launches the downloaded archive with no credentials.

The archive is compressed with the runner's zlib, so a digest is promoted only within one workflow
run's toolchain; a rebuild that produces other bytes fails the digest check and needs a new
rehearsal.

## One-time repository settings

These are repository settings, not code, and nothing in this repository changes them. The repository
owner approves each one separately:

- Create the `release` and `release-publish` environments, each with required reviewers and a
  deployment rule limited to `main`.
- Enable immutable releases and set the repository variable `RELEASE_ENVIRONMENTS_PROTECTED` to
  `true`; the write jobs do not start without it.
- Add `RELEASE_LOCK_CHECK_TOKEN` to both environments: a fine-grained, read-only administration token
  for this repository. The default workflow token cannot read these settings, so only the settings
  check uses this one. Every write re-reads whether immutable releases are on and whether both
  environments require reviewers, and refuses if the answer is false or unreadable.
- Keep the default workflow token read-only and pull requests from forks without secrets.

Until the environments are protected, or while the settings cannot be read, the write jobs stay skipped or refuse. The read-only fallback is to run
the rehearsal and have an approved operator create the draft by hand from the rehearsal's assets.

## Rules the policy checker enforces

Every `.yml` and `.yaml` workflow holds `contents: read` at the top level. Only the exact file
`release.yml` may run on `workflow_dispatch` alone and only its `stage` and `publish` jobs may write.
`stage` depends on `verify` and `publish` on `stage`; each uses its own named environment and runs
only with an approved digest, a manual dispatch on `main` and confirmed protection. Actions are pinned
to 40-character commits, checkouts do not persist credentials, jobs have timeouts, artifacts are kept
at most seven days, check workflows read no secrets and no step interpolates event data into a script.

## The install link

The repository must be public for the link to work, since it downloads with no sign-in. After a release
exists, `tools/bootstrap_command.py --commit <reviewed commit>` prints the one curl
command (see docs/INSTALLING.md). The commit must be on `main` and `install.py` at that commit
is what the printed sha256 pins; a later change to `install.py` needs a new reviewed commit and a new
command. Release notes come from the changelog entry (`compose_notes`), so put the printed command in that
entry's `### Installation` section before the release is approved. Its `--commit` must be an *earlier*
commit than the one carrying the changelog, already on `main`, whose `install.py` is the
reviewed one (the digest cannot name the commit that contains it). Verify the exact command against the published release before announcing it. The installer
only installs releases that are published, immutable and verified, so it complements this process and
does not publish anything.

`README.md` shows the same command under Install. Update it there whenever the command changes.
