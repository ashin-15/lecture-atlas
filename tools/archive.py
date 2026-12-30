"""Reproducible, allowlisted, model-free application archive."""

import gzip
import hashlib
import io
import json
import subprocess
import tarfile
from pathlib import Path, PurePosixPath

TARGET = "linux-x86_64"
ROOT_FILES = ("CHANGELOG.md", "LICENSE", "README.md", "pyproject.toml", "setup-asr")
EXECUTABLE = ("setup-asr",)
# KaTeX 0.19.1, unmodified: the script, stylesheet, licence and the fonts the stylesheet names.
KATEX_FONTS = (
    "KaTeX_AMS-Regular",
    "KaTeX_Caligraphic-Bold",
    "KaTeX_Caligraphic-Regular",
    "KaTeX_Fraktur-Bold",
    "KaTeX_Fraktur-Regular",
    "KaTeX_Main-Bold",
    "KaTeX_Main-BoldItalic",
    "KaTeX_Main-Italic",
    "KaTeX_Main-Regular",
    "KaTeX_Math-BoldItalic",
    "KaTeX_Math-Italic",
    "KaTeX_SansSerif-Bold",
    "KaTeX_SansSerif-Italic",
    "KaTeX_SansSerif-Regular",
    "KaTeX_Script-Regular",
    "KaTeX_Size1-Regular",
    "KaTeX_Size2-Regular",
    "KaTeX_Size3-Regular",
    "KaTeX_Size4-Regular",
    "KaTeX_Typewriter-Regular",
)
KATEX_FILES = (
    "lecture_atlas/web/katex/LICENSE",
    "lecture_atlas/web/katex/katex.min.css",
    "lecture_atlas/web/katex/katex.min.js",
    *(f"lecture_atlas/web/katex/fonts/{name}.woff2" for name in KATEX_FONTS),
)
# Data is limited to the named samples and web assets: a stray credential or personal recording
# under lecture_atlas must fail the build rather than ship.
DATA_FILES = (
    "lecture_atlas/speech.lock",
    "lecture_atlas/samples/history.json",
    "lecture_atlas/samples/history.wav",
    "lecture_atlas/samples/math.json",
    "lecture_atlas/samples/math.wav",
    "lecture_atlas/web/app.js",
    "lecture_atlas/web/index.html",
    "lecture_atlas/web/lecture-atlas.svg",
    "lecture_atlas/web/style.css",
    *KATEX_FILES,
)
REQUIRED = (
    "CHANGELOG.md",
    "LICENSE",
    "README.md",
    "pyproject.toml",
    "setup-asr",
    "lecture_atlas/__init__.py",
    "lecture_atlas/__main__.py",
    "lecture_atlas/youtube.py",
    "lecture_atlas/samples/history.json",
    "lecture_atlas/samples/history.wav",
    "lecture_atlas/samples/math.json",
    "lecture_atlas/samples/math.wav",
    "lecture_atlas/speech.lock",
    "lecture_atlas/web/app.js",
    "lecture_atlas/web/index.html",
    "lecture_atlas/web/lecture-atlas.svg",
    "lecture_atlas/web/style.css",
    *KATEX_FILES,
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
    return f"lecture-atlas-{version}-{TARGET}.tar.gz"


def select_files(root: Path) -> list[str]:
    tracked = [p.decode() for p in _git(root, "ls-files", "-z").split(b"\0") if p]
    chosen = []
    for path in tracked:
        pure = PurePosixPath(path)
        if path in ROOT_FILES or path in DATA_FILES:
            chosen.append(path)
        elif pure.parts[0] == "lecture_atlas":
            if len(pure.parts) != 2 or pure.suffix != ".py":
                raise ArchiveError(f"{path} is under lecture_atlas but is not an allowed file")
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
        if modes[rel] != ("100755" if rel in EXECUTABLE else "100644") or path.is_symlink():
            raise ArchiveError(f"{rel} must be a regular file with mode {'755' if rel in EXECUTABLE else '644'}")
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
    inventory = {
        "name": "lecture-atlas",
        "version": version,
        "commit": commit,
        "source_date_epoch": epoch,
        "files": [{k: v for k, v in f.items() if k != "_data"} for f in files],
    }
    inventory_bytes = _json(inventory)
    top = f"lecture-atlas-{version}"
    members = [(f"{top}/{f['path']}", f["_data"], int(f["mode"], 8)) for f in files]
    members.append((f"{top}/MANIFEST.json", inventory_bytes, 0o644))
    members.sort()
    out_dir.mkdir(parents=True, exist_ok=True)
    name = archive_name(version)
    target = out_dir / name
    with target.open("wb") as raw:
        # mtime=0 and an empty filename keep the gzip header free of build-time facts.
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=9) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as tar:
                for member, data, mode in members:
                    info = tarfile.TarInfo(member)
                    info.size, info.mtime, info.mode = len(data), epoch, mode
                    info.uid = info.gid = 0
                    info.uname = info.gname = ""
                    tar.addfile(info, io.BytesIO(data))
    blob = target.read_bytes()
    # The archive cannot hold its own digest, so the external manifest describes the finished
    # archive and pins the inside inventory for the installer.
    manifest = {
        "name": "lecture-atlas",
        "version": version,
        "commit": commit,
        "target": TARGET,
        "archive": {"name": name, "size": len(blob), "sha256": hashlib.sha256(blob).hexdigest()},
        "inventory_sha256": hashlib.sha256(inventory_bytes).hexdigest(),
        "files": inventory["files"],
    }
    (out_dir / "MANIFEST.json").write_bytes(_json(manifest))
    sums = "".join(
        f"{hashlib.sha256((out_dir / n).read_bytes()).hexdigest()}  {n}\n"
        for n in (name, "MANIFEST.json")
    )
    (out_dir / "SHA256SUMS").write_text(sums)
    return manifest


