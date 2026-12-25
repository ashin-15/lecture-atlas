#!/usr/bin/env python3
"""Install, update, roll back or remove Lecture Atlas for the current user (Linux x86-64).

Run by the pinned one-link command, with the system Python: `python3 -I install.py`. Standard
library only. It never needs a password for itself: the only elevated step is the fixed
package-manager command for missing desktop packages, after you confirm it. Releases are read and
downloaded from GitHub over HTTPS with no sign-in, and no credential is ever sent.
"""

import argparse
import fcntl
import hashlib
import http.client
import io
import json
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath

REPO = "ashin-15/lecture-atlas"
API = f"https://api.github.com/repos/{REPO}"
DOWNLOADS = f"https://github.com/{REPO}/releases/download"
# github.com answers a release download with a redirect to one of these; no other redirect is followed.
DOWNLOAD_HOSTS = ("release-assets.githubusercontent.com", "objects.githubusercontent.com")
MAX_ANSWER = 1 << 20
TARGET = "linux-x86_64"
NAME = "lecture-atlas"
TAG = re.compile(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")
SHA256 = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")
MEMBER = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*")
TRUSTED_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
MAX_ARCHIVE = 16 * 1024 * 1024
MAX_FILE = 8 * 1024 * 1024
MAX_UNPACKED = 32 * 1024 * 1024
MAX_MEMBERS = 200
MARK = "lecture-atlas managed file"
PACKAGES = {
    "pacman": {
        "gi": ["python-gobject"], "gtk": ["gtk3"], "webkit": ["webkit2gtk-4.1"],
        "gstreamer": ["gstreamer", "gst-plugins-base", "gst-plugins-good"],
    },
    "apt": {
        "gi": ["python3-gi"], "gtk": ["gir1.2-gtk-3.0"],
        "webkit": ["gir1.2-webkit2-4.1"],
        "gstreamer": ["gir1.2-gstreamer-1.0", "gstreamer1.0-plugins-base", "gstreamer1.0-plugins-good"],
    },
}
LABELS = {"gi": "PyGObject", "gtk": "GTK 3", "webkit": "WebKitGTK 4.1",
          "gstreamer": "GStreamer with WAV and Opus playback", "fts5": "SQLite with full-text search (FTS5)"}
# Each probe names one capability; playback elements are looked up, not played, so no sound device
# or display is needed to check.
PROBE = r'''
import json, sqlite3, sys
out = {}
def attempt(name, fn):
    try:
        fn(); out[name] = True
    except Exception:
        out[name] = False
def gi():
    import gi
def gtk():
    import gi; gi.require_version("Gtk", "3.0")
    from gi.repository import Gtk
def webkit():
    import gi; gi.require_version("WebKit2", "4.1")
    from gi.repository import WebKit2
def gstreamer():
    import gi; gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    Gst.init(None)
    for element in ("wavparse", "oggdemux", "opusdec", "audioconvert", "audioresample", "playbin"):
        assert Gst.ElementFactory.find(element), element
def fts5():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
for n, f in (("gi", gi), ("gtk", gtk), ("webkit", webkit), ("gstreamer", gstreamer), ("fts5", fts5)):
    attempt(n, f)
print(json.dumps(out))
'''
OPTIONAL_PROBE = r'''
import json, shutil
def has(m):
    try:
        __import__(m); return True
    except Exception:
        return False
def secret():
    try:
        import gi; gi.require_version("Secret", "1")
        from gi.repository import Secret
        return True
    except Exception:
        return False
print(json.dumps({"ffmpeg": bool(shutil.which("ffmpeg")), "cryptography": has("cryptography"), "secret": secret()}))
'''


class Failure(Exception):
    """A refusal or failed check; the message is shown as is and nothing is left half-installed."""


def say(text=""):
    print(text, flush=True)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def version_key(version: str):
    return tuple(int(p) for p in version.split("."))


class Layout:
    def __init__(self, env=None):
        env = os.environ if env is None else env
        home = Path(env.get("HOME") or "").expanduser()
        if not home.is_absolute() or not home.is_dir():
            raise Failure("HOME must name your existing home folder.")
        self.home = home
        xdg_data = Path(env.get("XDG_DATA_HOME") or home / ".local/share")
        if not xdg_data.is_absolute():
            raise Failure("XDG_DATA_HOME must be an absolute path.")
        self.data_home = xdg_data
        self.cache_home = Path(env.get("XDG_CACHE_HOME") or home / ".cache")
        self.opt = home / ".local/opt" / NAME
        self.bin = home / ".local/bin"
        self.launcher = self.bin / NAME
        self.desktop = xdg_data / "applications" / f"{NAME}.desktop"
        self.icon = xdg_data / "icons/hicolor/scalable/apps" / f"{NAME}.svg"
        self.versions = self.opt / "versions"
        self.current = self.opt / "current"
        self.previous = self.opt / "previous"
        self.state = self.opt / "state.json"
        self.library = xdg_data / NAME
        self.speech = self.library / "speech/faster-whisper-1.2.1"
        self.backups = self.library / "backups"
        self.pycache = self.cache_home / NAME / "pycache"
        self.path = env.get("PATH", "")

    def installed(self) -> str | None:
        return self.link_version(self.current)

    def link_version(self, link: Path) -> str | None:
        if not link.is_symlink():
            return None
        target = os.readlink(link)
        match = re.fullmatch(r"versions/(\d+\.\d+\.\d+)", target)
        return match.group(1) if match and (self.versions / match.group(1)).is_dir() else None


def is_real_root() -> bool:
    """True for the actual administrator. Inside a user namespace uid 0 maps to an ordinary user."""
    if os.geteuid() != 0:
        return False
    try:
        for line in Path("/proc/self/uid_map").read_text().splitlines():
            inside, outside, _count = line.split()
            if inside == "0" and outside != "0":
                return False
    except (OSError, ValueError):
        pass
    return True


# ---- system dependencies -------------------------------------------------------------------------

def os_release(path="/etc/os-release") -> dict:
    values = {}
    try:
        for line in Path(path).read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep:
                values[key] = shlex.split(value)[0] if value.strip() else ""
    except OSError:
        pass
    return values


def package_manager(release: dict) -> str | None:
    ids = {release.get("ID", "")} | set(release.get("ID_LIKE", "").split())
    if ids & {"arch", "cachyos"}:
        return "pacman"
    if ids & {"ubuntu", "debian"}:
        return "apt"
    return None


def probe(python: str) -> dict:
    result = subprocess.run([python, "-I", "-c", PROBE], capture_output=True, text=True,
                            env={"PATH": TRUSTED_PATH, "LANG": "C.UTF-8"}, timeout=120)
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise Failure("The system Python could not be probed: " + (result.stderr.strip() or "no output"))


def missing_capabilities(found: dict) -> list[str]:
    return [name for name in LABELS if not found.get(name)]


def install_command(manager: str, missing: list[str]) -> list[str]:
    packages = [p for cap in missing for p in PACKAGES[manager].get(cap, [])]
    if manager == "pacman":
        # -S without -y: a partial database refresh is how Arch systems break. The manager shows its
        # own transaction (added and removed packages) and asks before acting.
        return ["pacman", "-S", "--needed", *packages]
    return ["apt-get", "install", "--no-install-recommends", *packages]


def elevate(command: list[str]) -> int:
    sudo = shutil.which("sudo", path=TRUSTED_PATH)
    if not sudo:
        raise Failure("sudo is not available; run the command above as an administrator, then run this again.")
    tool = shutil.which(command[0], path=TRUSTED_PATH)
    if not tool:
        raise Failure(f"{command[0]} was not found.")
    # A clean environment: sudo prompts on the terminal, and no sign-in or token is passed along.
    env = {"PATH": TRUSTED_PATH, "LANG": "C.UTF-8", "TERM": os.environ.get("TERM", "dumb"),
           "DEBIAN_FRONTEND": "noninteractive"}
    return subprocess.run([sudo, "--", tool, *command[1:]], env=env).returncode


def ensure_dependencies(python: str, mode: str, interactive: bool, release: dict) -> bool:
    """True when the desktop requirements are present; else explains and returns False (nothing elevated)."""
    missing = missing_capabilities(probe(python))
    if not missing:
        return True
    say("Missing system requirements: " + ", ".join(LABELS[m] for m in missing))
    manager = package_manager(release)
    fixable = [m for m in missing if manager and m in PACKAGES[manager]]
    if "fts5" in missing:
        say("This system's SQLite lacks full-text search (FTS5) and no package here fixes that.")
        return False
    if not manager:
        say("This system is not supported for automatic setup (Arch-based and Ubuntu 24.04 are). "
            "Install: Python 3.12+, PyGObject, GTK 3, WebKitGTK 4.1 and GStreamer base and good plugins (with Ogg and Opus).")
        return False
    command = install_command(manager, fixable)
    say("Run as an administrator:  sudo " + " ".join(command))
    if mode == "check":
        say("Check only: nothing was changed. Run again without --deps check to be offered this command.")
        return False
    if not interactive:
        say("No terminal to confirm on, so nothing was changed. Run the command above, then run this again.")
        return False
    if input("Run that command now with administrator access? [y/N] ").strip().lower() not in ("y", "yes"):
        say("Declined; nothing was changed.")
        return False
    if elevate(command):
        say("The package manager did not finish; nothing else was changed.")
        return False
    if missing_capabilities(probe(python)):
        say("Some requirements are still missing after the install.")
        return False
    return True


def optional_report(python: str):
    found = json.loads(subprocess.run([python, "-I", "-c", OPTIONAL_PROBE], capture_output=True, text=True,
                                      env={"PATH": os.environ.get("PATH", TRUSTED_PATH)}).stdout or "{}")
    if not found.get("ffmpeg"):
        say("Optional: FFmpeg is not installed, so importing audio is unavailable. Reading and samples work.")
    if not found.get("cryptography"):
        say("Optional: python cryptography is not installed, so Sign in with ChatGPT is unavailable.")
    if not found.get("secret"):
        say("Optional: the Secret 1 keyring typelib is not installed (gir1.2-secret-1 on Ubuntu, libsecret on "
            "CachyOS), so saving a Claude API key is unavailable.")


# ---- release selection and verification ----------------------------------------------------------

class Redirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, hosts: tuple[str, ...]):
        self.hosts = hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urlsplit(newurl)
        # The whole netloc, so a port or user name cannot disguise another host.
        if target.scheme != "https" or target.netloc not in self.hosts:
            raise Failure(f"Refusing a redirect to {target.scheme}://{target.netloc}; only HTTPS redirects to "
                          "GitHub's download hosts are followed.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def https_get(url: str, out, limit: int, what: str, hosts: tuple[str, ...] = ()):
    """Copy what `url` serves into `out`, refusing more than `limit` bytes."""
    opener = urllib.request.build_opener(Redirects(hosts))
    request = urllib.request.Request(url, headers={"User-Agent": f"{NAME}-installer"})
    size = 0
    try:
        with opener.open(request, timeout=60) as response:
            while chunk := response.read(1 << 16):
                size += len(chunk)
                if size > limit:
                    raise Failure(f"{what} is larger than this installer accepts.")
                out.write(chunk)
    except urllib.error.HTTPError as error:
        reason = f"HTTP {error.code}"
        if error.code in (403, 429):
            reason += "; GitHub limits how often one network address may ask without signing in, so try again in an hour"
        raise Failure(f"GitHub did not provide {what}: {reason}.")
    except (OSError, http.client.HTTPException) as error:
        raise Failure(f"Could not download {what}: {getattr(error, 'reason', error)}")


def api(path: str, what: str) -> dict:
    answer = io.BytesIO()
    https_get(f"{API}/{path}", answer, MAX_ANSWER, what)
    try:
        value = json.loads(answer.getvalue())
    except ValueError:
        value = None
    if not isinstance(value, dict):
        raise Failure(f"GitHub's answer about {what} could not be read.")
    return value


def select_release(version: str | None) -> dict:
    if version:
        release = api(f"releases/tags/v{version}", f"release v{version}")
    else:
        release = api("releases/latest", "the latest release")
    tag = str(release.get("tag_name", ""))
    if not TAG.fullmatch(tag):
        raise Failure(f"The release tag {tag!r} is not a stable version.")
    if release.get("draft") or release.get("prerelease"):
        raise Failure(f"{tag} is a draft or prerelease and is not installable.")
    if release.get("immutable") is not True:
        raise Failure(f"{tag} is not an immutable release; refusing to install it.")
    release["version"] = tag[1:]
    return release


def pick_assets(release: dict) -> dict:
    wanted = {f"{NAME}-{release['version']}-{TARGET}.tar.gz": "archive", "MANIFEST.json": "manifest", "SHA256SUMS": "sums"}
    found = {}
    for asset in release.get("assets", []):
        if asset.get("name") in wanted:
            if wanted[asset["name"]] in found:
                raise Failure(f"The release lists {asset['name']} more than once.")
            found[wanted[asset["name"]]] = asset
    if len(found) != 3:
        raise Failure("The release does not carry exactly the archive, MANIFEST.json and SHA256SUMS.")
    for kind, limit in (("archive", MAX_ARCHIVE), ("manifest", 1 << 20), ("sums", 4096)):
        size = found[kind].get("size")
        if not isinstance(size, int) or size > limit:
            raise Failure("A release file is larger than this installer accepts, or has no listed size.")
    return found


def git_object(path: str, tag: str) -> dict:
    found = api(path, f"the tag {tag}").get("object")
    if not isinstance(found, dict) or not COMMIT.fullmatch(str(found.get("sha"))):
        raise Failure(f"{tag} does not point at a commit.")
    return found


def tag_commit(tag: str) -> str:
    ref = git_object(f"git/ref/tags/{tag}", tag)
    if ref.get("type") == "tag":
        ref = git_object(f"git/tags/{ref['sha']}", tag)
    if ref.get("type") != "commit":
        raise Failure(f"{tag} does not point at a commit.")
    return ref["sha"]


def download_verified(release: dict, assets: dict, folder: Path) -> tuple[Path, dict]:
    """Download the three files by exact name and check their sizes, hashes and tag commit."""
    tag = release["tag_name"]
    paths = {}
    for kind, asset in assets.items():
        name = asset["name"]
        path = folder / name
        with path.open("xb") as out:
            https_get(f"{DOWNLOADS}/{tag}/{name}", out, asset["size"], name, DOWNLOAD_HOSTS)
        if path.stat().st_size != asset["size"]:
            raise Failure(f"{name} has a different size than the release lists.")
        paths[kind] = path
    listed = {}
    for line in paths["sums"].read_text().splitlines():
        digest, sep, entry = line.partition("  ")
        if not sep or not SHA256.fullmatch(digest) or entry in listed:
            raise Failure("SHA256SUMS is malformed.")
        listed[entry] = digest
    if set(listed) != {assets["archive"]["name"], "MANIFEST.json"}:
        raise Failure("SHA256SUMS must list exactly the archive and MANIFEST.json.")
    for entry, digest in listed.items():
        if sha256_file(folder / entry) != digest:
            raise Failure(f"{entry} does not match SHA256SUMS.")
    manifest = json.loads(paths["manifest"].read_text())
    version = release["version"]
    archive = manifest.get("archive", {})
    if (manifest.get("name") != NAME or manifest.get("version") != version or manifest.get("target") != TARGET
            or not COMMIT.fullmatch(str(manifest.get("commit"))) or not SHA256.fullmatch(str(manifest.get("inventory_sha256")))):
        raise Failure("MANIFEST.json describes a different or unsupported release.")
    if archive != {"name": assets["archive"]["name"], "size": paths["archive"].stat().st_size,
                   "sha256": listed[assets["archive"]["name"]]}:
        raise Failure("MANIFEST.json does not describe the downloaded archive.")
    if manifest["commit"] != tag_commit(tag):
        raise Failure(f"{tag} does not point at the commit named in MANIFEST.json.")
    return paths["archive"], manifest


# ---- strict extraction ---------------------------------------------------------------------------

def extract(archive: Path, manifest: dict, dest: Path) -> dict:
    """Write only the manifest's regular files into the empty `dest`; returns the inner inventory."""
    version = manifest["version"]
    top = f"{NAME}-{version}"
    wanted = {f["path"]: f for f in manifest["files"]}
    if len(wanted) != len(manifest["files"]) or len(wanted) + 1 > MAX_MEMBERS:
        raise Failure("The manifest lists duplicate or too many files.")
    if sum(f["size"] for f in wanted.values()) > MAX_UNPACKED:
        raise Failure("The archive would unpack to more than this installer accepts.")
    seen, inventory = set(), None
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            name = member.name
            if not name.startswith(top + "/") or not MEMBER.fullmatch(name) or ".." in PurePosixPath(name).parts:
                raise Failure(f"Unsafe archive member {name!r}.")
            rel = name[len(top) + 1:]
            if name in seen:
                raise Failure(f"Duplicate archive member {name!r}.")
            seen.add(name)
            if not member.isreg():
                raise Failure(f"Archive member {name!r} is not a regular file.")
            if member.size > MAX_FILE:
                raise Failure(f"Archive member {name!r} is too large.")
            data = tar.extractfile(member).read()
            if len(data) != member.size:
                raise Failure(f"Archive member {name!r} is truncated.")
            if rel == "MANIFEST.json":
                if hashlib.sha256(data).hexdigest() != manifest["inventory_sha256"]:
                    raise Failure("The archive's inventory differs from the release manifest.")
                inventory = json.loads(data)
                continue
            entry = wanted.get(rel)
            if entry is None:
                raise Failure(f"Archive member {name!r} is not in the manifest.")
            if len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
                raise Failure(f"{rel} does not match the manifest.")
            if entry["mode"] not in ("0644", "0755") or f"{member.mode & 0o777:04o}" != entry["mode"]:
                raise Failure(f"{rel} has an unexpected file mode.")
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, int(entry["mode"], 8))
            with os.fdopen(fd, "wb") as out:
                out.write(data)
            os.chmod(target, int(entry["mode"], 8))
    if inventory is None or inventory.get("files") != manifest["files"]:
        raise Failure("The archive's file list differs from the manifest.")
    if seen != {f"{top}/{p}" for p in wanted} | {f"{top}/MANIFEST.json"}:
        raise Failure("The archive is missing files the manifest lists.")
    (dest / "MANIFEST.json").write_bytes(json.dumps(inventory, indent=2, sort_keys=True).encode() + b"\n")
    return inventory


