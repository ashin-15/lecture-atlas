# Installing Lecture Atlas from one link

Linux x86-64 only: current CachyOS and Ubuntu 24.04 LTS with a graphical session. Installing needs no
GitHub account, sign-in or GitHub CLI.

## The command

The release notes of each installer release carry the exact command. Its shape, produced by
`tools/bootstrap_command.py --commit <reviewed commit>`, is:

1. curl fetches `install.py` from one fixed `raw.githubusercontent.com` URL at a **pinned commit**,
   over HTTPS, following no redirects, and saves it as `~/.cache/lecture-atlas-install.py`.
2. Only after a complete download does `/usr/bin/python3 -I` run that file.

The file stays in `~/.cache` and the next run overwrites it. Copy the command from a source you trust,
because it decides which script runs. A change to `install.py` needs a new reviewed commit and a new
command. Append flags to the end of the line (for example `--check`).

## What the installer does

- Refuses to run as root. It needs system Python 3.12+, GTK 3, WebKitGTK 4.1, GStreamer WAV and Opus playback
  and SQLite FTS5. If packages are missing (`--deps prompt`, the default) it prints the exact
  `sudo pacman -S --needed ...` or `sudo apt-get install --no-install-recommends ...` command and, only after you answer yes in
  a terminal, runs that one command with administrator access; the package manager then shows its own transaction (added and removed packages) and asks before acting. `--deps check` (or `--check`) lists the
  command and never elevates. Declining, no terminal or no sudo stops without changes.
- Selects the latest stable (not draft, not prerelease) release, or `--version X.Y.Z`. It requires an
  **immutable** release, downloads its three files over HTTPS, compares sizes and SHA-256 values with
  `SHA256SUMS` and `MANIFEST.json`, and checks that the tag points at the manifest's commit. Anything
  missing, oversized, duplicated or different stops before extraction.
- Talks only to GitHub and sends no credential. The one redirect it follows is from a release download
  to GitHub's download hosts (`release-assets.githubusercontent.com` or
  `objects.githubusercontent.com`), over HTTPS. GitHub limits how many requests one network address may
  make without signing in; if the installer reports that limit, try again in an hour.
- Extracts only the manifest's regular files, with the manifest's modes, into a staging folder on the
  same filesystem (no links, devices, duplicate or escaping names; size limits; free-space check),
  starts the staged code against a throwaway library, and only then switches.
- Installs code under `~/.local/opt/lecture-atlas/versions/X.Y.Z` with a `current` link, keeps the
  previous version, and writes `~/.local/bin/lecture-atlas`, a desktop entry and an icon under
  `$XDG_DATA_HOME`. It reports a `PATH` problem but never edits your shell profile. It never overwrites
  a launcher, entry or icon it did not write.
- Never starts or updates by itself. Rerun the same command to check or update. It will not install an
  older release unless you ask with `--version`, and it will not downgrade over a library written by a
  newer format.
- Needs the app closed before it switches versions. Before an update it saves a consistent copy of the
  library database under `$XDG_DATA_HOME/lecture-atlas/backups/`.

## What is checked, and what is not

The command does not check `install.py` itself. The script is trusted on HTTPS to GitHub and the pinned
commit, so a wrong script served by GitHub would run, and could skip the checks described above.

The installer does **not** check GitHub's separate release signature (the attestation that
`gh release verify` reads), because reading it needs a sign-in. `SHA256SUMS` and `MANIFEST.json` come
from the same release as the archive, so they catch damaged or mismatched files, not a release that
GitHub itself serves wrongly. For that, it relies on HTTPS to GitHub and on the release being
immutable, so its files and tag cannot be changed after publication. If you have the GitHub CLI signed
in, you can check the signature yourself with
`gh release verify vX.Y.Z --repo ashin-15/lecture-atlas`.

## Rollback and uninstall

`python3 -I ~/.local/opt/lecture-atlas/install.py --rollback` switches back to the previous version
unless the library has been upgraded to a format that version cannot read; then it refuses and tells
you where the backups are. It never restores an older database by itself.

`... --uninstall` removes only files listed in each version's inventory (and unmodified), the launcher,
entry and icon. It keeps your library, audio, notes, accounts, models, speech setup, backups and every
system package. Saved sign-ins stay until you disconnect them in the app.

## Optional parts (never automatic)

- **English transcription:** choose an audio file with **Import** and the app offers setup, or run
  `lecture-atlas --setup-asr` (`./setup-asr` in a checkout). Both show the sizes, licence and hosts
  first and download only after you confirm: locked, hash-checked faster-whisper 1.2.1 packages (about
  114 MB, plus about 31 MB if uv must fetch Python 3.12) through `uv`, and the four MIT-licensed
  `Systran/faster-whisper-base.en` files at a pinned revision (147,769,510 bytes), each verified by size
  and SHA-256. You do not need `uv` first: if none is installed, setup downloads a pinned, hash-checked
  copy (about 18 MB) from PyPI and removes it afterwards. Python fetched by uv stays in uv's folder
  (normally `~/.local/share/uv`). Installed copies keep this environment under
  `$XDG_DATA_HOME/lecture-atlas/speech/`, outside the replaceable code, so updates and rollbacks do not
  touch it. FFmpeg with `fd` input is needed for audio import.
- **Study notes:** use the cloud provider you select in the app. Saving a Claude API key needs the Secret 1 keyring typelib (`gir1.2-secret-1` on Ubuntu, `libsecret` on CachyOS); the installer reports it as optional and does not install it; the installer downloads no models and sends nothing. Downloaded Gemma files from older releases are never touched by the installer.

## Checking the installer on clean systems

`tools/journey.py` (part of `tools/check.sh`) installs a built archive with the real installer against
a loopback HTTPS stand-in for GitHub, with no GitHub CLI, launches it and uninstalls. `tools/distro_journey.py ubuntu|cachyos ASSETS VERSION`
repeats that in disposable Ubuntu 24.04 and CachyOS containers, including the missing-package prompts,
and runs the install itself with no network. The real GitHub service is the one part these cannot
stand in for; each release's printed command is verified against it.
