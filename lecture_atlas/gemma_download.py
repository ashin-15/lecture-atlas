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


@dataclass(frozen=True)
class ManifestFile:
    role: str  # "model" | "mmproj"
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
    """Reject symlinks anywhere inside the managed storage path."""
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
        new_headers = {
            k: v
            for k, v in req.header_items()
            if k.lower() not in ("authorization", "cookie", "proxy-authorization")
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
    tmp = path.with_name(f".{path.name}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _read_state(path: Path) -> dict:
    if not path.exists():
        return {}
    if path.is_symlink():
        raise GemmaDownloadError("Refusing to read symlinked download state file.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _safe_file_size(path: Path) -> int:
    try:
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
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
        self.dest_dir = self.data_dir / "models" / "gemma-4" / self.revision
        self.staging_dir = self.dest_dir / "staging"
        self.state_path = self.staging_dir / "download_state.json"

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
            _ensure_private_dir(self.dest_dir, base=self.data_dir)
            lock_path = self.dest_dir / ".install.lock"
            _check_no_symlink_components(lock_path, stop_at=self.data_dir)
            flags = os.O_CREAT | os.O_RDWR
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            lock_fd = os.open(lock_path, flags, 0o600)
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

    def is_installed(self) -> bool:
        try:
            _check_no_symlink_components(self.dest_dir, stop_at=self.data_dir)
        except GemmaDownloadError:
            return False
        for item in self.manifest:
            path = self._final_path(item)
            if path.is_symlink() or _safe_file_size(path) != item.size_bytes:
                return False
        return bool(self.manifest)

    def managed_paths(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for item in self.manifest:
            path = self._final_path(item)
            if path.is_file() and not path.is_symlink():
                out[item.role] = str(path)
        return out

    def status(self, *, llama_server_bin: str = "") -> dict:
        server_bin = llama_server_bin.strip() or (shutil.which("llama-server") or "")
        launcher_ok = bool(server_bin) and Path(server_bin).is_file() and os.access(server_bin, os.X_OK)
        installed = self.is_installed()
        total_bytes = self._total_bytes()
        saved_state = {}
        try:
            saved_state = _read_state(self.state_path)
        except GemmaDownloadError:
            saved_state = {}
        saved_files = saved_state.get("files", {}) if saved_state.get("revision") == self.revision else {}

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
            files_progress.append(
                {
                    "role": item.role,
                    "filename": item.filename,
                    "downloaded_bytes": got,
                    "total_bytes": item.size_bytes,
                    "sha256": item.sha256,
                    "status": fstatus,
                    "validator": saved_files.get(item.filename, {}).get("validator", ""),
                }
            )

        remaining_bytes = 0 if installed else max(0, total_bytes - downloaded_bytes)
        required_bytes = 0 if installed else remaining_bytes + self.buffer_bytes
        free_bytes = self._free_space_fn(self.dest_dir)
        writable_ok = _dir_is_writable(self.dest_dir)
        space_ok = installed or (free_bytes >= required_bytes)

        with self._mem_lock:
            if self._busy and self._active_state:
                state = self._active_state
                error = ""
            elif installed:
                state = "downloaded"
                error = ""
            elif self._active_state == "failed":
                state = "failed"
                error = self._active_error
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

    def download(
        self,
        *,
        cancel_event: Event | None = None,
        progress_callback: Callable[[dict], None] | None = None,
        llama_server_bin: str = "",
    ) -> dict:
        """Download, verify SHA-256 + lengths, and atomically publish the pinned E4B QAT pair."""
        server_bin = llama_server_bin.strip() or (shutil.which("llama-server") or "")
        if not (bool(server_bin) and Path(server_bin).is_file() and os.access(server_bin, os.X_OK)):
            raise GemmaDownloadError(
                "llama-server binary was not found on this computer. Install llama.cpp before downloading."
            )
        if not _dir_is_writable(self.dest_dir):
            raise GemmaDownloadError("App data folder is not writable. Cannot save Gemma 4 E4B files.")

        with self._install_lock():
            _ensure_private_dir(self.dest_dir, base=self.data_dir)
            _ensure_private_dir(self.staging_dir, base=self.data_dir)

            if self.is_installed():
                with self._mem_lock:
                    self._active_state = "downloaded"
                    self._active_error = ""
                return self.status(llama_server_bin=server_bin)

            saved_state = _read_state(self.state_path)
            for item in self.manifest:
                _check_no_symlink_components(self._part_path(item), stop_at=self.data_dir)
                _check_no_symlink_components(self._final_path(item), stop_at=self.data_dir)
            if saved_state.get("revision") != self.revision:
                # Discard mismatched-revision partials rather than resuming across revisions.
                saved_files: dict[str, dict] = {}
                for item in self.manifest:
                    self._part_path(item).unlink(missing_ok=True)
            else:
                saved_files = dict(saved_state.get("files") or {})

            existing_partial_bytes = sum(
                min(f.size_bytes, _safe_file_size(self._part_path(f)))
                for f in self.manifest
            )
            remaining = max(0, self._total_bytes() - existing_partial_bytes)
            required = remaining + self.buffer_bytes
            free = self._free_space_fn(self.dest_dir)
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
            _write_state_atomic(self.state_path, state_payload)

            completed_before = 0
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

                # Integrity check: exact length + full SHA-256 on both staged files before publish.
                with self._mem_lock:
                    self._active_state = "verifying"
                state_payload["state"] = "verifying"
                _write_state_atomic(self.state_path, state_payload)

                for item in self.manifest:
                    part_path = self._part_path(item)
                    actual_size = _safe_file_size(part_path)
                    if actual_size != item.size_bytes:
                        part_path.unlink(missing_ok=True)
                        raise GemmaDownloadError(
                            f"Size mismatch for {item.filename}: expected {item.size_bytes} bytes, got {actual_size}."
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

                # Atomic publication via same-volume rename; rollback first if second fails.
                published: list[tuple[Path, Path]] = []
                try:
                    for item in self.manifest:
                        part_path = self._part_path(item)
                        final_path = self._final_path(item)
                        _check_no_symlink_components(final_path, stop_at=self.data_dir)
                        os.chmod(part_path, 0o600)
                        os.replace(part_path, final_path)
                        published.append((part_path, final_path))
                except OSError as exc:
                    for part_path, final_path in reversed(published):
                        try:
                            os.replace(final_path, part_path)
                        except OSError:
                            pass
                    raise GemmaDownloadError(f"Could not publish verified files atomically: {exc}") from exc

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
                    message="Download verified. Run the offline joint-input test before activating.",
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
        meta = dict(files_meta.get(item.filename) or {})
        saved_validator = str(meta.get("validator", "")).strip()
        offset = _safe_file_size(part_path)

        if offset > item.size_bytes:
            part_path.unlink(missing_ok=True)
            offset = 0
            saved_validator = ""
        elif offset == item.size_bytes:
            # Already fully staged; let the caller verify SHA-256.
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
            # No validator recorded; restart safely from byte 0.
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
            open_mode = "wb"

            if status_code == 206 and can_resume:
                content_range = (resp_headers.get("Content-Range") or "").strip()
                match = _CONTENT_RANGE_RE.fullmatch(content_range)
                if not match:
                    raise GemmaDownloadError(f"Invalid Content-Range header while resuming {item.filename}.")
                r_start, r_end, r_total = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
                if r_start != offset or r_total != item.size_bytes or r_end >= item.size_bytes:
                    raise GemmaDownloadError(f"Resume range mismatch for {item.filename}.")
                if validator and saved_validator and validator != saved_validator:
                    # Validator changed; restart cleanly from 0 on next retry.
                    part_path.unlink(missing_ok=True)
                    files_meta.pop(item.filename, None)
                    _write_state_atomic(self.state_path, state_payload)
                    raise GemmaDownloadError(
                        f"Remote file validator changed for {item.filename}; cleared partial so retry restarts cleanly."
                    )
                open_mode = "ab"
            elif status_code == 200:
                # Server returned full representation (initial fetch or Range ignored): start clean at byte 0.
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
                open_mode = "wb"
            else:
                raise GemmaDownloadError(f"Unexpected HTTP {status_code} response for {item.filename}.")

            files_meta[item.filename] = {
                "validator": validator or saved_validator,
                "downloaded_bytes": offset,
                "total_bytes": item.size_bytes,
            }
            _write_state_atomic(self.state_path, state_payload)

            flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if open_mode == "ab" else os.O_TRUNC)
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(part_path, flags, 0o600)
            written = offset
            try:
                with os.fdopen(fd, open_mode) as out:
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
                for item in self.manifest:
                    part = self._part_path(item)
                    if part.exists() and not part.is_symlink():
                        part.unlink(missing_ok=True)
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