def tree_format(tree: Path) -> int:
    match = re.search(r"^DATA_FORMAT = (\d+)$", (tree / "lecture_atlas/__init__.py").read_text(), re.M)
    return int(match.group(1)) if match else 1


def smoke_test(python: str, tree: Path, scratch: Path):
    """Open the staged code against a throwaway library: imports, bundled samples and search."""
    code = (
        "import sys, pathlib; sys.path.insert(0, sys.argv[1])\n"
        "import lecture_atlas.__main__, lecture_atlas\n"
        "from lecture_atlas.library import Library\n"
        "lib = Library(pathlib.Path(sys.argv[2]) / 'library')\n"
        "assert lib.search('freight'), 'bundled samples are not searchable'\n"
        "print(lecture_atlas.__version__)\n"
    )
    home = scratch / "smoke-home"
    home.mkdir()
    env = {"PATH": TRUSTED_PATH, "LANG": "C.UTF-8", "HOME": str(home), "XDG_DATA_HOME": str(home / "d"),
           "XDG_CONFIG_HOME": str(home / "c"), "XDG_CACHE_HOME": str(home / "k"),
           "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run([python, "-s", "-c", code, str(tree), str(home)], env=env, capture_output=True,
                            text=True, timeout=180)
    if result.returncode:
        raise Failure("The new version failed its start-up check: " + (result.stderr.strip().splitlines() or ["no output"])[-1])