def _json(value) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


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
    """Check the three release assets agree; returns the archive sha256 and external manifest."""
    name = archive_name(version)
    names = (name, "MANIFEST.json", "SHA256SUMS")
    for each in names:
        if not (assets / each).is_file():
            raise ArchiveError(f"missing release asset {each}")
    listed = {}
    for line in (assets / "SHA256SUMS").read_text().splitlines():
        digest, _, entry = line.partition("  ")
        listed[entry] = digest
    if set(listed) != set(names[:2]):
        raise ArchiveError("SHA256SUMS must list exactly the archive and MANIFEST.json")
    blob = (assets / name).read_bytes()
    for each in names[:2]:
        if hashlib.sha256((assets / each).read_bytes()).hexdigest() != listed[each]:
            raise ArchiveError(f"{each} does not match SHA256SUMS")
    manifest = json.loads((assets / "MANIFEST.json").read_text())
    if manifest.get("version") != version or manifest.get("target") != TARGET:
        raise ArchiveError("MANIFEST.json names a different version or target")
    if manifest["archive"] != {"name": name, "size": len(blob), "sha256": listed[name]}:
        raise ArchiveError("MANIFEST.json does not describe this archive")
    top = f"lecture-atlas-{version}"
    seen, modes = {}, {}
    with tarfile.open(assets / name, "r:gz") as tar:
        for m in tar.getmembers():
            if not m.isreg() or not m.name.startswith(top + "/") or ".." in m.name.split("/"):
                raise ArchiveError(f"unexpected archive member {m.name!r}")
            seen[m.name[len(top) + 1 :]] = tar.extractfile(m).read()
            modes[m.name[len(top) + 1 :]] = f"{m.mode & 0o777:04o}"
    inner = seen.pop("MANIFEST.json", b"")
    modes.pop("MANIFEST.json", None)
    if hashlib.sha256(inner).hexdigest() != manifest["inventory_sha256"]:
        raise ArchiveError("the archive's inventory differs from the external manifest")
    if json.loads(inner)["files"] != manifest["files"]:
        raise ArchiveError("the archive's file list differs from the external manifest")
    if set(seen) != {f["path"] for f in manifest["files"]}:
        raise ArchiveError("archive files differ from the manifest")
    for entry in manifest["files"]:
        data = seen[entry["path"]]
        if len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise ArchiveError(f"{entry['path']} does not match the manifest")
        if not modes[entry["path"]] == entry["mode"] == ("0755" if entry["path"] in EXECUTABLE else "0644"):
            raise ArchiveError(f"{entry['path']} has the wrong file mode")
    return listed[name], manifest
