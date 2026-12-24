"""Explicit, consented setup of the optional English transcription environment.

Runs with plain system Python and only the standard library, never inside the desktop app. It
creates `bin/python` (a uv-managed Python 3.12 environment holding the locked faster-whisper 1.2.1
dependencies) and `base.en/` (four pinned files from the MIT-licensed Systran/faster-whisper-base.en)
under one destination: the checkout's `.venv`, or the installed speech directory.
"""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOCK = HERE / "speech.lock"
REPO = "Systran/faster-whisper-base.en"
REVISION = "3d3d5dee26484f91867d81cb899cfcf72b96be6c"
HOSTS = frozenset({"huggingface.co", "us.aws.cdn.hf.co", "cdn-lfs.hf.co", "cdn-lfs-us-1.hf.co",
                   "cdn-lfs-eu-1.hf.co", "cas-bridge.xethub.hf.co"})
# name -> (size, sha256). The sizes sum to the 147,769,510 bytes shown before consent.
FILES = {
    "config.json": (2227, "f3bc3821e9fc76a27bae538e11ae5b677dcdd352b4600429ce7951d398569aeb"),
    "model.bin": (145216508, "2a166925539a16005f14ff328359f9b9adb9dc4fb631bb3b227526862e93e2ef"),
    "tokenizer.json": (2128466, "929c5252409436dce1b38a75d1abbcb5e132d170d8e324e4e04ed915fa2d22df"),
    "vocabulary.txt": (422309, "ff77588746d3a2595d32ab5b69ffd7b95ce2441ac57533cb66fc3eb575a115cf"),
}
MODEL_BYTES = sum(size for size, _ in FILES.values())
RUNTIME_BYTES = 114_101_695  # sum of the locked wheels for CPython 3.12 on x86-64 Linux
PYTHON_BYTES = 40_000_000  # uv fetches its own Python 3.12 only when none is installed (estimate)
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


def describe(dest: Path) -> str:
    return (
        "Optional English transcription setup (explicit; the app itself never downloads this):\n"
        f"  Python packages: about {mb(RUNTIME_BYTES)} from PyPI via uv, locked and hash-checked "
        f"(faster-whisper 1.2.1, plus about {mb(PYTHON_BYTES)} if uv must fetch Python 3.12)\n"
        f"  Model: {len(FILES)} files, {MODEL_BYTES:,} bytes ({mb(MODEL_BYTES)}), MIT licence, "
        f"from huggingface.co {REPO} at {REVISION[:12]}, verified by size and SHA-256\n"
        f"  Destination: {dest}\n"
        f"  Free space required: {FREE_BYTES // 1024**3} GiB. Transcription runs offline on the CPU.\n"
        "  Replay copies of imported audio take about 115 MB per recorded hour; FFmpeg with fd "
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


def fetch(name: str, target: Path, base: str, loopback: bool = False) -> None:
    """Download one pinned file to `target`, publishing it only if size and SHA-256 match."""
    size, digest = FILES[name]
    url = f"{base}/{REPO}/resolve/{REVISION}/{name}"
    _check_host(url, loopback)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _Redirects(loopback))
    part = target.with_name(target.name + ".part")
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
        if total != size or hasher.hexdigest() != digest:
            raise SetupError(f"{name} does not match its pinned size and SHA-256")
        os.replace(part, target)
    finally:
        part.unlink(missing_ok=True)


def verify_model(model_dir: Path) -> bool:
    for name, (size, digest) in FILES.items():
        path = model_dir / name
        if not path.is_file() or path.is_symlink() or path.stat().st_size != size:
            return False
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            return False
    return True


def run(dest: Path, base: str = "https://huggingface.co", *, run_cmd=subprocess.run, loopback: bool = False) -> None:
    uv = shutil.which("uv")
    if not uv:
        raise SetupError("uv is required (https://docs.astral.sh/uv/); install it, then run this again")
    parent = dest.parent
    parent.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(parent).free
    if free < FREE_BYTES:
        raise SetupError(f"{free // 1024**2} MiB free; {FREE_BYTES // 1024**2} MiB are required")
    if not (dest / "bin/python").is_file():
        run_cmd([uv, "venv", "--python", "3.12", str(dest)], check=True)
    run_cmd([uv, "pip", "install", "--python", str(dest / "bin/python"), "--require-hashes",
             "--no-deps", "-r", str(LOCK)], check=True)
    model = dest / "base.en"
    if verify_model(model):
        return
    # Download beside the destination and swap in only a complete, verified set.
    stage = dest / ".base.en.partial"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    try:
        for name in FILES:
            fetch(name, stage / name, base, loopback)
        shutil.rmtree(model, ignore_errors=True)
        os.replace(stage, model)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dest", type=Path, default=None)
    parser.add_argument("--yes", action="store_true", help="confirm the downloads shown above")
    parser.add_argument("--check", action="store_true", help="only report what exists")
    args = parser.parse_args(argv)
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
        run(dest)
    except (SetupError, subprocess.CalledProcessError, OSError) as error:
        print(f"Setup stopped: {error}", file=sys.stderr)
        return 1
    print("Done. Transcription now runs offline.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