# ---- running app, database safeguards ------------------------------------------------------------

def running_instances(layout: Layout) -> list[int]:
    """Processes started by this installation's launcher, found by the marker it exports."""
    marker = f"LECTURE_ATLAS_INSTALL={layout.opt}".encode()
    found = []
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit() and int(entry.name) != os.getpid():
            try:
                if marker in (entry / "environ").read_bytes().split(b"\0"):
                    found.append(int(entry.name))
            except OSError:
                continue
    return found


def require_closed(layout: Layout):
    if running_instances(layout):
        raise Failure("Lecture Atlas is open. Close it, then run this again.")


def database_format(layout: Layout) -> int | None:
    db = layout.library / "library.sqlite3"
    if not db.is_file():
        return None
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as conn:
        try:
            row = conn.execute("SELECT value FROM library_meta WHERE key='data_format'").fetchone()
        except sqlite3.Error:
            return 1
    return int(row[0]) if row else 1


def backup_database(layout: Layout, label: str) -> Path | None:
    db = layout.library / "library.sqlite3"
    if not db.is_file():
        return None
    folder = layout.backups / f"{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-before-{label}"
    folder.mkdir(parents=True, mode=0o700)
    target = folder / "library.sqlite3"
    # The online backup API copies a consistent snapshot even if a stray writer holds the file.
    with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as src, sqlite3.connect(target) as dst:
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise Failure("The library backup failed its integrity check; nothing was changed.")
    os.chmod(target, 0o600)
    return target


