"""Local audio clipping, interval redaction, coverage tracking, and managed offline Gemma 4 E4B client."""

from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import math
import os
import re
import secrets
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
import wave
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from .gemma_download import GEMMA_E4B_MODEL_LABEL, GEMMA_E4B_REVISION, GemmaDownloader, GemmaDownloadError
from .redaction import RedactionOptions, format_clock, redact_text
from .vault import _atomic_write_private

GEMMA_MODEL_LABEL = "Gemma 4 E4B (local offline)"
GEMMA_MAX_CLIP_SECONDS = 30.0
DEFAULT_CLIP_SECONDS = 28.0
DEFAULT_OVERLAP_SECONDS = 2.0
DEFAULT_MAX_CALLS_PER_HOUR = 150
_SAMPLE_RATE = 16000
_SAMPLE_WIDTH = 2
_CHANNELS = 1
_BYTES_PER_SECOND = _SAMPLE_RATE * _SAMPLE_WIDTH * _CHANNELS
_SAMPLES_DIR = Path(__file__).parent / "samples"
# Passage 2 of math.json: "Take a diagonal matrix with entries two and five. Those are its eigenvalues."
_VERIFY_CLIP_START = 4.8843125
_VERIFY_CLIP_END = 10.19225

_AUDIO_UNSUPPORTED_MSG = (
    "Selected local server did not confirm audio input support. "
    "Configure local Gemma 4 E4B with its matching mmproj audio file, or choose Transcript only explicitly."
)


class AudioNotesError(RuntimeError):
    """Bounded error raised during local audio clipping or Gemma 4 E4B processing."""


