"""Explicit, consented setup of the optional English transcription environment.

Runs with plain system Python and only the standard library, from a terminal or as a child process
of the desktop app after the person confirms there; the app never downloads in its own process. It
creates `bin/python` (a uv-managed Python 3.12 environment holding the locked faster-whisper 1.2.1
dependencies) and `base.en/` (four pinned files from the MIT-licensed Systran/faster-whisper-base.en)
under one destination: the checkout's `.venv`, or the installed speech directory.
"""

import argparse
import hashlib
import http.client
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOCK = HERE / "speech.lock"
REPO = "Systran/faster-whisper-base.en"
REVISION = "3d3d5dee26484f91867d81cb899cfcf72b96be6c"
HOSTS = frozenset({"files.pythonhosted.org", "huggingface.co", "us.aws.cdn.hf.co", "cdn-lfs.hf.co",
                   "cdn-lfs-us-1.hf.co", "cdn-lfs-eu-1.hf.co", "cas-bridge.xethub.hf.co"})
# name -> (size, sha256). The sizes sum to the 147,769,510 bytes shown before consent.
FILES = {
    "config.json": (2227, "f3bc3821e9fc76a27bae538e11ae5b677dcdd352b4600429ce7951d398569aeb"),
    "model.bin": (145216508, "2a166925539a16005f14ff328359f9b9adb9dc4fb631bb3b227526862e93e2ef"),
    "tokenizer.json": (2128466, "929c5252409436dce1b38a75d1abbcb5e132d170d8e324e4e04ed915fa2d22df"),
    "vocabulary.txt": (422309, "ff77588746d3a2595d32ab5b69ffd7b95ce2441ac57533cb66fc3eb575a115cf"),
}
# Used only when no uv is installed: the uv project's own x86-64 Linux wheel, as published on PyPI.
UV_VERSION = "0.14.0"
UV_URL = ("https://files.pythonhosted.org/packages/82/2e/71128f4d8235d7d82560f0c9ab305f26880a2122e4402f464dff7aae14f1/"
          f"uv-{UV_VERSION}-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.whl")
UV_BYTES = 17_846_710
UV_SHA256 = "db600d1278ae358b79cad74f956e1e147a9d234303dbf67c2749bb9f0446bb66"
MODEL_BYTES = sum(size for size, _ in FILES.values())
RUNTIME_BYTES = 114_101_695  # sum of the locked wheels for CPython 3.12 on x86-64 Linux
PYTHON_BYTES = 31_010_528  # uv fetches its own Python 3.12 only when none is installed
FREE_BYTES = 1024**3
CHUNK = 1024 * 1024
MAX_REDIRECTS = 5


class SetupError(Exception):
    pass


def default_dest() -> Path:
    env = os.environ.get("LECTURE_ATLAS_SPEECH")
    return Path(env) if env else HERE.parent / ".venv"


def mb(n: int) -> str:
    return f"{n / 1_000_000:.0f} MB"


def find_uv() -> str | None:
    found = shutil.which("uv")
    if not found:
        # An app opened from the applications menu often has a PATH without the folder uv's installer uses.
        local = Path.home() / ".local" / "bin" / "uv"
        if local.is_file() and os.access(local, os.X_OK):
            found = str(local)
    return found


def downloads(dest: Path) -> list[dict]:
    """What setup may fetch here, for the person to read before agreeing."""
    items = []
    if not find_uv():
        items.append({"name": f"uv {UV_VERSION}, the installer for the parts below (removed afterwards)",
                      "size": mb(UV_BYTES), "host": "files.pythonhosted.org", "licence": "MIT or Apache 2.0"})
    if not (dest / "bin/python").is_file():
        items.append({"name": "Python 3.12, only if this computer has none (kept in your uv folder)",
                      "size": mb(PYTHON_BYTES), "host": "releases.astral.sh or github.com",
                      "licence": "Python Software Foundation licence"})
    items.append({"name": "faster-whisper 1.2.1 and the Python packages it needs", "size": mb(RUNTIME_BYTES),
                  "host": "pypi.org and files.pythonhosted.org",
                  "licence": "faster-whisper is MIT; each package has its own open-source licence"})
    items.append({"name": "English speech model base.en", "size": mb(MODEL_BYTES),
                  "host": "huggingface.co and its hf.co download servers", "licence": "MIT"})
    return items


