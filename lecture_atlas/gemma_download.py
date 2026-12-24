"""Pinned, resumable, integrity-verified in-app downloader for Google Gemma 4 E4B IT QAT Q4_0."""

from __future__ import annotations

import fcntl
import hashlib
import http.client
import json
import os
import re
import shutil
import stat
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock
from typing import Callable
from uuid import uuid4

from .vault import _atomic_write_private

GEMMA_E4B_DISPLAY_NAME = "Google Gemma 4 E4B IT QAT Q4_0"
GEMMA_E4B_REPO = "google/gemma-4-E4B-it-qat-q4_0-gguf"
GEMMA_E4B_REVISION = "4b4a2c1d584be7264f87aac328a1bc739ce81b6c"
GEMMA_E4B_LICENSE = "Apache 2.0"
GEMMA_E4B_HOST = "huggingface.co"
GEMMA_E4B_MODEL_LABEL = f"{GEMMA_E4B_DISPLAY_NAME} (managed · {GEMMA_E4B_REVISION[:8]})"
FREE_SPACE_BUFFER_BYTES = 1024 * 1024 * 1024  # 1 GiB
MAX_REDIRECTS = 5
STREAM_CHUNK_BYTES = 1024 * 1024  # 1 MiB

# Reviewed Hugging Face Hub delivery hosts for the pinned public repository.
ALLOWED_REDIRECT_HOSTS = frozenset(
    {
        "huggingface.co",
        "us.aws.cdn.hf.co",
        "cdn-lfs.hf.co",
        "cdn-lfs-us-1.hf.co",
        "cdn-lfs-eu-1.hf.co",
        "cas-bridge.xethub.hf.co",
    }
)
_FORWARDED_REDIRECT_HEADERS = frozenset({"user-agent", "range", "if-range"})


@dataclass(frozen=True)
class ManifestFile:
    role: str
    filename: str
    size_bytes: int
    sha256: str

    def resolve_url(self, *, base_url: str = "") -> str:
        if base_url:
            return f"{base_url.rstrip('/')}/{self.filename}"
        return (
            f"https://{GEMMA_E4B_HOST}/{GEMMA_E4B_REPO}/resolve/"
            f"{GEMMA_E4B_REVISION}/{self.filename}"
        )


GEMMA_E4B_FILES: tuple[ManifestFile, ...] = (
    ManifestFile(
        role="model",
        filename="gemma-4-E4B_q4_0-it.gguf",
        size_bytes=5154941280,
        sha256="676c35070db6dbe52f93e9c864ee0fba4eddea94b9c875d9cb10daff453fbaee",
    ),
    ManifestFile(
        role="mmproj",
        filename="gemma-4-E4B-it-mmproj.gguf",
        size_bytes=991552256,
        sha256="7498a37cb619e55f2fcf87eb931f56e99389ed6d432e4c5c66110694c0d65578",
    ),
)
GEMMA_E4B_TOTAL_BYTES = sum(f.size_bytes for f in GEMMA_E4B_FILES)

_PRIVACY_NOTE = (
    "Hugging Face sees the model download request and your network address. "
    "No credentials, recordings, transcripts, or notes are ever sent."
)
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+)$", re.IGNORECASE)
_URL_SCRUB_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class GemmaDownloadError(RuntimeError):
    """Bounded, URL-scrubbed error raised during Gemma 4 E4B download or verification."""


def sanitize_url(url: str) -> str:
    """Strip query strings, fragments, and userinfo so signed URLs are never logged."""
    try:
        parsed = urllib.parse.urlsplit(str(url))
        host = parsed.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{host}{port}{parsed.path}"
    except ValueError:
        return "<redacted-url>"


def scrub_download_error(message: object) -> str:
    cleaned = _URL_SCRUB_RE.sub(lambda m: sanitize_url(m.group(0)), str(message))
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > 280:
        cleaned = cleaned[:279] + "…"
    return cleaned


def _validate_filename(name: str) -> str:
    if not name or name in (".", "..") or "/" in name or "\\" in name or not _SAFE_NAME_RE.fullmatch(name):
        raise GemmaDownloadError(f"Unsafe manifest filename: {name!r}.")
    return name


def _check_no_symlink_components(path: Path, *, stop_at: Path | None = None) -> None:
    current = path
    while True:
        if current.is_symlink():
            raise GemmaDownloadError(f"Refusing to use symlinked path: {current.name}.")
        if stop_at is not None and current == stop_at:
            break
        if current.parent == current:
            break
        current = current.parent


