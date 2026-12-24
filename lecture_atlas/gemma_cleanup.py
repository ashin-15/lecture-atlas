"""One-click removal of Gemma files left by earlier versions; nothing here runs unless the person asks."""

from __future__ import annotations

import os
import stat
from pathlib import Path

MODEL_DIR = ("models", "gemma-4")
CONFIG_NAMES = ("gemma_config.json", "gemma_candidate.json", "gemma_verification.json")


def _kind(path: Path) -> str:
    """'absent', 'dir', 'file' or 'other'; a symbolic link is always 'other' and never followed."""
    try:
        mode = os.lstat(path).st_mode
    except FileNotFoundError:
        return "absent"
    if stat.S_ISDIR(mode):
        return "dir"
    if stat.S_ISREG(mode):
        return "file"
    return "other"


def _plan(directory: Path) -> tuple[list[Path], list[str]]:
    """Managed paths that are safe to remove, and the names of entries that are not what this app wrote."""
    safe: list[Path] = []
    unexpected: list[str] = []
    models = directory / MODEL_DIR[0]
    models_kind = _kind(models)
    if models_kind == "other":
        unexpected.append(MODEL_DIR[0])
    elif models_kind == "dir":
        model = directory.joinpath(*MODEL_DIR)
        model_kind = _kind(model)
        if model_kind == "dir":
            safe.append(model)
        elif model_kind != "absent":
            unexpected.append("/".join(MODEL_DIR))
    elif models_kind == "file":
        unexpected.append(MODEL_DIR[0])
    for name in CONFIG_NAMES:
        kind = _kind(directory / name)
        if kind == "file":
            safe.append(directory / name)
        elif kind != "absent":
            unexpected.append(name)
    return safe, unexpected


def _size(path: Path) -> int:
    if _kind(path) == "file":
        return os.lstat(path).st_size
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            try:
                total += os.lstat(Path(root, name)).st_size if _kind(Path(root, name)) == "file" else 0
            except OSError:
                pass
    return total


def gemma_files_status(directory: Path) -> dict:
    safe, unexpected = _plan(directory)
    return {"present": bool(safe or unexpected), "bytes": sum(_size(p) for p in safe), "unexpected": unexpected}


def _remove(path: Path) -> None:
    if _kind(path) == "file":
        path.unlink()
        return
    for root, dirs, files in os.walk(path, topdown=False, followlinks=False):
        for name in files:
            Path(root, name).unlink()
        for name in dirs:
            child = Path(root, name)
            child.unlink() if _kind(child) == "other" else child.rmdir()
    path.rmdir()


def delete_gemma_files(directory: Path) -> int:
    """Delete the downloaded model folder and saved pair settings; returns the bytes freed.

    Anything at a managed path that is not a plain file or folder (a link, for example) stops the whole
    deletion before any file is touched, so nothing outside the managed files can be removed.
    """
    safe, unexpected = _plan(directory)
    if unexpected:
        raise ValueError(
            "Nothing was deleted. These entries are not plain Gemma files, so remove them yourself if you want them gone: "
            + ", ".join(unexpected)
        )
    freed = 0
    for target in safe:
        freed += _size(target)
        _remove(target)
    try:
        (directory / MODEL_DIR[0]).rmdir()
    except OSError:
        pass
    return freed