def describe(dest: Path) -> str:
    """The same list in a terminal's words, with what the pins are and what setup needs."""
    listed = "".join(f"  - {item['name']}: about {item['size']} from {item['host']} ({item['licence']})\n"
                     for item in downloads(dest))
    return (
        "Optional English transcription setup (downloads only after you confirm):\n"
        f"{listed}"
        "  Python packages are locked and hash-checked.\n"
        f"  Model: {len(FILES)} files, {MODEL_BYTES:,} bytes from huggingface.co {REPO} at {REVISION[:12]}, "
        "verified by size and SHA-256\n"
        f"  Destination: {dest}\n"
        f"  Free space required: {FREE_BYTES // 1024**3} GiB. Transcription runs offline on the CPU.\n"
        "  Replay copies of imported audio take about 10 MB per recorded hour; FFmpeg with fd "
        "input is needed for audio import.\n"
    )


def _check_host(url: str, loopback: bool) -> None:
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.username or parsed.password:
        raise SetupError("refusing a URL that carries credentials")
    if parsed.scheme == "https" and host in HOSTS:
        return
    if loopback and parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return
    raise SetupError(f"refusing download from {host or '<empty>'}")


class _Redirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, loopback: bool):
        super().__init__()
        self.loopback, self.count = loopback, 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.count += 1
        if self.count > MAX_REDIRECTS:
            raise SetupError("too many redirects")
        target = urllib.parse.urljoin(req.full_url, newurl)
        _check_host(target, self.loopback)
        return urllib.request.Request(target, method="GET")


def _download(url: str, size: int, digest: str, target: Path, loopback: bool, progress) -> None:
    """Download one pinned file to `target`, publishing it only if size and SHA-256 match."""
    name = target.name
    _check_host(url, loopback)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _Redirects(loopback))
    part = target.with_name(name + ".part")
    part.unlink(missing_ok=True)
    hasher, total = hashlib.sha256(), 0
    try:
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "lecture-atlas-setup"}), timeout=60) as r, \
                part.open("wb") as out:
            while chunk := r.read(CHUNK):
                total += len(chunk)
                if total > size:
                    raise SetupError(f"{name} is larger than its pinned size")
                hasher.update(chunk)
                out.write(chunk)
                progress(len(chunk))
        if total != size or hasher.hexdigest() != digest:
            raise SetupError(f"{name} does not match its pinned size and SHA-256")
        os.replace(part, target)
    finally:
        part.unlink(missing_ok=True)


def fetch(name: str, target: Path, base: str, loopback: bool = False, progress=lambda n: None) -> None:
    """Download one pinned model file."""
    size, digest = FILES[name]
    _download(f"{base}/{REPO}/resolve/{REVISION}/{name}", size, digest, target, loopback, progress)


def fetch_uv(folder: Path, loopback: bool = False, progress=lambda n: None) -> str:
    """Put the pinned uv program in `folder` and return its path."""
    if os.uname().machine != "x86_64":
        raise SetupError("install uv (https://docs.astral.sh/uv/), then run this again")
    wheel = folder / "uv.whl"
    _download(UV_URL, UV_BYTES, UV_SHA256, wheel, loopback, progress)
    target = folder / "uv"
    with zipfile.ZipFile(wheel) as archive:
        target.write_bytes(archive.read(f"uv-{UV_VERSION}.data/scripts/uv"))
    target.chmod(0o700)
    return str(target)


def verify_model(model_dir: Path) -> bool:
    for name, (size, digest) in FILES.items():
        path = model_dir / name
        if not path.is_file() or path.is_symlink() or path.stat().st_size != size:
            return False
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            return False
    return True


def _counter(progress, step: str, total: int):
    done = 0
    progress(step, 0, total)

    def add(n: int) -> None:
        nonlocal done
        done += n
        progress(step, done, total)

    return add


