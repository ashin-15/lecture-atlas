"""Reproducible, allowlisted, model-free application archive."""

import gzip
import hashlib
import io
import json
import subprocess
import tarfile
from pathlib import Path, PurePosixPath

ROOT_FILES = ("CHANGELOG.md", "README.md", "pyproject.toml", "setup-asr")
APP_SUFFIXES = {".py", ".json", ".wav", ".html", ".js", ".css"}
REQUIRED = (
    "CHANGELOG.md",
    "README.md",
    "pyproject.toml",
    "setup-asr",
    "lecture_atlas/__init__.py",
    "lecture_atlas/__main__.py",
    "lecture_atlas/samples/history.json",
    "lecture_atlas/samples/history.wav",
    "lecture_atlas/samples/math.json",
    "lecture_atlas/samples/math.wav",
    "lecture_atlas/web/app.js",
    "lecture_atlas/web/index.html",
    "lecture_atlas/web/style.css",
)
# A model file or oversized blob under the app directory is a mistake, not a feature.
MAX_FILE = 4 * 1024 * 1024
MAX_TOTAL = 8 * 1024 * 1024
MAX_MEMBERS = 200


class ArchiveError(Exception):
    pass


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True
    ).stdout


def archive_name(version: str) -> str:
    return f"lecture-atlas-{version}.tar.gz"


def select_files(root: Path) -> list[str]:
    tracked = [p.decode() for p in _git(root, "ls-files", "-z").split(b"\0") if p]
    chosen = []
    for path in tracked:
        pure = PurePosixPath(path)
        if path in ROOT_FILES:
            chosen.append(path)
        elif pure.parts[0] == "lecture_atlas":
            if pure.suffix not in APP_SUFFIXES or "__pycache__" in pure.parts:
                raise ArchiveError(f"{path} is under lecture_atlas but not an allowed file type")
            chosen.append(path)
    missing = [p for p in REQUIRED if p not in chosen]
    if missing:
        raise ArchiveError(f"required files are missing: {', '.join(missing)}")
    return sorted(chosen)


def build(root: Path, out_dir: Path, version: str) -> dict:
    root = root.resolve()
    if _git(root, "status", "--porcelain").strip():
        raise ArchiveError("the working tree is not clean; commit or remove changes first")
    commit = _git(root, "rev-parse", "HEAD").decode().strip()
    epoch = int(_git(root, "show", "-s", "--format=%ct", "HEAD"))
    modes = {}
    for line in _git(root, "ls-files", "-s", "-z").split(b"\0"):
        if line:
            meta, _, name = line.decode().partition("\t")
            modes[name] = meta.split()[0]
    files, total = [], 0
    for rel in select_files(root):
        path = root / rel
        if modes[rel] not in ("100644", "100755") or path.is_symlink():
            raise ArchiveError(f"{rel} is not a regular file")
        data = path.read_bytes()
        if len(data) > MAX_FILE:
            raise ArchiveError(f"{rel} is {len(data)} bytes; the limit is {MAX_FILE}")
        total += len(data)
        files.append(
            {
                "path": rel,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "mode": "0755" if modes[rel] == "100755" else "0644",
                "_data": data,
            }
        )
    if total > MAX_TOTAL or len(files) > MAX_MEMBERS:
        raise ArchiveError("the archive would exceed its size or member limit")
    manifest = {
        "name": "lecture-atlas",
        "version": version,
        "commit": commit,
        "source_date_epoch": epoch,
        "files": [{k: v for k, v in f.items() if k != "_data"} for f in files],
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode()
    top = f"lecture-atlas-{version}"
    members = [(f"{top}/{f['path']}", f["_data"], int(f["mode"], 8)) for f in files]
    members.append((f"{top}/MANIFEST.json", manifest_bytes, 0o644))
    members.sort()
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / archive_name(version)
    with target.open("wb") as raw:
        # mtime=0 and an empty filename keep the gzip header free of build-time facts.
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as tar:
                for name, data, mode in members:
                    info = tarfile.TarInfo(name)
                    info.size, info.mtime, info.mode = len(data), epoch, mode
                    info.uid = info.gid = 0
                    info.uname = info.gname = ""
                    tar.addfile(info, io.BytesIO(data))
    (out_dir / "MANIFEST.json").write_bytes(manifest_bytes)
    sums = "".join(
        f"{hashlib.sha256((out_dir / n).read_bytes()).hexdigest()}  {n}\n"
        for n in (archive_name(version), "MANIFEST.json")
    )
    (out_dir / "SHA256SUMS").write_text(sums)
    return manifest


def extract(archive: Path, dest: Path) -> Path:
    """Extract after refusing links, devices, absolute or escaping paths; returns the top directory."""
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        tops = {PurePosixPath(m.name).parts[0] for m in members}
        if len(tops) != 1:
            raise ArchiveError("the archive must have exactly one top directory")
        for m in members:
            parts = PurePosixPath(m.name).parts
            if not m.isreg() or m.name.startswith("/") or ".." in parts:
                raise ArchiveError(f"unsafe archive member {m.name!r}")
        tar.extractall(dest, members=members, filter="data")
    return dest / tops.pop()


def verify_assets(assets: Path, version: str) -> tuple[str, dict]:
    """Check the three release assets agree; returns the archive sha256 and manifest."""
    names = (archive_name(version), "MANIFEST.json", "SHA256SUMS")
    for name in names:
        if not (assets / name).is_file():
            raise ArchiveError(f"missing release asset {name}")
    listed = {}
    for line in (assets / "SHA256SUMS").read_text().splitlines():
        digest, _, name = line.partition("  ")
        listed[name] = digest
    if set(listed) != set(names[:2]):
        raise ArchiveError("SHA256SUMS must list exactly the archive and MANIFEST.json")
    for name in names[:2]:
        if hashlib.sha256((assets / name).read_bytes()).hexdigest() != listed[name]:
            raise ArchiveError(f"{name} does not match SHA256SUMS")
    manifest = json.loads((assets / "MANIFEST.json").read_text())
    if manifest.get("version") != version:
        raise ArchiveError("MANIFEST.json names a different version")
    with tarfile.open(assets / names[0], "r:gz") as tar:
        top = f"lecture-atlas-{version}"
        seen = {}
        for m in tar.getmembers():
            if not m.isreg() or not m.name.startswith(top + "/") or ".." in m.name.split("/"):
                raise ArchiveError(f"unexpected archive member {m.name!r}")
            seen[m.name[len(top) + 1 :]] = tar.extractfile(m).read()
    if seen.pop("MANIFEST.json", None) != (assets / "MANIFEST.json").read_bytes():
        raise ArchiveError("the archive's MANIFEST.json differs from the release asset")
    if set(seen) != {f["path"] for f in manifest["files"]}:
        raise ArchiveError("archive files differ from the manifest")
    for entry in manifest["files"]:
        data = seen[entry["path"]]
        if len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ArchiveError(f"{entry['path']} does not match the manifest")
    return listed[names[0]], manifest