def _is_finite(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    return math.isfinite(float(value))


def merge_ranges(ranges: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Sort and merge overlapping or touching [start, end] intervals."""
    valid = sorted(
        (float(s), float(e))
        for s, e in ranges
        if _is_finite(s) and _is_finite(e) and float(e) > float(s)
    )
    if not valid:
        return []
    merged: list[tuple[float, float]] = [valid[0]]
    for s, e in valid[1:]:
        ps, pe = merged[-1]
        if s <= pe + 1e-6:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def subtract_ranges(total_seconds: float, excluded: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Return allowed [start, end] intervals inside [0, total_seconds] after removing exclusions."""
    if not _is_finite(total_seconds) or total_seconds <= 0:
        return []
    total = float(total_seconds)
    clipped = [(max(0.0, s), min(total, e)) for s, e in excluded if e > 0 and s < total]
    merged = merge_ranges(clipped)
    allowed: list[tuple[float, float]] = []
    cursor = 0.0
    for s, e in merged:
        if s > cursor + 1e-6:
            allowed.append((cursor, s))
        cursor = max(cursor, e)
    if total > cursor + 1e-6:
        allowed.append((cursor, total))
    return allowed


def _parse_manual_exclusions(
    manual_exclusions: list[dict] | None,
    total_seconds: float | None,
) -> tuple[list[dict], list[dict]]:
    parsed: list[dict] = []
    ambiguous: list[dict] = []
    for idx, item in enumerate(manual_exclusions or []):
        if not isinstance(item, dict):
            ambiguous.append({"reason": f"Manual exclusion {idx + 1} is malformed."})
            continue
        start = item.get("start")
        end = item.get("end")
        reason = str(item.get("reason", "Manual audio exclusion")).strip() or "Manual audio exclusion"
        if not (_is_finite(start) and _is_finite(end)):
            ambiguous.append({"reason": f"Manual exclusion {idx + 1} is missing valid timestamps."})
            continue
        s, e = float(start), float(end)
        if s < 0 or e <= s or (total_seconds is not None and s >= total_seconds):
            ambiguous.append({"reason": f"Manual exclusion [{format_clock(s)}-{format_clock(e)}] is out of bounds."})
            continue
        if total_seconds is not None:
            e = min(e, float(total_seconds))
        parsed.append({"start": round(s, 4), "end": round(e, 4), "reason": reason, "source": "manual"})
    return parsed, ambiguous


def derive_excluded_audio_ranges(
    passages: list[dict],
    options: RedactionOptions,
    *,
    manual_exclusions: list[dict] | None = None,
    total_seconds: float | None = None,
) -> tuple[list[dict], list[dict]]:
    """Derive audio intervals that MUST be excluded because matching text was redacted or manually cut.

    Returns (excluded_ranges, ambiguous_cuts). Non-empty ambiguous_cuts must block joint audio sends.
    """
    raw_items: list[dict] = []
    ambiguous: list[dict] = []

    for row in passages:
        _, counts = redact_text(str(row.get("text", "")), options)
        redacted_total = sum(counts.values())
        if redacted_total <= 0:
            continue
        reasons = [k for k, v in counts.items() if v > 0]
        label = f"Redacted text ({', '.join(reasons)}) in passage {row.get('id')}"
        p_start = row.get("start")
        p_end = row.get("end")
        if total_seconds is not None:
            if not (_is_finite(p_start) and _is_finite(p_end)) or float(p_end) <= float(p_start):
                ambiguous.append(
                    {
                        "passage_id": int(row["id"]) if row.get("id") is not None else None,
                        "reason": f"Redacted passage {row.get('id')} lacks unambiguous audio timestamps.",
                    }
                )
                continue
            s = max(0.0, float(p_start))
            e = min(float(total_seconds), float(p_end))
            if e <= s:
                ambiguous.append(
                    {
                        "passage_id": int(row["id"]) if row.get("id") is not None else None,
                        "reason": f"Redacted passage {row.get('id')} falls outside recording duration.",
                    }
                )
                continue
            raw_items.append(
                {
                    "start": round(s, 4),
                    "end": round(e, 4),
                    "reason": label,
                    "source": "redaction",
                    "passage_id": int(row["id"]) if row.get("id") is not None else None,
                }
            )

    manual_items, manual_ambig = _parse_manual_exclusions(manual_exclusions, total_seconds)
    raw_items.extend(manual_items)
    ambiguous.extend(manual_ambig)

    merged_tuples = merge_ranges([(i["start"], i["end"]) for i in raw_items])
    merged_dicts: list[dict] = []
    for ms, me in merged_tuples:
        matching_reasons = sorted(
            {
                i["reason"]
                for i in raw_items
                if i["start"] <= me + 1e-6 and i["end"] >= ms - 1e-6
            }
        )
        merged_dicts.append(
            {
                "start": round(ms, 4),
                "end": round(me, 4),
                "reason": "; ".join(matching_reasons),
            }
        )
    return merged_dicts, ambiguous


def _wav_info(audio_path: Path) -> tuple[int, int, int, int]:
    with wave.open(str(audio_path), "rb") as src:
        channels = src.getnchannels()
        width = src.getsampwidth()
        rate = src.getframerate()
        frames = src.getnframes()
        if channels != 1 or width != 2 or rate != _SAMPLE_RATE or src.getcomptype() != "NONE":
            raise AudioNotesError("Expected mono 16 kHz signed 16-bit PCM WAV audio.")
        if frames <= 0:
            raise AudioNotesError("Audio file is empty.")
        return channels, width, rate, frames


def extract_clip_wav_bytes(audio_path: Path, start: float, end: float) -> bytes:
    """Slice exact PCM frames for [start, end] into an in-memory WAV buffer (zero disk copies)."""
    if not (_is_finite(start) and _is_finite(end)) or float(end) <= float(start):
        raise AudioNotesError(f"Invalid clip range [{start}, {end}].")
    channels, width, rate, total_frames = _wav_info(audio_path)
    start_frame = max(0, min(total_frames, int(round(float(start) * rate))))
    end_frame = max(start_frame, min(total_frames, int(round(float(end) * rate))))
    if end_frame <= start_frame:
        raise AudioNotesError("Clip range contains no audio frames.")
    with wave.open(str(audio_path), "rb") as src:
        src.setpos(start_frame)
        pcm = src.readframes(end_frame - start_frame)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as dst:
        dst.setnchannels(channels)
        dst.setsampwidth(width)
        dst.setframerate(rate)
        dst.writeframes(pcm)
    return buf.getvalue()


def _choose_boundary(
    candidates: list[float],
    target_end: float,
    min_end: float,
    max_end: float,
) -> float:
    """Prefer a speech/passage boundary within [min_end, target_end] close to target_end."""
    valid = [t for t in candidates if min_end <= t <= min(target_end, max_end)]
    if not valid:
        return min(target_end, max_end)
    return max(valid)


def plan_audio_clips(
    audio_path: Path | None,
    passages: list[dict],
    excluded_ranges: list[dict],
    *,
    total_seconds: float | None = None,
    max_clip_seconds: float = DEFAULT_CLIP_SECONDS,
    overlap_seconds: float = DEFAULT_OVERLAP_SECONDS,
    compute_hashes: bool = True,
) -> list[dict]:
    """Plan <= 30s paired clips inside allowed audio intervals, never crossing exclusions.

    If audio_path is provided and compute_hashes is True, hashes the exact outgoing WAV bytes
    for each clip so consent binds to the literal audio bytes sent to the model.
    """
    if max_clip_seconds <= 0 or max_clip_seconds > GEMMA_MAX_CLIP_SECONDS:
        raise AudioNotesError(
            f"Clip duration must be between 0 and {GEMMA_MAX_CLIP_SECONDS:.0f} seconds for Gemma 4 E4B."
        )
    if overlap_seconds < 0 or overlap_seconds >= max_clip_seconds / 2:
        raise AudioNotesError("Clip overlap must be non-negative and less than half the clip length.")

    if audio_path is not None and audio_path.is_file():
        _, _, rate, frames = _wav_info(audio_path)
        duration = frames / rate
    elif total_seconds is not None and _is_finite(total_seconds) and float(total_seconds) > 0:
        duration = float(total_seconds)
    else:
        return []

    excl_tuples = [(float(r["start"]), float(r["end"])) for r in excluded_ranges]
    allowed_intervals = subtract_ranges(duration, excl_tuples)
    if not allowed_intervals:
        return []

    boundaries = sorted(
        {
            float(p["end"])
            for p in passages
            if _is_finite(p.get("end")) and 0 < float(p["end"]) <= duration
        }
        | {
            float(p["start"])
            for p in passages
            if _is_finite(p.get("start")) and 0 < float(p["start"]) <= duration
        }
    )

    clips: list[dict] = []
    clip_index = 0
    for interval_start, interval_end in allowed_intervals:
        cursor = interval_start
        while cursor < interval_end - 1e-4:
            target_end = min(interval_end, cursor + max_clip_seconds)
            if interval_end - cursor <= max_clip_seconds:
                end = interval_end
            else:
                # Prefer a passage boundary within the last 6 seconds of the clip.
                min_end = cursor + max(1.0, max_clip_seconds - 6.0)
                end = _choose_boundary(boundaries, target_end, min_end, interval_end)
            if end <= cursor + 1e-4:
                end = min(interval_end, cursor + max_clip_seconds)

            overlap_start = cursor
            if clip_index > 0 and clips[-1]["interval_end"] == round(interval_end, 4):
                overlap_start = max(interval_start, cursor - overlap_seconds)
            # Enforce hard Gemma 4 E4B <= 30.0s cap even with overlap applied.
            if end - overlap_start > GEMMA_MAX_CLIP_SECONDS:
                overlap_start = max(cursor, end - GEMMA_MAX_CLIP_SECONDS)

            # Aligned passages intersecting [overlap_start, end] that are NOT completely excluded.
            matched_ids: list[int] = []
            for p in passages:
                ps, pe = p.get("start"), p.get("end")
                if not (_is_finite(ps) and _is_finite(pe)):
                    continue
                if float(pe) > overlap_start + 1e-4 and float(ps) < end - 1e-4:
                    # Skip passages wholly inside an excluded range.
                    fully_excluded = any(
                        float(ps) >= es - 1e-4 and float(pe) <= ee + 1e-4
                        for es, ee in excl_tuples
                    )
                    if not fully_excluded:
                        matched_ids.append(int(p["id"]))

            clip_dur = round(end - overlap_start, 4)
            sha = ""
            size_bytes = int(round(clip_dur * _BYTES_PER_SECOND)) + 44
            if audio_path is not None and audio_path.is_file() and compute_hashes:
                wav_bytes = extract_clip_wav_bytes(audio_path, overlap_start, end)
                sha = hashlib.sha256(wav_bytes).hexdigest()
                size_bytes = len(wav_bytes)
            else:
                sha = hashlib.sha256(f"{overlap_start:.4f}-{end:.4f}".encode("utf-8")).hexdigest()

            clips.append(
                {
                    "clip_id": f"clip-{clip_index + 1:04d}",
                    "index": clip_index,
                    "start": round(overlap_start, 4),
                    "end": round(end, 4),
                    "core_start": round(cursor, 4),
                    "core_end": round(end, 4),
                    "interval_end": round(interval_end, 4),
                    "duration": clip_dur,
                    "passage_ids": matched_ids,
                    "sha256": sha,
                    "size_bytes": size_bytes,
                }
            )
            clip_index += 1
            if end >= interval_end - 1e-4:
                break
            cursor = end
    return clips


def compute_coverage(
    total_seconds: float | None,
    excluded_ranges: list[dict],
    planned_clips: list[dict],
    completed_clip_ids: set[str] | list[str] | None = None,
) -> dict:
    """Track exact covered, allowed, excluded, and missing time ranges."""
    if total_seconds is None or not _is_finite(total_seconds) or float(total_seconds) <= 0:
        return {
            "total_seconds": 0.0,
            "allowed_seconds": 0.0,
            "covered_seconds": 0.0,
            "excluded_ranges": list(excluded_ranges),
            "missing_ranges": [],
            "clip_count": len(planned_clips),
            "completed_clip_ids": list(completed_clip_ids or []),
            "complete": False,
        }

    total = float(total_seconds)
    excl_tuples = [(float(r["start"]), float(r["end"])) for r in excluded_ranges]
    allowed_tuples = subtract_ranges(total, excl_tuples)
    allowed_secs = sum(e - s for s, e in allowed_tuples)

    done_set = set(completed_clip_ids or [])
    covered_tuples = merge_ranges(
        [
            (float(c["core_start"]), float(c["core_end"]))
            for c in planned_clips
            if c["clip_id"] in done_set
        ]
    )
    covered_secs = sum(e - s for s, e in covered_tuples)

    # Missing ranges = allowed intervals minus covered intervals.
    missing_tuples = subtract_ranges(total, excl_tuples + covered_tuples)
    missing_ranges = [
        {"start": round(s, 4), "end": round(e, 4)}
        for s, e in missing_tuples
        if e - s > 0.01
    ]
    complete = bool(planned_clips) and len(missing_ranges) == 0 and len(done_set) >= len(planned_clips)
    return {
        "total_seconds": round(total, 4),
        "allowed_seconds": round(allowed_secs, 4),
        "covered_seconds": round(min(allowed_secs, covered_secs), 4),
        "excluded_ranges": list(excluded_ranges),
        "missing_ranges": missing_ranges,
        "clip_count": len(planned_clips),
        "completed_clip_ids": sorted(done_set),
        "complete": complete,
    }


def _file_size_safe(path: str) -> int:
    try:
        return Path(path).stat().st_size if path and Path(path).is_file() else 0
    except OSError:
        return 0


def _safe_file_signature(raw: str) -> str:
    if not raw:
        return "missing"
    p = Path(raw)
    if not p.is_file():
        return f"missing:{p.name}"
    try:
        resolved = p.resolve()
        st = resolved.stat()
        return f"{resolved}|{st.st_dev}|{st.st_ino}|{st.st_size}|{st.st_mtime_ns}|{st.st_ctime_ns}"
    except OSError:
        return f"unreadable:{p.name}"


def pair_model_label(model_path: str = "", mmproj_path: str = "") -> str:
    """Derive a stable backend identity covering both model and projector files."""
    mp = model_path.strip()
    mm = mmproj_path.strip()
    if not mp and not mm:
        return GEMMA_MODEL_LABEL
    pair_sig = f"{_safe_file_signature(mp)}\n{_safe_file_signature(mm)}"
    pair_tag = hashlib.sha256(pair_sig.encode("utf-8")).hexdigest()[:8]
    mp_path = Path(mp) if mp else None
    mm_path = Path(mm) if mm else None
    is_managed_pair = (
        mp_path is not None
        and mm_path is not None
        and mp_path.parent.name == GEMMA_E4B_REVISION
        and mm_path.parent == mp_path.parent
        and mp_path.parent.parent.name == "gemma-4"
        and mp_path.name == "gemma-4-E4B_q4_0-it.gguf"
        and mm_path.name == "gemma-4-E4B-it-mmproj.gguf"
    )
    if is_managed_pair:
        return f"{GEMMA_E4B_MODEL_LABEL} · {pair_tag}"
    m_name = mp_path.name if mp_path else "missing-model"
    mm_name = mm_path.name if mm_path else "missing-mmproj"
    return f"Gemma 4 E4B (manual · {m_name} + {mm_name} · {pair_tag})"


def compute_runtime_fingerprint(
    server_binary: str,
    model_path: str,
    mmproj_path: str,
) -> str:
    """Hash resolved paths, sizes, and mtimes so any file or launcher change invalidates Ready."""
    parts = [
        _safe_file_signature(server_binary),
        _safe_file_signature(model_path),
        _safe_file_signature(mmproj_path),
    ]
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _verification_path(data_dir: Path) -> Path:
    return Path(data_dir) / "gemma_verification.json"


def _load_verification_map(data_dir: Path | None) -> dict[str, dict]:
    if data_dir is None:
        return {}
    path = _verification_path(data_dir)
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    records = data.get("records")
    if isinstance(records, dict):
        return {
            str(k): v for k, v in records.items() if isinstance(v, dict)
        }
    # Legacy single-record format.
    fp = data.get("fingerprint")
    if isinstance(fp, str) and fp:
        return {fp: data}
    return {}


def load_verification_record(data_dir: Path | None, *, fingerprint: str = "") -> dict | None:
    records = _load_verification_map(data_dir)
    if fingerprint:
        return records.get(fingerprint)
    return None


def save_verification_record(data_dir: Path, record: dict) -> None:
    fp = str(record.get("fingerprint", "")).strip()
    if not fp:
        return
    records = _load_verification_map(data_dir)
    records[fp] = record
    _atomic_write_private(
        _verification_path(data_dir),
        json.dumps({"records": records}, indent=2, sort_keys=True),
    )


def find_local_gemma_status(
    *,
    model_path: str = "",
    mmproj_path: str = "",
    llama_server_bin: str = "",
    data_dir: Path | None = None,
) -> dict:
    """Inspect local llama.cpp + Gemma 4 E4B weight and verification readiness without downloading."""
    server_bin = llama_server_bin.strip() or (shutil.which("llama-server") or "")
    server_ok = bool(server_bin) and Path(server_bin).is_file() and os.access(server_bin, os.X_OK)
    model_ok = bool(model_path) and Path(model_path).is_file()
    mmproj_ok = bool(mmproj_path) and Path(mmproj_path).is_file()
    model_bytes = _file_size_safe(model_path)
    mmproj_bytes = _file_size_safe(mmproj_path)
    missing: list[str] = []
    if not server_ok:
        missing.append("llama-server binary")
    if not model_ok:
        missing.append("Gemma 4 E4B GGUF model file")
    if not mmproj_ok:
        missing.append("matching mmproj audio projector file")
    files_present = not missing
    fingerprint = (
        compute_runtime_fingerprint(server_bin, model_path, mmproj_path)
        if files_present
        else ""
    )
    all_records = _load_verification_map(data_dir)
    verification = all_records.get(fingerprint) if files_present else None
    verified = False
    verification_state = "untested"
    verification_message = ""
    verification_device = "auto"
    if files_present and verification is not None:
        verification_state = str(verification.get("state", "untested"))
        verification_message = str(verification.get("message", ""))
        verification_device = str(verification.get("device_mode", "auto"))
        verified = verification_state == "passed"
    elif files_present and data_dir is not None:
        has_prior_for_path = any(
            rec.get("model_path") == model_path and rec.get("mmproj_path") == mmproj_path
            for rec in all_records.values()
        )
        if has_prior_for_path:
            verification_state = "stale"
            verification_message = "Files or launcher changed since the last offline check. Run Test offline again."
        else:
            verification_message = "Run Test offline to verify audio and text together before Notes can use this pair."

    ready = (files_present and verified) if data_dir is not None else files_present
    return {
        "ready": ready,
        "files_present": files_present,
        "verified": verified,
        "verification_state": verification_state,
        "verification_message": verification_message,
        "verification_device": verification_device,
        "fingerprint": fingerprint,
        "model_label": pair_model_label(model_path, mmproj_path),
        "server_binary": server_bin if server_ok else "",
        "model_path": model_path if model_ok else "",
        "mmproj_path": mmproj_path if mmproj_ok else "",
        "model_bytes": model_bytes,
        "mmproj_bytes": mmproj_bytes,
        "total_bytes": model_bytes + mmproj_bytes,
        "missing": missing,
        "max_clip_seconds": GEMMA_MAX_CLIP_SECONDS,
        "privacy_note": (
            "Runs locally via app-managed llama-server bound to 127.0.0.1 with --offline and --log-disable. "
            "No model weights are downloaded automatically and no voices leave this device."
        ),
    }


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise AudioNotesError(f"Refusing HTTP {code} redirect from local Gemma server.")


def _local_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


class ManagedLlamaServer:
    """App-managed, offline, loopback-only llama-server process with request logging disabled."""

    def __init__(
        self,
        *,
        server_binary: str,
        model_path: str,
        mmproj_path: str,
        ctx_size: int = 8192,
        threads: int | None = None,
        device_mode: str = "auto",
        startup_timeout: float = 60.0,
        popen=subprocess.Popen,
    ):
        self.server_binary = server_binary
        self.model_path = model_path
        self.mmproj_path = mmproj_path
        self.ctx_size = ctx_size
        self.threads = threads
        self.device_mode = "cpu" if device_mode == "cpu" else "auto"
        self.startup_timeout = startup_timeout
        self._popen = popen
        self.process = None
        self.port = 0
        self.api_key = ""
        self.base_url = ""

    def build_command(self) -> list[str]:
        cmd = [
            self.server_binary,
            "--model",
            self.model_path,
            "--mmproj",
            self.mmproj_path,
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            "--offline",
            "--no-webui",
            "--log-disable",
            "--ctx-size",
            str(self.ctx_size),
            "--parallel",
            "1",
            "--cache-ram",
            "0",
            "--reasoning",
            "off",
            "--api-key",
            self.api_key,
        ]
        if self.device_mode == "cpu":
            cmd.extend(["--device", "none", "--n-gpu-layers", "0"])
        if self.threads and self.threads > 0:
            cmd.extend(["--threads", str(self.threads)])
        return cmd

    def start(self, cancel_event: Event | None = None) -> str:
        if not Path(self.server_binary).is_file():
            raise AudioNotesError("llama-server binary is missing.")
        if not Path(self.model_path).is_file():
            raise AudioNotesError("Gemma 4 E4B model file is missing.")
        if not Path(self.mmproj_path).is_file():
            raise AudioNotesError("Matching mmproj audio projector file is missing.")

        self.port = _find_free_port()
        self.api_key = secrets.token_urlsafe(24)
        self.base_url = f"http://127.0.0.1:{self.port}"
        cmd = self.build_command()

        env = {
            **os.environ,
            "HF_HUB_OFFLINE": "1",
            "LLAMA_OFFLINE": "1",
            "NO_PROXY": "127.0.0.1,localhost",
        }
        self.process = self._popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        opener = _local_opener()
        deadline = time.monotonic() + self.startup_timeout
        while time.monotonic() < deadline:
            if cancel_event and cancel_event.is_set():
                self.stop()
                raise AudioNotesError("Cancelled while starting local Gemma server.")
            if self.process.poll() is not None:
                code = self.process.returncode
                self.stop()
                raise AudioNotesError(f"Local Gemma server exited early (code {code}).")
            try:
                req = urllib.request.Request(f"{self.base_url}/health", method="GET")
                with opener.open(req, timeout=2) as resp:
                    if resp.status == 200:
                        return self.base_url
            except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError):
                time.sleep(0.15)
        self.stop()
        raise AudioNotesError("Local Gemma server did not become ready in time.")

    def stop(self) -> None:
        proc = self.process
        self.process = None
        self.api_key = ""
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
        except OSError:
            pass

    def __enter__(self) -> ManagedLlamaServer:
        self.start()
        return self

    def __exit__(self, *_args) -> None:
        self.stop()


def probe_audio_capability(
    base_url: str,
    *,
    api_key: str = "",
    timeout: float = 5.0,
    strict_props: bool = False,
) -> tuple[bool, str]:
    """Verify a loopback server exposes audio modality support before enabling joint analysis."""
    opener = _local_opener()
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    # Readiness verification requires /props explicitly; legacy callers may also check /v1/models.
    paths = ("/props",) if strict_props else ("/props", "/v1/models")
    for path in paths:
        req = urllib.request.Request(f"{base_url.rstrip('/')}{path}", method="GET", headers=headers)
        try:
            with opener.open(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError, ValueError):
            continue
        if isinstance(data, dict):
            modalities = data.get("modalities")
            if isinstance(modalities, dict):
                if modalities.get("audio") is True:
                    return True, "Audio modality confirmed."
                if modalities.get("audio") is False:
                    return False, _AUDIO_UNSUPPORTED_MSG
            if not strict_props:
                models = data.get("data") or data.get("models")
                if isinstance(models, list):
                    for entry in models:
                        if isinstance(entry, dict):
                            caps = entry.get("capabilities") or entry.get("modalities") or {}
                            if isinstance(caps, dict) and caps.get("audio") is True:
                                return True, "Audio modality confirmed."
                            if isinstance(caps, list) and "audio" in caps:
                                return True, "Audio modality confirmed."
    return False, _AUDIO_UNSUPPORTED_MSG


def _normalize_sample_value(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value in (2, 5) else None
    if isinstance(value, float):
        return int(value) if value in (2.0, 5.0) else None
    if isinstance(value, str):
        token = value.strip().lower().rstrip(".")
        if token in ("two", "2"):
            return 2
        if token in ("five", "5"):
            return 5
    return None


def _reply_has_spoken_values(reply: dict) -> bool:
    """Require exactly two distinct entries matching the bundled math audio values."""
    raw_values = reply.get("values")
    if not isinstance(raw_values, list) or len(raw_values) != 2:
        return False
    normalized = [_normalize_sample_value(v) for v in raw_values]
    return set(normalized) == {2, 5}


def _is_managed_pair_path(data_dir: Path, model_path: str, mmproj_path: str) -> bool:
    """Recognize reserved managed paths before following symlinks, and also after resolving."""
    reserved_names = ("gemma-4-E4B_q4_0-it.gguf", "gemma-4-E4B-it-mmproj.gguf")
    dest_raw = Path(os.path.abspath(str(Path(data_dir) / "models" / "gemma-4" / GEMMA_E4B_REVISION)))
    for raw in (model_path, mmproj_path):
        if not raw:
            continue
        p_raw = Path(os.path.abspath(raw))
        if p_raw.parent == dest_raw and p_raw.name in reserved_names:
            return True
    try:
        dest = dest_raw.resolve()
        mp = Path(model_path).resolve()
        mm = Path(mmproj_path).resolve()
        return (
            mp.parent == dest
            and mm.parent == dest
            and mp.name == reserved_names[0]
            and mm.name == reserved_names[1]
        )
    except OSError:
        return False


def verify_local_gemma_readiness(
    *,
    data_dir: Path,
    model_path: str,
    mmproj_path: str,
    llama_server_bin: str = "",
    device_mode: str = "auto",
    cancel_event: Event | None = None,
    server_factory=None,
    audio_client_factory=None,
    sample_wav_path: Path | None = None,
) -> dict:
    """Run an offline joint-input check (text-first + bundled math WAV) without saving sample notes."""
    status = find_local_gemma_status(
        model_path=model_path,
        mmproj_path=mmproj_path,
        llama_server_bin=llama_server_bin,
        data_dir=None,
    )
    if not status["files_present"]:
        raise AudioNotesError(
            "Cannot test local Gemma 4 E4B (missing: " + ", ".join(status["missing"]) + ")."
        )
    server_bin = status["server_binary"]
    resolved_model = status["model_path"]
    resolved_mmproj = status["mmproj_path"]
    mode = "cpu" if device_mode == "cpu" else "auto"
    fingerprint = compute_runtime_fingerprint(server_bin, resolved_model, resolved_mmproj)
    model_label = pair_model_label(resolved_model, resolved_mmproj)

    record: dict = {
        "state": "failed",
        "fingerprint": fingerprint,
        "model_label": model_label,
        "model_path": resolved_model,
        "mmproj_path": resolved_mmproj,
        "server_binary": server_bin,
        "device_mode": mode,
        "checked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "message": "Verification started and did not complete.",
        "elapsed_seconds": 0.0,
    }
    # Invalidate any prior pass for this pair before integrity or startup checks.
    save_verification_record(data_dir, dict(record, state="checking", message="Offline verification is running."))

    if _is_managed_pair_path(data_dir, resolved_model, resolved_mmproj):
        dl = GemmaDownloader(data_dir)
        try:
            ok_int, reason = dl.verify_installed_integrity(cancel_event=cancel_event)
        except GemmaDownloadError as exc:
            msg = str(exc)
            save_verification_record(data_dir, dict(record, state="failed", message=msg))
            raise AudioNotesError(msg) from exc
        if not ok_int:
            msg = reason or "Managed Gemma 4 E4B files failed integrity verification."
            dl.record_integrity_failure(msg)
            save_verification_record(data_dir, dict(record, state="failed", message=msg))
            raise AudioNotesError(msg)

    wav_path = sample_wav_path or (_SAMPLES_DIR / "math.wav")
    if not wav_path.is_file():
        msg = "Bundled math.wav sample is missing for offline verification."
        save_verification_record(data_dir, dict(record, state="failed", message=msg))
        raise AudioNotesError(msg)
    wav_bytes = extract_clip_wav_bytes(wav_path, _VERIFY_CLIP_START, _VERIFY_CLIP_END)
    marker = f"CHECK-{secrets.token_hex(4).upper()}"
    # Keep both spoken numeric answers and the word "two" out of the prompt text.
    prompt = (
        "Offline joint-input readiness check. Listen to the attached audio clip and read this text.\n"
        f"Text marker: {marker}\n"
        "The audio describes a diagonal matrix and names a pair of numeric entries. "
        "Those numbers are intentionally omitted from this text.\n"
        'Return ONLY a JSON object: {"marker": "<exact text marker>", "values": ["<first spoken entry>", "<second spoken entry>"]}.'
    )
    clip = {
        "clip_id": "verify-math",
        "start": _VERIFY_CLIP_START,
        "end": _VERIFY_CLIP_END,
        "duration": round(_VERIFY_CLIP_END - _VERIFY_CLIP_START, 4),
    }

    server = None
    started = time.monotonic()
    try:
        if cancel_event and cancel_event.is_set():
            raise AudioNotesError("Offline verification cancelled.")
        if server_factory is not None:
            server = server_factory(
                server_binary=server_bin,
                model_path=resolved_model,
                mmproj_path=resolved_mmproj,
                device_mode=mode,
            )
            base_url = server.start(cancel_event=cancel_event)
            api_key = getattr(server, "api_key", "")
        elif audio_client_factory is not None:
            base_url = ""
            api_key = ""
        else:
            server = ManagedLlamaServer(
                server_binary=server_bin,
                model_path=resolved_model,
                mmproj_path=resolved_mmproj,
                device_mode=mode,
            )
            base_url = server.start(cancel_event=cancel_event)
            api_key = server.api_key

        if cancel_event and cancel_event.is_set():
            raise AudioNotesError("Offline verification cancelled.")

        if base_url:
            ok, msg = probe_audio_capability(base_url, api_key=api_key, strict_props=True)
            if not ok:
                raise AudioNotesError(msg)

        if audio_client_factory is not None:
            client = audio_client_factory(base_url=base_url, api_key=api_key, model=model_label)
        else:
            client = LocalGemmaAudioClient(base_url, model=model_label, api_key=api_key)

        reply = client.analyze_clip(
            clip=clip,
            wav_bytes=wav_bytes,
            prompt_text=prompt,
            cancel_event=cancel_event,
        )
        if cancel_event and cancel_event.is_set():
            raise AudioNotesError("Offline verification cancelled.")
        got_marker = str(reply.get("marker", "")).strip()
        if got_marker != marker:
            raise AudioNotesError(
                "Offline check failed: reply did not echo the required text marker."
            )
        if not _reply_has_spoken_values(reply):
            raise AudioNotesError(
                "Offline check failed: reply did not report exactly the expected pair of spoken matrix values."
            )
        elapsed = round(time.monotonic() - started, 2)
        record["state"] = "passed"
        record["elapsed_seconds"] = elapsed
        record["message"] = (
            f"Verified offline on bundled math sample ({mode} mode, {elapsed:.1f}s)."
        )
        save_verification_record(data_dir, record)
        return record
    except (AudioNotesError, OSError, ValueError) as exc:
        record["state"] = "failed"
        record["elapsed_seconds"] = round(time.monotonic() - started, 2)
        record["message"] = str(exc) or "Offline verification failed."
        save_verification_record(data_dir, record)
        if isinstance(exc, AudioNotesError):
            raise
        raise AudioNotesError(record["message"]) from exc
    finally:
        if server is not None:
            server.stop()


def _parse_json_reply(text: str) -> dict:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    try:
        data = json.loads(stripped)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise AudioNotesError("Local Gemma reply is not valid JSON.") from exc
    if not isinstance(data, dict):
        raise AudioNotesError("Local Gemma reply must be a JSON object.")
    return data


class LocalGemmaAudioClient:
    """Sends paired WAV clip bytes and aligned transcript text in the same loopback request."""

    def __init__(self, base_url: str, *, model: str = GEMMA_MODEL_LABEL, api_key: str = "", timeout: float = 120.0):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout = timeout
        self.opener = _local_opener()

    def analyze_clip(
        self,
        *,
        clip: dict,
        wav_bytes: bytes,
        prompt_text: str,
        cancel_event: Event | None = None,
    ) -> dict:
        if cancel_event and cancel_event.is_set():
            raise AudioNotesError("Analysis cancelled.")
        if float(clip["duration"]) > GEMMA_MAX_CLIP_SECONDS + 1e-3:
            raise AudioNotesError(
                f"Clip {clip['clip_id']} exceeds Gemma 4 E4B's {GEMMA_MAX_CLIP_SECONDS:.0f}s audio limit."
            )
        encoded_audio = base64.b64encode(wav_bytes).decode("ascii")
        url = (
            self.base_url
            if self.base_url.endswith("/chat/completions")
            else f"{self.base_url}/chat/completions"
            if self.base_url.endswith("/v1")
            else f"{self.base_url}/v1/chat/completions"
        )
        body = {
            "model": self.model,
            "temperature": 0,
            "chat_template_kwargs": {"enable_thinking": False},
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt_text},
                        {
                            "type": "input_audio",
                            "input_audio": {
                                "data": encoded_audio,
                                "format": "wav",
                            },
                        },
                    ],
                }
            ],
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers=headers,
        )
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            code = err.code
            err.close()
            raise AudioNotesError(f"Local Gemma server returned HTTP {code}. Stopped with no fallback.") from None
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError, ValueError) as exc:
            raise AudioNotesError(f"Local Gemma request failed: {exc}") from None
        finally:
            # Release encoded audio reference promptly.
            encoded_audio = ""

        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise AudioNotesError("Local Gemma reply missed choices[0].message.content.") from exc
        if not isinstance(content, str):
            raise AudioNotesError("Local Gemma reply content must be text.")
        return _parse_json_reply(content)