# ---- user integration ----------------------------------------------------------------------------

def launcher_text(layout: Layout, python: str) -> str:
    q = shlex.quote
    return f"""#!/bin/sh
# {MARK}; reinstalling replaces it, uninstalling removes it.
opt={q(str(layout.opt))}
python={q(python)}
if [ "${{1:-}}" = "--setup-asr" ]; then
    shift
    exec "$python" -I "$opt/current/lecture_atlas/speech_setup.py" --dest {q(str(layout.speech))} "$@"
fi
export LECTURE_ATLAS_INSTALL="$opt"
export LECTURE_ATLAS_SPEECH={q(str(layout.speech))}
export PYTHONPYCACHEPREFIX={q(str(layout.pycache))}
export PYTHONPATH="$opt/current"
exec "$python" -s -m lecture_atlas "$@"
"""


def desktop_text(layout: Layout) -> str:
    exe = str(layout.launcher).replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return f"""[Desktop Entry]
Type=Application
Name=Lecture Atlas
Comment=Read lectures in class order, search the words and replay the recording
Exec="{exe}"
Icon={layout.icon}
Terminal=false
Categories=Education;
StartupWMClass={NAME}
X-LectureAtlas-Managed=true
"""


def icon_text(layout: Layout) -> str | None:
    """The installed release's own logo, marked as ours; None for a release from before the logo."""
    logo = layout.current / "lecture_atlas/web/lecture-atlas.svg"
    if not logo.is_file():
        return None
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<!-- {MARK} -->\n{logo.read_text(encoding="utf-8")}'


