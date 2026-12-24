"""One-click removal of Gemma files left by earlier versions; nothing here runs unless the person asks."""

from __future__ import annotations

import os
from pathlib import Path

MODEL_DIR = ("models", "gemma-4")
CONFIG_NAMES = ("gemma_config.json", "gemma_candidate.json", "gemma_verification.json")


def _targets(directory: Path) -> tuple[Path, ...]:
    return (directory.joinpath(*MODEL_DIR), *(directory / name for name in CONFIG_NAMES))


def _size(path: Path) -> int:
    """Bytes under path; symbolic links count as the link itself and are never followed."""
    if path.is_symlink():
        return 0
    if path.is_file():
        return path.stat().st_size
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            child = Path(root, name)
            if not child.is_symlink():
                try:
                    total += child.stat().st_size
                except OSError:
                    pass
    return total


def gemma_files_status(directory: Path) -> dict:
    found = [p for p in _targets(directory) if p.exists() or p.is_symlink()]
    return {"present": bool(found), "bytes": sum(_size(p) for p in found)}


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
        return
    for root, dirs, files in os.walk(path, topdown=False, followlinks=False):
        for name in files:
            Path(root, name).unlink()
        for name in dirs:
            child = Path(root, name)
            child.unlink() if child.is_symlink() else child.rmdir()
    path.rmdir()


def delete_gemma_files(directory: Path) -> int:
    """Delete the downloaded model folder and saved pair settings; returns the bytes freed."""
    freed = 0
    for target in _targets(directory):
        if not (target.exists() or target.is_symlink()):
            continue
        freed += _size(target)
        _remove(target)
    models = directory / MODEL_DIR[0]
    try:
        models.rmdir()
    except OSError:
        pass
    return freed