def build_clip_prompt(
    instructions: str,
    clip: dict,
    aligned_passages: list[dict],
) -> str:
    """Build the exact aligned transcript text sent alongside a single audio clip."""
    lines: list[str] = []
    for p in aligned_passages:
        clock = (
            f"{format_clock(p['start'])}-{format_clock(p['end'])}"
            if p.get("start") is not None
            else "untimed"
        )
        tag = f" [{p['tag']}]" if p.get("tag") else ""
        lines.append(f"[p:{p['passage_id']} | {clock}]{tag} {p['text']}")
    clip_header = (
        f"AUDIO CLIP: {clip['clip_id']} | "
        f"LOCAL OFFSET: {format_clock(clip['start'])}-{format_clock(clip['end'])} "
        f"({clip['duration']:.2f}s)"
    )
    return f"{instructions}\n\n{clip_header}\nALIGNED PASSAGES:\n" + "\n".join(lines)


def _dedupe_key(item: dict) -> str:
    title = re.sub(r"\s+", " ", str(item.get("title", "")).strip().lower())
    pids = tuple(sorted({int(s["passage_id"]) for s in item.get("sources", []) if isinstance(s.get("passage_id"), int)}))
    if not pids:
        pids = tuple(
            sorted(
                {
                    int(s["passage_id"])
                    for s in item.get("spans", [])
                    if isinstance(s, dict) and isinstance(s.get("passage_id"), int)
                }
            )
        )
    return f"{title}|{pids}"