def check_owned(path: Path):
    """Refuse a launcher, entry or icon that is not ours, before anything is switched."""
    if path.exists() or path.is_symlink():
        if path.is_symlink() or not path.is_file():
            raise Failure(f"{path} exists and is not a regular file; move it away first.")
        text = path.read_text(errors="replace")
        if MARK not in text and "X-LectureAtlas-Managed" not in text:
            raise Failure(f"{path} exists and was not created by this installer; move it away first.")


def write_owned(path: Path, text: str, mode: int) -> str:
    """Create or replace our own file atomically; never overwrite a file we did not write."""
    check_owned(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as out:
            out.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return sha256_file(path)


def set_link(link: Path, target: str):
    tmp = link.with_name(f".{link.name}.new")
    tmp.unlink(missing_ok=True)
    os.symlink(target, tmp)
    os.replace(tmp, link)


def read_state(layout: Layout) -> dict:
    try:
        return json.loads(layout.state.read_text())
    except (OSError, ValueError):
        return {}


def write_state(layout: Layout, state: dict):
    tmp = layout.state.with_name(".state.json.new")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, layout.state)


def check_all_owned(layout: Layout):
    for owned in (layout.launcher, layout.desktop, layout.icon):
        check_owned(owned)


def integrate(layout: Layout, python: str):
    state = read_state(layout)
    files = state.get("files", {})
    files["launcher"] = write_owned(layout.launcher, launcher_text(layout, python), 0o755)
    files["desktop"] = write_owned(layout.desktop, desktop_text(layout), 0o644)
    icon = icon_text(layout)
    if icon:
        files["icon"] = write_owned(layout.icon, icon, 0o644)
    write_state(layout, {**state, "python": python, "files": files, "version": layout.installed()})
    if str(layout.bin) not in layout.path.split(":"):
        say(f"Note: {layout.bin} is not on your PATH, so `lecture-atlas` will not run from a terminal until you "
            "add it. The menu entry works regardless. Your shell profile was not changed.")