def _remove(path: Path) -> None:
    """rmtree that a cancel arriving midway does not leave half done."""
    try:
        shutil.rmtree(path, ignore_errors=True)
    except (KeyboardInterrupt, SystemExit):
        shutil.rmtree(path, ignore_errors=True)
        raise


def run(dest: Path, base: str = "https://huggingface.co", *, run_cmd=subprocess.run, loopback: bool = False,
        progress=lambda step, done=0, total=0: None) -> None:
    parent = dest.parent
    parent.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(parent).free
    if free < FREE_BYTES:
        raise SetupError(f"{free // 1024**2} MiB free; {FREE_BYTES // 1024**2} MiB are required")
    created = not dest.exists()
    try:
        _install(dest, base, run_cmd, loopback, progress)
    except (KeyboardInterrupt, SystemExit):
        # Cancelled: leave nothing this run made. A failure keeps it, so another try has less to fetch.
        if created:
            _remove(dest)
        raise


def _install(dest: Path, base: str, run_cmd, loopback: bool, progress) -> None:
    tools = Path(tempfile.mkdtemp(prefix=".uv-", dir=dest.parent))
    try:
        uv, options = find_uv(), {}
        if not uv:
            uv = fetch_uv(tools, loopback, _counter(progress, "uv", UV_BYTES))
            # A fetched uv is removed afterwards, so its download cache goes with it.
            options = {"env": {**os.environ, "UV_CACHE_DIR": str(tools / "cache")}}
        if not (dest / "bin/python").is_file():
            progress("python")
            run_cmd([uv, "venv", "--python", "3.12", str(dest)], check=True, **options)
        progress("packages")
        run_cmd([uv, "pip", "install", "--python", str(dest / "bin/python"), "--require-hashes",
                 "--no-deps", "-r", str(LOCK)], check=True, **options)
    finally:
        _remove(tools)
    model = dest / "base.en"
    if verify_model(model):
        return
    # Download beside the destination and swap in only a complete, verified set.
    stage = dest / ".base.en.partial"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    try:
        add = _counter(progress, "model", sum(size for size, _ in FILES.values()))
        for name in FILES:
            fetch(name, stage / name, base, loopback, add)
        shutil.rmtree(model, ignore_errors=True)
        os.replace(stage, model)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _emit(step: str, done: int = 0, total: int = 0) -> None:
    print("@progress " + json.dumps({"step": step, "done": done, "total": total}), flush=True)


def _follow_parent() -> None:
    """The app holds our stdin open; when it goes away, however it goes, stop this process group."""

    def stop(*_):
        # A second signal would interrupt the cleanup the first one started.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        raise SystemExit(130)

    def watch():
        while os.read(0, 1024):
            pass
        os.killpg(0, signal.SIGTERM)

    signal.signal(signal.SIGTERM, stop)
    if os.getpgrp() == os.getpid():
        threading.Thread(target=watch, daemon=True).start()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dest", type=Path, default=None)
    parser.add_argument("--yes", action="store_true", help="confirm the downloads shown above")
    parser.add_argument("--check", action="store_true", help="only report what exists")
    parser.add_argument("--progress", action="store_true", help=argparse.SUPPRESS)  # for the desktop app
    args = parser.parse_args(argv)
    if args.progress:
        _follow_parent()
    dest = (args.dest or default_dest()).resolve()
    print(describe(dest))
    ready = (dest / "bin/python").is_file() and verify_model(dest / "base.en")
    if args.check:
        print("Status:", "ready" if ready else "not set up")
        return 0 if ready else 1
    if ready:
        print("Already set up and verified; nothing to download.")
        return 0
    if not args.yes:
        if not sys.stdin.isatty():
            print("Not confirmed. Run again in a terminal, or pass --yes to accept these downloads.", file=sys.stderr)
            return 2
        if input("Download and install these now? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Nothing was downloaded.")
            return 2
    try:
        run(dest, **({"progress": _emit} if args.progress else {}))
    except subprocess.CalledProcessError:
        print("Setup stopped: uv could not finish installing.", file=sys.stderr)
        return 1
    except (SetupError, OSError, http.client.HTTPException) as error:
        print(f"Setup stopped: {error}", file=sys.stderr)
        return 1
    print("Done. Transcription now runs offline.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