def _ensure_private_dir(path: Path, *, base: Path) -> Path:
    _check_no_symlink_components(path, stop_at=base)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise GemmaDownloadError(f"Managed directory is not a safe directory: {path.name}.")
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def _validate_regular_single_link(path: Path, *, label: str) -> os.stat_result:
    """Reject symlinks, FIFOs, devices, directories, and hard-linked files."""
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise GemmaDownloadError(f"Refusing unsafe file for {label}: {path.name}.") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise GemmaDownloadError(f"Refusing non-regular file for {label}: {path.name}.")
        if info.st_nlink != 1:
            raise GemmaDownloadError(f"Refusing hard-linked file for {label}: {path.name}.")
        return info
    finally:
        os.close(fd)


def _open_safe_write_fd(path: Path, *, append: bool) -> int:
    """Open a regular single-link file without following symlinks or blocking on FIFOs."""
    flags = os.O_WRONLY | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(path, flags, 0o600)
    except OSError as exc:
        raise GemmaDownloadError(f"Refusing unsafe staging file: {path.name}.") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise GemmaDownloadError(f"Refusing non-regular staging file: {path.name}.")
        if info.st_nlink != 1:
            raise GemmaDownloadError(f"Refusing hard-linked staging file: {path.name}.")
        # Only truncate or seek after verifying the opened inode is regular and unshared.
        if append:
            os.lseek(fd, 0, os.SEEK_END)
        else:
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
        return fd
    except Exception:
        os.close(fd)
        raise


def _validate_target_url(
    url: str,
    *,
    allowed_hosts: frozenset[str],
    allow_http_loopback: bool = False,
) -> urllib.parse.SplitResult:
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.username or parsed.password:
        raise GemmaDownloadError("Refusing URL containing embedded credentials.")
    if host not in allowed_hosts:
        raise GemmaDownloadError(
            f"Refusing download host '{host or '<empty>'}'. Only reviewed Hugging Face delivery hosts are allowed."
        )
    if parsed.scheme == "https":
        return parsed
    if allow_http_loopback and parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1"):
        return parsed
    raise GemmaDownloadError(f"Refusing non-HTTPS download scheme '{parsed.scheme or '<empty>'}'.")


class _RestrictedRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, allowed_hosts: frozenset[str], allow_http_loopback: bool = False):
        super().__init__()
        self.allowed_hosts = allowed_hosts
        self.allow_http_loopback = allow_http_loopback
        self.redirect_count = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self.redirect_count += 1
        if self.redirect_count > MAX_REDIRECTS:
            raise GemmaDownloadError("Refusing download: exceeded maximum redirect limit.")
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_target_url(
            resolved,
            allowed_hosts=self.allowed_hosts,
            allow_http_loopback=self.allow_http_loopback,
        )
        # Drop original Host and any unrelated headers so urllib derives Host from the target URL.
        new_headers = {
            k: v
            for k, v in req.header_items()
            if k.lower() in _FORWARDED_REDIRECT_HEADERS
        }
        return urllib.request.Request(resolved, headers=new_headers, method="GET")


def _build_opener(
    *,
    allowed_hosts: frozenset[str],
    allow_http_loopback: bool = False,
) -> urllib.request.OpenerDirector:
    redirect_handler = _RestrictedRedirectHandler(
        allowed_hosts=allowed_hosts,
        allow_http_loopback=allow_http_loopback,
    )
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), redirect_handler)


def _disk_free_bytes(target_dir: Path) -> int:
    probe = target_dir
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return int(shutil.disk_usage(probe).free)
    except OSError:
        return 0


def _dir_is_writable(target_dir: Path) -> bool:
    probe = target_dir
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return probe.is_dir() and os.access(probe, os.W_OK | os.X_OK)