def merge_clip_results(
    clip_results: list[dict],
    coverage: dict,
    *,
    label: str = "Audio + transcript",
) -> dict:
    """Combine ordered per-clip responses into one deduplicated study document payload."""
    concepts: list[dict] = []
    seen_concepts: set[str] = set()
    relations: list[dict] = []
    seen_relations: set[tuple[str, str, str]] = set()
    sections: list[dict] = []
    seen_sections: set[str] = set()
    formula_sheet: list[dict] = []
    seen_formulas: set[str] = set()
    checklist: list[dict] = []
    seen_checklist: set[str] = set()
    conflicts: list[dict] = []
    seen_conflicts: set[str] = set()
    reconstructions: list[dict] = []
    seen_reconstructions: set[str] = set()

    for result in clip_results:
        for c in result.get("concepts", []) if isinstance(result.get("concepts"), list) else []:
            if not isinstance(c, dict):
                continue
            key = _dedupe_key(c)
            if key in seen_concepts:
                continue
            seen_concepts.add(key)
            concepts.append(c)

        for r in result.get("concept_relations", []) if isinstance(result.get("concept_relations"), list) else []:
            if not isinstance(r, dict):
                continue
            rk = (
                str(r.get("from", "")).strip().lower(),
                str(r.get("to", "")).strip().lower(),
                str(r.get("relation", "sequence")).strip().lower(),
            )
            if not rk[0] or not rk[1] or rk in seen_relations:
                continue
            seen_relations.add(rk)
            relations.append(r)

        for sec in result.get("sections", []) if isinstance(result.get("sections"), list) else []:
            if not isinstance(sec, dict):
                continue
            title = str(sec.get("title", "")).strip()
            item_sig = tuple(
                re.sub(r"\s+", " ", str(it.get("text", "")).strip().lower())
                for it in (sec.get("items") or [])
                if isinstance(it, dict)
            )
            sk = f"{title.lower()}|{item_sig}"
            if sk in seen_sections:
                continue
            seen_sections.add(sk)
            sections.append(sec)

        for f in result.get("formula_sheet", []) if isinstance(result.get("formula_sheet"), list) else []:
            if not isinstance(f, dict):
                continue
            math_obj = f.get("math") if isinstance(f.get("math"), dict) else {}
            fkey = re.sub(r"\s+", " ", str(math_obj.get("text", f.get("label", ""))).strip().lower())
            if not fkey or fkey in seen_formulas:
                continue
            seen_formulas.add(fkey)
            formula_sheet.append(f)

        for ch in result.get("learning_checklist", []) if isinstance(result.get("learning_checklist"), list) else []:
            if not isinstance(ch, dict):
                continue
            ck = re.sub(r"\s+", " ", str(ch.get("text", "")).strip().lower())
            if not ck or ck in seen_checklist:
                continue
            seen_checklist.add(ck)
            checklist.append(ch)

        for cf in result.get("conflicts", []) if isinstance(result.get("conflicts"), list) else []:
            if not isinstance(cf, dict):
                continue
            cfk = (
                f"{cf.get('passage_id')}|"
                f"{str(cf.get('transcript_reading', '')).strip()}|"
                f"{str(cf.get('audio_reading', '')).strip()}"
            )
            if cfk in seen_conflicts:
                continue
            seen_conflicts.add(cfk)
            conflicts.append(cf)

        for rec in result.get("reconstructions", []) if isinstance(result.get("reconstructions"), list) else []:
            if not isinstance(rec, dict):
                continue
            rec_id = str(rec.get("id", "")).strip()
            ex_id = str(rec.get("example_id", "")).strip()
            gap_id = str(rec.get("gap_id", "")).strip()
            rk = f"{rec_id}|{ex_id}|{gap_id}"
            if rk in seen_reconstructions:
                continue
            seen_reconstructions.add(rk)
            reconstructions.append(rec)

    merged = {
        "label": label,
        "concepts": concepts,
        "concept_relations": relations,
        "sections": sections,
        "formula_sheet": formula_sheet,
        "learning_checklist": checklist,
        "conflicts": conflicts,
        "coverage": coverage,
    }
    if reconstructions:
        merged["reconstructions"] = reconstructions
    return merged