# ---- install, update, roll back, uninstall -------------------------------------------------------

def lock(layout: Layout):
    layout.opt.mkdir(parents=True, exist_ok=True)
    handle = open(layout.opt / ".lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise Failure("Another install or update is already running.")
    return handle


def free_bytes(path: Path) -> int:
    while not path.exists() and path.parent != path:
        path = path.parent
    return shutil.disk_usage(path).free


def clean_staging(layout: Layout):
    for stale in layout.opt.glob(".staging-*"):
        shutil.rmtree(stale, ignore_errors=True)


def prune(layout: Layout):
    keep = {layout.installed(), layout.link_version(layout.previous)}
    if layout.versions.is_dir():
        for tree in layout.versions.iterdir():
            if tree.name not in keep:
                shutil.rmtree(tree, ignore_errors=True)


def install(layout: Layout, python: str, args, release_info: dict | None = None) -> int:
    release = release_info or select_release(args.version)
    version = release["version"]
    installed = layout.installed()
    if installed == version:
        say(f"Lecture Atlas {version} is already installed; checking its launcher and menu entry.")
        if not args.check:
            check_all_owned(layout)
            integrate(layout, python)
        return 0
    if installed and version_key(version) < version_key(installed) and not args.version:
        say(f"Installed {installed} is newer than the latest release {version}; nothing to do.")
        return 0
    assets = pick_assets(release)
    action = "update to" if installed else "install"
    say(f"Available: Lecture Atlas {version}" + (f" (installed: {installed})" if installed else ""))
    if args.check:
        say(f"Check only: would {action} {version}. Nothing was changed.")
        return 0
    check_all_owned(layout)
    layout.opt.mkdir(parents=True, exist_ok=True)
    clean_staging(layout)
    stage = Path(tempfile.mkdtemp(dir=layout.opt, prefix=".staging-"))
    try:
        downloads = stage / "download"
        downloads.mkdir()
        archive, manifest = download_verified(release, assets, downloads)
        unpacked = sum(f["size"] for f in manifest["files"])
        need = 3 * unpacked + 64 * 1024 * 1024
        db = layout.library / "library.sqlite3"
        if db.is_file():
            need += db.stat().st_size * 2
        if free_bytes(layout.opt) < need:
            raise Failure(f"Not enough free disk space; {need // 1024**2} MiB are needed.")
        tree = stage / "tree"
        tree.mkdir()
        extract(archive, manifest, tree)
        if tree_version(tree) != version:
            raise Failure("The archive's code reports a different version than its release.")
        smoke_test(python, tree, stage)
        new_format = tree_format(tree)
        existing = database_format(layout)
        if existing is not None and existing > new_format:
            raise Failure("The library is in a newer format than this version can read. Keep the installed version.")
        require_closed(layout)
        backup = backup_database(layout, version) if installed else None
        layout.versions.mkdir(exist_ok=True)
        target = layout.versions / version
        if target.exists():
            shutil.rmtree(target)
        os.replace(tree, target)
        old = layout.installed()
        set_link(layout.current, f"versions/{version}")
        if old and old != version:
            set_link(layout.previous, f"versions/{old}")
        integrate(layout, python)
        shutil.copy2(Path(__file__), layout.opt / "install.py")
        prune(layout)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    say(f"Installed Lecture Atlas {version}. Start it from the applications menu or with `lecture-atlas`.")
    if installed:
        say(f"Previous version {installed} is kept; roll back with `python3 -I {layout.opt / 'install.py'} --rollback`.")
        if backup:
            say(f"Library backup: {backup}")
    say("Optional, only if you choose: `lecture-atlas --setup-asr` (English transcription; shows sizes first). "
        "Study notes use the cloud provider you select in the app. Nothing was downloaded beyond the app itself.")
    return 0


def tree_version(tree: Path) -> str:
    match = re.search(r'^__version__ = "([^"]+)"$', (tree / "lecture_atlas/__init__.py").read_text(), re.M)
    return match.group(1) if match else ""


def rollback(layout: Layout) -> int:
    current, previous = layout.installed(), layout.link_version(layout.previous)
    if not current or not previous:
        raise Failure("There is no previous version to roll back to.")
    require_closed(layout)
    fmt = database_format(layout)
    if fmt is not None and fmt > tree_format(layout.versions / previous):
        backups = layout.backups
        raise Failure(f"The library was upgraded to a format {previous} cannot read. Rollback is blocked and "
                      f"your data is untouched. Pre-update backups are in {backups}; restore one yourself "
                      "only if you accept losing newer changes.")
    set_link(layout.current, f"versions/{previous}")
    set_link(layout.previous, f"versions/{current}")
    write_state(layout, {**read_state(layout), "version": previous})
    say(f"Rolled back from {current} to {previous}. Your library was not changed.")
    return 0


def uninstall(layout: Layout) -> int:
    if not layout.state.exists() and not layout.launcher.exists() and not layout.versions.exists():
        (layout.opt / ".lock").unlink(missing_ok=True)
        try:
            layout.opt.rmdir()
        except OSError:
            pass
        say("Lecture Atlas is not installed.")
        return 0
    require_closed(layout)
    state = read_state(layout)
    kept = []
    for kind, path in (("launcher", layout.launcher), ("desktop", layout.desktop), ("icon", layout.icon)):
        if not path.exists() and not path.is_symlink():
            continue
        if path.is_file() and not path.is_symlink() and sha256_file(path) == state.get("files", {}).get(kind):
            path.unlink()
        else:
            kept.append(str(path))
    if layout.versions.is_dir():
        for tree in layout.versions.iterdir():
            kept += remove_tree(tree)
    for link in (layout.current, layout.previous):
        if link.is_symlink():
            link.unlink()
    for extra in (layout.state, layout.opt / "install.py", layout.opt / ".lock"):
        extra.unlink(missing_ok=True)
    clean_staging(layout)
    shutil.rmtree(layout.pycache, ignore_errors=True)
    for folder in (layout.versions, layout.opt):
        try:
            folder.rmdir()
        except OSError:
            pass
    say("Removed the app, launcher, menu entry and icon.")
    if kept:
        say("Kept because they were changed or are not ours:\n  " + "\n  ".join(kept))
    say(f"Left untouched: your library, audio, notes, accounts, models and speech setup under {layout.library}, "
        "and all system packages. Sign-ins you saved stay until you disconnect them in the app.")
    return 0


def remove_tree(tree: Path) -> list[str]:
    """Delete the files a version's own inventory lists, if unmodified; report anything else."""
    try:
        inventory = json.loads((tree / "MANIFEST.json").read_text())["files"]
    except (OSError, ValueError, KeyError):
        return [str(tree)]
    kept = []
    for entry in inventory:
        path = tree / entry["path"]
        if path.is_file() and not path.is_symlink() and sha256_file(path) == entry["sha256"]:
            path.unlink()
        elif path.exists() or path.is_symlink():
            kept.append(str(path))
    (tree / "MANIFEST.json").unlink(missing_ok=True)
    # Bytecode caches are generated files, not user data.
    for cache in tree.rglob("__pycache__"):
        shutil.rmtree(cache, ignore_errors=True)
    for root, _dirs, _files in os.walk(tree, topdown=False):
        try:
            Path(root).rmdir()
        except OSError:
            pass
    if tree.exists() and not kept:
        kept.append(str(tree))
    return kept


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="install.py", description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="report the installed and available versions; change nothing")
    parser.add_argument("--version", help="install this exact stable version, e.g. 0.2.0")
    parser.add_argument("--rollback", action="store_true", help="switch back to the kept previous version")
    parser.add_argument("--uninstall", action="store_true", help="remove the app; keeps all your data")
    parser.add_argument("--deps", choices=("prompt", "check"), default="prompt",
                        help="prompt: offer to install missing system packages after confirmation; check: only list them")
    args = parser.parse_args(argv)
    if args.version and not re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", args.version):
        raise Failure("--version must look like 1.2.3.")
    if is_real_root():
        raise Failure("Run this as your own user, not as root.")
    if not (sys.platform == "linux" and os.uname().machine == "x86_64"):
        raise Failure("Only Linux on x86-64 is supported.")
    if sys.version_info < (3, 12):
        raise Failure("Python 3.12 or newer is required; this is " + sys.version.split()[0] + ".")
    layout = Layout()
    # As invoked (/usr/bin/python3), not resolved: a Python minor upgrade must not break the launcher.
    python = os.path.abspath(sys.executable)
    handle = None if args.check else lock(layout)
    try:
        if args.uninstall:
            return uninstall(layout)
        if args.rollback:
            return rollback(layout)
        interactive = sys.stdin.isatty() and sys.stdout.isatty()
        if not ensure_dependencies(python, "check" if args.check else args.deps, interactive, os_release()):
            return 2
        optional_report(python)
        return install(layout, python, args)
    finally:
        if handle:
            handle.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Failure as failure:
        print(f"Stopped: {failure}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("Interrupted; the installed version was not changed.", file=sys.stderr)
        sys.exit(130)