def _compute_file_sha256(path: Path, cancel_event: Event | None = None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            if cancel_event and cancel_event.is_set():
                raise GemmaDownloadError("Cancelled during integrity verification.")
            chunk = handle.read(STREAM_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _write_state_atomic(path: Path, payload: dict) -> None:
    _atomic_write_private(path, json.dumps(payload, indent=2, sort_keys=True))


def _read_state(path: Path, *, stop_at: Path | None = None) -> dict:
    try:
        _check_no_symlink_components(path, stop_at=stop_at)
    except GemmaDownloadError:
        return {}
    if not path.exists():
        return {}
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError:
        return {}
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return {}
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            data = json.loads(handle.read())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}
    finally:
        if fd >= 0:
            os.close(fd)


def _safe_file_size(path: Path) -> int:
    try:
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return 0
        return int(info.st_size)
    except OSError:
        return 0


class GemmaDownloader:
    """Manages safe, pinned, resumable downloading and atomic publication of Gemma 4 E4B QAT."""

    def __init__(
        self,
        data_dir: Path,
        *,
        manifest: tuple[ManifestFile, ...] = GEMMA_E4B_FILES,
        revision: str = GEMMA_E4B_REVISION,
        base_url: str = "",
        allowed_hosts: frozenset[str] = ALLOWED_REDIRECT_HOSTS,
        allow_http_loopback: bool = False,
        buffer_bytes: int = FREE_SPACE_BUFFER_BYTES,
        timeout: float = 30.0,
        chunk_bytes: int = STREAM_CHUNK_BYTES,
        free_space_fn: Callable[[Path], int] = _disk_free_bytes,
    ):
        self.data_dir = Path(data_dir)
        self.manifest = tuple(manifest)
        self.revision = revision
        self.base_url = base_url
        self.allowed_hosts = frozenset(h.lower() for h in allowed_hosts)
        self.allow_http_loopback = allow_http_loopback
        self.buffer_bytes = int(buffer_bytes)
        self.timeout = float(timeout)
        self.chunk_bytes = int(chunk_bytes)
        self._free_space_fn = free_space_fn
        self._mem_lock = Lock()
        self._busy = False
        self._active_state = ""
        self._active_error = ""
        self._active_progress: dict[str, dict] = {}
        self.root_dir = self.data_dir / "models" / "gemma-4"
        self.dest_dir = self.root_dir / self.revision
        # Keep staging and lock outside dest_dir so the published directory swaps in one rename.
        self.staging_dir = self.root_dir / f".staging-{self.revision}"
        self.state_path = self.staging_dir / "download_state.json"
        self.lock_path = self.root_dir / f".{self.revision}.install.lock"

    def _total_bytes(self) -> int:
        return sum(f.size_bytes for f in self.manifest)

    def _final_path(self, item: ManifestFile) -> Path:
        return self.dest_dir / _validate_filename(item.filename)

    def _part_path(self, item: ManifestFile) -> Path:
        return self.staging_dir / f"{_validate_filename(item.filename)}.part"

    @contextmanager
    def _install_lock(self):
        with self._mem_lock:
            if self._busy:
                raise GemmaDownloadError("A Gemma 4 E4B download is already in progress.")
            self._busy = True
        lock_fd = None
        try:
            _ensure_private_dir(self.root_dir, base=self.data_dir)
            _check_no_symlink_components(self.lock_path, stop_at=self.data_dir)
            flags = os.O_CREAT | os.O_RDWR
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            lock_fd = os.open(self.lock_path, flags, 0o600)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise GemmaDownloadError("Another Lecture Atlas process is already installing Gemma 4 E4B.") from exc
            yield
        finally:
            if lock_fd is not None:
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_UN)
                finally:
                    os.close(lock_fd)
            with self._mem_lock:
                self._busy = False

    def verify_installed_integrity(self, cancel_event: Event | None = None) -> tuple[bool, str]:
        """Verify published pair has safe paths, exact manifest lengths, and matching SHA-256."""
        if not self.manifest:
            return False, "Manifest is empty."
        try:
            _check_no_symlink_components(self.dest_dir, stop_at=self.data_dir)
        except GemmaDownloadError as exc:
            return False, str(exc)
        if not self.dest_dir.is_dir():
            return False, "Managed model directory does not exist."
        for item in self.manifest:
            path = self._final_path(item)
            try:
                _check_no_symlink_components(path, stop_at=self.data_dir)
                info = _validate_regular_single_link(path, label=item.filename)
            except GemmaDownloadError as exc:
                return False, str(exc)
            if info.st_size != item.size_bytes:
                return False, f"Size mismatch for {item.filename}: expected {item.size_bytes}, got {info.st_size}."
            actual_sha = _compute_file_sha256(path, cancel_event=cancel_event)
            if actual_sha.lower() != item.sha256.lower():
                return False, f"Integrity check failed for {item.filename}: SHA-256 did not match the pinned manifest."
        return True, ""

    def is_installed(self) -> bool:
        """Fast size-and-link check for UI status; loaders call verify_installed_integrity."""
        try:
            _check_no_symlink_components(self.dest_dir, stop_at=self.data_dir)
        except GemmaDownloadError:
            return False
        if not self.dest_dir.is_dir():
            return False
        for item in self.manifest:
            path = self._final_path(item)
            if path.is_symlink() or _safe_file_size(path) != item.size_bytes:
                return False
        return bool(self.manifest)

    def managed_paths(self) -> dict[str, str]:
        try:
            _check_no_symlink_components(self.dest_dir, stop_at=self.data_dir)
        except GemmaDownloadError:
            return {}
        if not self.dest_dir.is_dir():
            return {}
        out: dict[str, str] = {}
        for item in self.manifest:
            path = self._final_path(item)
            try:
                _check_no_symlink_components(path, stop_at=self.data_dir)
                _validate_regular_single_link(path, label=item.filename)
                out[item.role] = str(path)
            except GemmaDownloadError:
                return {}
        return out

    def status(self, *, llama_server_bin: str = "") -> dict:
        server_bin = llama_server_bin.strip() or (shutil.which("llama-server") or "")
        launcher_ok = bool(server_bin) and Path(server_bin).is_file() and os.access(server_bin, os.X_OK)
        installed = self.is_installed()
        total_bytes = self._total_bytes()
        saved_state = _read_state(self.state_path, stop_at=self.data_dir)
        raw_files = saved_state.get("files") if saved_state.get("revision") == self.revision else None
        saved_files = raw_files if isinstance(raw_files, dict) else {}
        integrity_failed = (
            saved_state.get("revision") == self.revision
            and bool(saved_state.get("integrity_failed"))
        )
        integrity_error = str(saved_state.get("integrity_error", "")) if integrity_failed else ""
        if integrity_failed:
            installed = False

        files_progress: list[dict] = []
        downloaded_bytes = 0
        has_partials = False
        for item in self.manifest:
            if installed:
                got = item.size_bytes
                fstatus = "complete"
            else:
                part = self._part_path(item)
                got = min(item.size_bytes, _safe_file_size(part))
                if got > 0:
                    has_partials = True
                fstatus = "partial" if got > 0 else "pending"
            with self._mem_lock:
                live = self._active_progress.get(item.filename)
                if live and self._busy:
                    got = int(live.get("downloaded_bytes", got))
                    fstatus = str(live.get("status", fstatus))
            downloaded_bytes += got
            f_meta = saved_files.get(item.filename)
            saved_val = str(f_meta.get("validator", "")) if isinstance(f_meta, dict) else ""
            files_progress.append(
                {
                    "role": item.role,
                    "filename": item.filename,
                    "downloaded_bytes": got,
                    "total_bytes": item.size_bytes,
                    "sha256": item.sha256,
                    "status": fstatus,
                    "validator": saved_val,
                }
            )

        remaining_bytes = 0 if installed else max(0, total_bytes - downloaded_bytes)
        required_bytes = 0 if installed else remaining_bytes + self.buffer_bytes
        free_bytes = self._free_space_fn(self.root_dir)
        writable_ok = _dir_is_writable(self.root_dir)
        space_ok = installed or (free_bytes >= required_bytes)

        with self._mem_lock:
            if self._busy and self._active_state:
                state = self._active_state
                error = integrity_error
            elif self._active_state == "failed":
                state = "failed"
                error = self._active_error or integrity_error
            elif integrity_failed:
                state = "paused" if has_partials else "failed"
                error = integrity_error or str(saved_state.get("error", ""))
            elif installed:
                state = "downloaded"
                error = ""
            elif saved_state.get("state") in ("paused", "failed") and saved_state.get("revision") == self.revision:
                state = str(saved_state["state"])
                error = str(saved_state.get("error", ""))
            elif has_partials:
                state = "paused"
                error = ""
            else:
                state = "not_installed"
                error = ""

        paths = self.managed_paths() if installed else {}
        return {
            "manifest": {
                "display_name": GEMMA_E4B_DISPLAY_NAME,
                "repo": GEMMA_E4B_REPO,
                "revision": self.revision,
                "license": GEMMA_E4B_LICENSE,
                "host": GEMMA_E4B_HOST,
                "total_bytes": total_bytes,
                "buffer_bytes": self.buffer_bytes,
                "files": [
                    {
                        "role": f.role,
                        "filename": f.filename,
                        "size_bytes": f.size_bytes,
                        "sha256": f.sha256,
                    }
                    for f in self.manifest
                ],
            },
            "destination_dir": str(self.dest_dir),
            "staging_dir": str(self.staging_dir),
            "free_bytes": free_bytes,
            "remaining_bytes": remaining_bytes,
            "required_bytes": required_bytes,
            "space_ok": space_ok,
            "writable_ok": writable_ok,
            "launcher_ok": launcher_ok,
            "server_binary": server_bin if launcher_ok else "",
            "state": state,
            "error": error,
            "integrity_failed": integrity_failed,
            "installed": installed,
            "has_partials": has_partials,
            "downloaded_bytes": downloaded_bytes,
            "total_bytes": total_bytes,
            "files_progress": files_progress,
            "model_path": paths.get("model", ""),
            "mmproj_path": paths.get("mmproj", ""),
            "privacy_note": _PRIVACY_NOTE,
        }

    def _emit_progress(
        self,
        callback: Callable[[dict], None] | None,
        *,
        state: str,
        current_file: str = "",
        file_downloaded: int = 0,
        file_total: int = 0,
        overall_downloaded: int = 0,
        message: str = "",
    ) -> None:
        if callback is None:
            return
        callback(
            {
                "state": state,
                "current_file": current_file,
                "file_downloaded": file_downloaded,
                "file_total": file_total,
                "downloaded_bytes": overall_downloaded,
                "total_bytes": self._total_bytes(),
                "message": message,
            }
        )

    def record_integrity_failure(self, reason: str) -> None:
        clean = scrub_download_error(reason)
        try:
            _ensure_private_dir(self.staging_dir, base=self.data_dir)
            state = _read_state(self.state_path, stop_at=self.data_dir)
            state.update(
                {
                    "revision": self.revision,
                    "state": "failed",
                    "integrity_failed": True,
                    "integrity_error": clean,
                    "error": clean,
                }
            )
            if not isinstance(state.get("files"), dict):
                state["files"] = {}
            _write_state_atomic(self.state_path, state)
        except (GemmaDownloadError, OSError):
            pass
        with self._mem_lock:
            self._active_state = "failed"
            self._active_error = clean

    def _publish_staged_pair(self, ready_dir: Path) -> None:
        """Atomically swap the complete verified pair directory into dest_dir."""
        backup_dir = None
        allowed_names = {item.filename for item in self.manifest}
        existing_entries: list[Path] = []
        if self.dest_dir.exists() or self.dest_dir.is_symlink():
            _check_no_symlink_components(self.dest_dir, stop_at=self.data_dir)
            if not self.dest_dir.is_dir():
                raise GemmaDownloadError(
                    f"Refusing to replace {self.dest_dir.name}: destination is not a directory."
                )
            for entry in self.dest_dir.iterdir():
                if entry.name not in allowed_names:
                    raise GemmaDownloadError(
                        f"Refusing to replace {self.dest_dir.name}: contains unexpected entry '{entry.name}'."
                    )
                _validate_regular_single_link(entry, label=entry.name)
                existing_entries.append(entry)
            backup_dir = self.root_dir / f".replaced-{self.revision}-{uuid4().hex[:8]}"
            os.replace(self.dest_dir, backup_dir)
        try:
            os.replace(ready_dir, self.dest_dir)
        except Exception:
            if backup_dir is not None and backup_dir.exists():
                try:
                    os.replace(backup_dir, self.dest_dir)
                except OSError:
                    pass
            raise
        if backup_dir is not None:
            for item in self.manifest:
                old_file = backup_dir / _validate_filename(item.filename)
                if old_file.exists() and not old_file.is_symlink():
                    try:
                        old_file.unlink()
                    except OSError:
                        pass
            try:
                backup_dir.rmdir()
            except OSError:
                pass

    def _clear_integrity_failure(self) -> None:
        if not self.state_path.exists():
            return
        state = _read_state(self.state_path, stop_at=self.data_dir)
        if not state or not state.get("integrity_failed"):
            return
        state.pop("integrity_failed", None)
        state.pop("integrity_error", None)
        if state.get("state") == "failed":
            state["state"] = "paused" if state.get("files") else ""
            state["error"] = ""
        if not state.get("files"):
            if self.state_path.exists() and not self.state_path.is_symlink():
                self.state_path.unlink(missing_ok=True)
            try:
                self.staging_dir.rmdir()
            except OSError:
                pass
        else:
            _write_state_atomic(self.state_path, state)

    def download(
        self,
        *,
        cancel_event: Event | None = None,
        progress_callback: Callable[[dict], None] | None = None,
        llama_server_bin: str = "",
    ) -> dict:
        """Download, verify SHA-256 and lengths, and publish the pinned E4B QAT pair together."""
        server_bin = llama_server_bin.strip() or (shutil.which("llama-server") or "")
        if not (bool(server_bin) and Path(server_bin).is_file() and os.access(server_bin, os.X_OK)):
            raise GemmaDownloadError(
                "llama-server binary was not found on this computer. Install llama.cpp before downloading."
            )
        if not _dir_is_writable(self.root_dir):
            raise GemmaDownloadError("App data folder is not writable. Cannot save Gemma 4 E4B files.")

        with self._install_lock():
            if cancel_event and cancel_event.is_set():
                return self.status(llama_server_bin=server_bin)
            if self.dest_dir.exists():
                try:
                    ok, _reason = self.verify_installed_integrity(cancel_event=cancel_event)
                except GemmaDownloadError:
                    if cancel_event and cancel_event.is_set():
                        return self.status(llama_server_bin=server_bin)
                    raise
                if ok:
                    self._clear_integrity_failure()
                    with self._mem_lock:
                        self._active_state = "downloaded"
                        self._active_error = ""
                    return self.status(llama_server_bin=server_bin)

            _ensure_private_dir(self.staging_dir, base=self.data_dir)

            saved_state = _read_state(self.state_path, stop_at=self.data_dir)
            for item in self.manifest:
                _check_no_symlink_components(self._part_path(item), stop_at=self.data_dir)
                _check_no_symlink_components(self._final_path(item), stop_at=self.data_dir)
            if saved_state.get("revision") != self.revision or not isinstance(saved_state.get("files"), dict):
                saved_files: dict[str, dict] = {}
                for item in self.manifest:
                    part = self._part_path(item)
                    if part.exists():
                        _validate_regular_single_link(part, label=item.filename)
                        part.unlink(missing_ok=True)
            else:
                saved_files = dict(saved_state["files"])

            existing_partial_bytes = sum(
                min(f.size_bytes, _safe_file_size(self._part_path(f)))
                for f in self.manifest
            )
            remaining = max(0, self._total_bytes() - existing_partial_bytes)
            required = remaining + self.buffer_bytes
            free = self._free_space_fn(self.root_dir)
            if free < required:
                need_gib = required / (1024 ** 3)
                free_gib = free / (1024 ** 3)
                raise GemmaDownloadError(
                    f"Not enough free disk space. Need {need_gib:.2f} GiB (remaining bytes + 1 GiB buffer), "
                    f"only {free_gib:.2f} GiB available."
                )

            with self._mem_lock:
                self._active_state = "downloading"
                self._active_error = ""
                self._active_progress = {
                    f.filename: {
                        "downloaded_bytes": min(f.size_bytes, _safe_file_size(self._part_path(f))),
                        "status": "pending",
                    }
                    for f in self.manifest
                }

            state_payload: dict = {
                "revision": self.revision,
                "state": "downloading",
                "files": saved_files,
                "error": "",
            }
            if saved_state.get("revision") == self.revision and saved_state.get("integrity_failed"):
                state_payload["integrity_failed"] = True
                state_payload["integrity_error"] = str(saved_state.get("integrity_error", ""))
            _write_state_atomic(self.state_path, state_payload)

            completed_before = 0
            ready_dir = self.root_dir / f".ready-{self.revision}-{uuid4().hex[:8]}"
            try:
                for item in self.manifest:
                    if cancel_event and cancel_event.is_set():
                        state_payload["state"] = "paused"
                        state_payload["error"] = ""
                        _write_state_atomic(self.state_path, state_payload)
                        with self._mem_lock:
                            self._active_state = "paused"
                        return self.status(llama_server_bin=server_bin)

                    self._download_single_file(
                        item,
                        state_payload=state_payload,
                        completed_before=completed_before,
                        cancel_event=cancel_event,
                        progress_callback=progress_callback,
                    )
                    if cancel_event and cancel_event.is_set():
                        state_payload["state"] = "paused"
                        state_payload["error"] = ""
                        _write_state_atomic(self.state_path, state_payload)
                        with self._mem_lock:
                            self._active_state = "paused"
                        return self.status(llama_server_bin=server_bin)
                    completed_before += item.size_bytes

                with self._mem_lock:
                    self._active_state = "verifying"
                state_payload["state"] = "verifying"
                _write_state_atomic(self.state_path, state_payload)

                for item in self.manifest:
                    part_path = self._part_path(item)
                    info = _validate_regular_single_link(part_path, label=item.filename)
                    if info.st_size != item.size_bytes:
                        part_path.unlink(missing_ok=True)
                        raise GemmaDownloadError(
                            f"Size mismatch for {item.filename}: expected {item.size_bytes} bytes, got {info.st_size}."
                        )
                    self._emit_progress(
                        progress_callback,
                        state="verifying",
                        current_file=item.filename,
                        file_downloaded=item.size_bytes,
                        file_total=item.size_bytes,
                        overall_downloaded=self._total_bytes(),
                        message=f"Verifying SHA-256 for {item.filename}…",
                    )
                    actual_sha = _compute_file_sha256(part_path, cancel_event=cancel_event)
                    if actual_sha.lower() != item.sha256.lower():
                        part_path.unlink(missing_ok=True)
                        state_payload.get("files", {}).pop(item.filename, None)
                        raise GemmaDownloadError(
                            f"Integrity check failed for {item.filename}: SHA-256 did not match the pinned manifest."
                        )

                if cancel_event and cancel_event.is_set():
                    state_payload["state"] = "paused"
                    state_payload["error"] = ""
                    _write_state_atomic(self.state_path, state_payload)
                    with self._mem_lock:
                        self._active_state = "paused"
                    return self.status(llama_server_bin=server_bin)

                _ensure_private_dir(ready_dir, base=self.data_dir)
                moved_to_ready: list[tuple[Path, Path]] = []
                try:
                    for item in self.manifest:
                        part_path = self._part_path(item)
                        target_in_ready = ready_dir / _validate_filename(item.filename)
                        os.chmod(part_path, 0o600)
                        os.replace(part_path, target_in_ready)
                        moved_to_ready.append((part_path, target_in_ready))
                    self._publish_staged_pair(ready_dir)
                except (OSError, GemmaDownloadError) as exc:
                    for part_path, target_in_ready in reversed(moved_to_ready):
                        if target_in_ready.exists():
                            try:
                                os.replace(target_in_ready, part_path)
                            except OSError:
                                pass
                    if isinstance(exc, GemmaDownloadError):
                        raise
                    raise GemmaDownloadError(f"Could not publish verified files atomically: {exc}") from exc
                finally:
                    if ready_dir.exists():
                        shutil.rmtree(ready_dir, ignore_errors=True)

                self.state_path.unlink(missing_ok=True)
                try:
                    self.staging_dir.rmdir()
                except OSError:
                    pass
                with self._mem_lock:
                    self._active_state = "downloaded"
                    self._active_error = ""
                    self._active_progress = {}
                self._emit_progress(
                    progress_callback,
                    state="downloaded",
                    overall_downloaded=self._total_bytes(),
                    message="Download verified. Run Test offline before activating.",
                )
                return self.status(llama_server_bin=server_bin)

            except GemmaDownloadError as exc:
                safe_msg = scrub_download_error(exc)
                if cancel_event and cancel_event.is_set():
                    state_payload["state"] = "paused"
                    state_payload["error"] = ""
                    _write_state_atomic(self.state_path, state_payload)
                    with self._mem_lock:
                        self._active_state = "paused"
                        self._active_error = ""
                    return self.status(llama_server_bin=server_bin)
                state_payload["state"] = "failed"
                state_payload["error"] = safe_msg
                try:
                    _write_state_atomic(self.state_path, state_payload)
                except OSError:
                    pass
                with self._mem_lock:
                    self._active_state = "failed"
                    self._active_error = safe_msg
                raise GemmaDownloadError(safe_msg) from None

    def _download_single_file(
        self,
        item: ManifestFile,
        *,
        state_payload: dict,
        completed_before: int,
        cancel_event: Event | None,
        progress_callback: Callable[[dict], None] | None,
    ) -> None:
        part_path = self._part_path(item)
        _check_no_symlink_components(part_path, stop_at=self.data_dir)
        files_meta = state_payload.setdefault("files", {})
        raw_meta = files_meta.get(item.filename)
        meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        saved_validator = str(meta.get("validator", "")).strip()
        if part_path.exists():
            info = _validate_regular_single_link(part_path, label=item.filename)
            offset = int(info.st_size)
        else:
            offset = 0

        if offset > item.size_bytes:
            part_path.unlink(missing_ok=True)
            offset = 0
            saved_validator = ""
        elif offset == item.size_bytes:
            return

        url = item.resolve_url(base_url=self.base_url)
        _validate_target_url(
            url,
            allowed_hosts=self.allowed_hosts,
            allow_http_loopback=self.allow_http_loopback,
        )
        headers = {"User-Agent": "LectureAtlas/0.1"}
        can_resume = offset > 0 and bool(saved_validator)
        if can_resume:
            headers["Range"] = f"bytes={offset}-"
            headers["If-Range"] = saved_validator
        elif offset > 0:
            part_path.unlink(missing_ok=True)
            offset = 0

        opener = _build_opener(
            allowed_hosts=self.allowed_hosts,
            allow_http_loopback=self.allow_http_loopback,
        )
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            resp = opener.open(req, timeout=self.timeout)
        except urllib.error.HTTPError as err:
            code = err.code
            err.close()
            if code == 416 and offset > 0:
                part_path.unlink(missing_ok=True)
                files_meta.pop(item.filename, None)
                _write_state_atomic(self.state_path, state_payload)
                raise GemmaDownloadError(f"Server rejected resume range for {item.filename}; retry to restart cleanly.")
            if code in (401, 403):
                raise GemmaDownloadError(
                    f"Download refused (HTTP {code}). Stopping; Lecture Atlas never asks for or reuses credentials."
                )
            raise GemmaDownloadError(f"Download server returned HTTP {code} for {item.filename}.")
        except GemmaDownloadError:
            raise
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as exc:
            raise GemmaDownloadError(f"Network error downloading {item.filename}: {scrub_download_error(exc)}") from None

        with resp:
            status_code = getattr(resp, "status", 200)
            resp_headers = resp.headers
            etag = (resp_headers.get("ETag") or "").strip()
            last_mod = (resp_headers.get("Last-Modified") or "").strip()
            validator = etag or last_mod
            append = False

            if status_code == 206 and can_resume:
                content_range = (resp_headers.get("Content-Range") or "").strip()
                match = _CONTENT_RANGE_RE.fullmatch(content_range)
                if not match:
                    raise GemmaDownloadError(f"Invalid Content-Range header while resuming {item.filename}.")
                r_start, r_end, r_total = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
                expected_end = item.size_bytes - 1
                if r_start != offset or r_total != item.size_bytes or r_end != expected_end:
                    raise GemmaDownloadError(f"Resume range mismatch for {item.filename}.")
                raw_cl = resp_headers.get("Content-Length")
                if raw_cl is not None:
                    try:
                        cl = int(raw_cl)
                    except ValueError:
                        raise GemmaDownloadError(f"Invalid Content-Length header while resuming {item.filename}.")
                    if cl != (r_end - r_start + 1):
                        raise GemmaDownloadError(f"Resume length mismatch for {item.filename}.")
                if not validator or validator != saved_validator:
                    part_path.unlink(missing_ok=True)
                    files_meta.pop(item.filename, None)
                    _write_state_atomic(self.state_path, state_payload)
                    raise GemmaDownloadError(
                        f"Remote validator missing or changed for {item.filename}; cleared partial so retry restarts cleanly."
                    )
                append = True
                active_validator = validator
            elif status_code == 200:
                # Server returned full representation (initial fetch or Range ignored): clear prior validator.
                offset = 0
                raw_cl = resp_headers.get("Content-Length")
                if raw_cl is not None:
                    try:
                        cl = int(raw_cl)
                    except ValueError:
                        raise GemmaDownloadError(f"Invalid Content-Length header for {item.filename}.")
                    if cl != item.size_bytes:
                        raise GemmaDownloadError(
                            f"Unexpected size for {item.filename}: expected {item.size_bytes} bytes, server reported {cl}."
                        )
                append = False
                active_validator = validator
            else:
                raise GemmaDownloadError(f"Unexpected HTTP {status_code} response for {item.filename}.")

            files_meta[item.filename] = {
                "validator": active_validator,
                "downloaded_bytes": offset,
                "total_bytes": item.size_bytes,
            }
            _write_state_atomic(self.state_path, state_payload)

            fd = _open_safe_write_fd(part_path, append=append)
            written = offset
            try:
                with os.fdopen(fd, "ab" if append else "wb") as out:
                    while True:
                        if cancel_event and cancel_event.is_set():
                            out.flush()
                            os.fsync(out.fileno())
                            files_meta[item.filename]["downloaded_bytes"] = written
                            return
                        chunk = resp.read(self.chunk_bytes)
                        if not chunk:
                            break
                        if written + len(chunk) > item.size_bytes:
                            raise GemmaDownloadError(
                                f"Server sent more bytes than manifest size for {item.filename}."
                            )
                        out.write(chunk)
                        written += len(chunk)
                        files_meta[item.filename]["downloaded_bytes"] = written
                        with self._mem_lock:
                            self._active_progress[item.filename] = {
                                "downloaded_bytes": written,
                                "status": "downloading",
                            }
                        self._emit_progress(
                            progress_callback,
                            state="downloading",
                            current_file=item.filename,
                            file_downloaded=written,
                            file_total=item.size_bytes,
                            overall_downloaded=completed_before + written,
                            message=f"Downloading {item.filename} ({written / (1024 ** 2):.1f} / {item.size_bytes / (1024 ** 2):.1f} MiB)…",
                        )
                    out.flush()
                    os.fsync(out.fileno())
            except GemmaDownloadError:
                raise
            except (http.client.HTTPException, OSError, TimeoutError) as exc:
                files_meta[item.filename]["downloaded_bytes"] = written
                _write_state_atomic(self.state_path, state_payload)
                raise GemmaDownloadError(f"Interrupted downloading {item.filename}: {scrub_download_error(exc)}") from None

            if written != item.size_bytes:
                files_meta[item.filename]["downloaded_bytes"] = written
                _write_state_atomic(self.state_path, state_payload)
                raise GemmaDownloadError(
                    f"Download ended early for {item.filename}: received {written} of {item.size_bytes} bytes."
                )

    def discard_partials(self) -> dict:
        """Delete only app-owned staging/partial files; never touch manual files or active setup."""
        with self._install_lock():
            if self.staging_dir.exists():
                _check_no_symlink_components(self.staging_dir, stop_at=self.data_dir)
                saved = _read_state(self.state_path, stop_at=self.data_dir)
                keep_integrity_flag = (
                    saved.get("revision") == self.revision and bool(saved.get("integrity_failed"))
                )
                for item in self.manifest:
                    part = self._part_path(item)
                    if part.exists() and not part.is_symlink():
                        part.unlink(missing_ok=True)
                if keep_integrity_flag:
                    _write_state_atomic(
                        self.state_path,
                        {
                            "revision": self.revision,
                            "state": "failed",
                            "integrity_failed": True,
                            "integrity_error": str(saved.get("integrity_error", "")),
                            "error": str(saved.get("integrity_error", "")),
                            "files": {},
                        },
                    )
                else:
                    if self.state_path.exists() and not self.state_path.is_symlink():
                        self.state_path.unlink(missing_ok=True)
                    try:
                        self.staging_dir.rmdir()
                    except OSError:
                        pass
            with self._mem_lock:
                self._active_state = ""
                self._active_error = ""
                self._active_progress = {}
            return self.status()
