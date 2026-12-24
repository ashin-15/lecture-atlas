"""Account metadata separated from protected credentials (Secret 1 or 0600 file vault)."""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock, local
from typing import Protocol
from uuid import UUID, uuid4

SECRET_SCHEMA_NAME = "io.lecture_atlas.Credentials"
_TOKEN_SCRUB = re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/=]+", re.IGNORECASE)
_LEGACY_HOST_ID_RE = re.compile(r"^la-([0-9a-fA-F]{32})$")
_MAX_ERROR_CHARS = 280


def _normalize_host_id(raw_host_id: str) -> str:
    """Convert legacy la-<32-hex-uuid4> host IDs to RFC 4122 urn:uuid format."""
    match = _LEGACY_HOST_ID_RE.fullmatch(raw_host_id)
    if not match:
        return raw_host_id
    parsed = UUID(hex=match.group(1))
    if parsed.version != 4:
        return raw_host_id
    return parsed.urn


def scrub_secrets(text: str, secrets: tuple[str, ...] = ()) -> str:
    """Remove bearer tokens and known credential substrings and bound error length."""
    cleaned = _TOKEN_SCRUB.sub(r"\1[redacted]", str(text))
    for secret in secrets:
        if secret and len(secret) >= 6:
            cleaned = cleaned.replace(secret, "[redacted]")
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > _MAX_ERROR_CHARS:
        cleaned = cleaned[: _MAX_ERROR_CHARS - 1] + "…"
    return cleaned


def _atomic_write_private(path: Path, content: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _read_private_json(path: Path, *, require_0600: bool) -> dict:
    if not path.exists():
        return {}
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"Refusing to read symlinked vault file: {path.name}")
    if require_0600 and (info.st_mode & 0o077):
        os.chmod(path, 0o600)
        info = os.lstat(path)
        if info.st_mode & 0o077:
            raise ValueError(f"Vault file {path.name} permissions could not be restricted to 0600.")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Invalid format in {path.name}.")
    return data


class CredentialStore(Protocol):
    backend_name: str

    def get(self, key: str) -> str | None: ...

    def set(self, key: str, value: str) -> None: ...

    def delete(self, key: str) -> bool: ...


class MemoryStore:
    """In-memory store for isolated unit tests."""

    backend_name = "memory"

    def __init__(self):
        self._data: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self._data.get(key)

    def set(self, key: str, value: str) -> None:
        self._data[key] = value

    def delete(self, key: str) -> bool:
        self._data.pop(key, None)
        return True


class FileStore:
    """Strict 0600 local JSON credential store outside git, SQLite, browser storage, and logs."""

    backend_name = "file-0600"

    def __init__(self, path: Path):
        self.path = path

    def get(self, key: str) -> str | None:
        data = _read_private_json(self.path, require_0600=True)
        value = data.get(key)
        return value if isinstance(value, str) else None

    def set(self, key: str, value: str) -> None:
        data = _read_private_json(self.path, require_0600=True)
        data[key] = value
        _atomic_write_private(self.path, json.dumps(data, indent=2, sort_keys=True))

    def delete(self, key: str) -> bool:
        if not self.path.exists():
            return True
        data = _read_private_json(self.path, require_0600=True)
        if key in data:
            del data[key]
            _atomic_write_private(self.path, json.dumps(data, indent=2, sort_keys=True))
        return True


class Secret1Store:
    """OS keyring store backed by libsecret Secret 1 when a session keyring is available."""

    backend_name = "secret-1"

    def __init__(self):
        import gi

        gi.require_version("Secret", "1")
        from gi.repository import Secret

        self._secret = Secret
        self._schema = Secret.Schema.new(
            SECRET_SCHEMA_NAME,
            Secret.SchemaFlags.NONE,
            {"account_key": Secret.SchemaAttributeType.STRING},
        )
        Secret.password_lookup_sync(self._schema, {"account_key": "__probe__"}, None)

    def get(self, key: str) -> str | None:
        try:
            return self._secret.password_lookup_sync(self._schema, {"account_key": key}, None)
        except Exception as exc:
            raise ValueError("Could not read credential from the system keyring.") from exc

    def set(self, key: str, value: str) -> None:
        try:
            ok = self._secret.password_store_sync(
                self._schema,
                {"account_key": key},
                self._secret.COLLECTION_DEFAULT,
                f"Lecture Atlas ({key})",
                value,
                None,
            )
        except Exception as exc:
            raise ValueError("Could not store credential in the system keyring.") from exc
        if not ok:
            raise ValueError("Could not store credential in the system keyring.")

    def delete(self, key: str) -> bool:
        try:
            return bool(self._secret.password_clear_sync(self._schema, {"account_key": key}, None))
        except Exception as exc:
            raise ValueError("Could not remove credential from the system keyring.") from exc


def default_credential_store(directory: Path) -> CredentialStore:
    """Prefer Secret 1 OS keyring; fall back to strict 0600 file vault."""
    try:
        return Secret1Store()
    except Exception:
        return FileStore(directory / "credentials.vault.json")


def kept_model(chosen: str, listed, default: str) -> str:
    """A withdrawn choice is left empty for the person to pick again, never swapped for another model."""
    if not chosen:
        return default
    return chosen if chosen in listed else ""


@dataclass(frozen=True)
class AccountMeta:
    """Non-secret account metadata saved in accounts.json and shown in the picker."""

    id: str
    provider: str  # claude_code | chatgpt_plan | codex | claude_api; retired records stay listed but unusable
    label: str
    status: str  # connected | disconnected | error
    billing_note: str
    usage_note: str = ""
    identity: str = ""
    client_id: str = ""
    scopes: tuple[str, ...] = ()
    available_models: tuple[str, ...] = ()
    endpoint: str = ""
    model: str = ""
    expires_at: float = 0.0
    credential_backend: str = ""
    connected_at: str = ""
    last_error: str = ""
    model_names: dict[str, str] = field(default_factory=dict)  # display name per entry of available_models
    models_fetched_at: float = 0.0  # seconds since the epoch

    def to_public_dict(self) -> dict:
        data = asdict(self)
        data["scopes"] = list(self.scopes)
        data["available_models"] = list(self.available_models)
        return data


class AccountVault:
    """Thread-safe account metadata vault keeping credentials in each record's owning backend."""

    def __init__(
        self,
        directory: Path,
        store: CredentialStore | None = None,
        *,
        secret_store_factory=Secret1Store,
    ):
        self.directory = directory
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.meta_path = directory / "accounts.json"
        self.pending_registration_path = directory / "pending_registration.json"
        self.file_store = FileStore(directory / "credentials.vault.json")
        self._explicit_store = store
        self._secret_store_factory = secret_store_factory
        self._lock = RLock()
        self._session_locks: dict[str, RLock] = {}
        self._local = local()

    @contextmanager
    def _vault_lock(self):
        """Reentrant cross-process exclusive flock on .vault.lock (single open per thread)."""
        depth = getattr(self._local, "flock_depth", 0)
        if depth > 0:
            self._local.flock_depth = depth + 1
            try:
                yield
            finally:
                self._local.flock_depth = depth
            return
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_file = self.directory / ".vault.lock"
        fd = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self._local.flock_depth = 1
            yield
        finally:
            self._local.flock_depth = 0
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    @contextmanager
    def session_lock(self, account_id: str):
        """Serialize refresh, reconnect, and disconnect across threads and processes.

        Lock order is always _vault_lock() -> _lock so workers and UI writers never invert.
        """
        with self._vault_lock():
            with self._lock:
                lock = self._session_locks.get(account_id)
                if lock is None:
                    lock = RLock()
                    self._session_locks[account_id] = lock
            with lock:
                yield

    @property
    def backend_name(self) -> str:
        if self._explicit_store is not None:
            return self._explicit_store.backend_name
        return "secret-1 / file-0600"

    def _store_for_write(self) -> CredentialStore:
        if self._explicit_store is not None:
            return self._explicit_store
        try:
            return self._secret_store_factory()
        except Exception:
            return self.file_store

    def _store_for_backend(self, backend: str) -> CredentialStore:
        if self._explicit_store is not None:
            if backend and backend != self._explicit_store.backend_name:
                raise ValueError(
                    f"Credential is owned by '{backend}', which is not accessible right now."
                )
            return self._explicit_store
        if backend == "file-0600":
            return self.file_store
        if backend == "secret-1":
            try:
                return self._secret_store_factory()
            except Exception as exc:
                raise ValueError(
                    "System keyring (Secret 1) is unavailable; cannot access or remove this credential."
                ) from exc
        raise ValueError(f"Unknown credential backend '{backend}'.")

    def _load(self) -> dict:
        data = _read_private_json(self.meta_path, require_0600=True)
        return {
            "host_id": data.get("host_id", ""),
            "selected_id": data.get("selected_id"),
            "accounts": data.get("accounts", []),
        }

    def _save(self, host_id: str, selected_id: str | None, accounts: list[AccountMeta]) -> None:
        payload = {
            "host_id": host_id,
            "selected_id": selected_id,
            "accounts": [a.to_public_dict() for a in accounts],
        }
        _atomic_write_private(self.meta_path, json.dumps(payload, indent=2, sort_keys=True))

    def _parse_accounts(self, raw: list[dict]) -> list[AccountMeta]:
        result = []
        for item in raw:
            result.append(
                AccountMeta(
                    id=item["id"],
                    provider=item["provider"],
                    label=item["label"],
                    status=item.get("status", "connected"),
                    billing_note=item.get("billing_note", ""),
                    usage_note=item.get("usage_note", ""),
                    identity=item.get("identity", ""),
                    client_id=item.get("client_id", ""),
                    scopes=tuple(item.get("scopes", [])),
                    available_models=tuple(item.get("available_models", [])),
                    endpoint=item.get("endpoint", ""),
                    model=item.get("model", ""),
                    expires_at=float(item.get("expires_at", 0.0)),
                    credential_backend=item.get("credential_backend", ""),
                    connected_at=item.get("connected_at", ""),
                    last_error=item.get("last_error", ""),
                    model_names=dict(item.get("model_names") or {}),
                    models_fetched_at=float(item.get("models_fetched_at", 0.0)),
                )
            )
        return result

    def host_id(self) -> str:
        """Return a stable opaque host identifier persisted for this installation."""
        with self._vault_lock(), self._lock:
            state = self._load()
            hid = str(state.get("host_id") or "")
            if not hid:
                hid = uuid4().urn
                self._save(hid, state["selected_id"], self._parse_accounts(state["accounts"]))
            else:
                migrated = _normalize_host_id(hid)
                if migrated != hid:
                    hid = migrated
                    self._save(hid, state["selected_id"], self._parse_accounts(state["accounts"]))
            return hid

    def save_pending_registration(self, client_id: str) -> None:
        """Store an unverified issued client_id isolated from verified accounts for retry."""
        if not isinstance(client_id, str) or not client_id.strip():
            raise ValueError("Pending client_id must be a non-empty string.")
        with self._vault_lock(), self._lock:
            payload = {
                "client_id": client_id.strip(),
                "host_id": self.host_id(),
            }
            _atomic_write_private(
                self.pending_registration_path,
                json.dumps(payload, indent=2, sort_keys=True),
            )

    def pop_pending_registration(self) -> str | None:
        """Consume and return the pending issued client_id for the current host, if any."""
        with self._vault_lock(), self._lock:
            if not self.pending_registration_path.exists():
                return None
            try:
                data = _read_private_json(self.pending_registration_path, require_0600=True)
            except (ValueError, OSError):
                self.pending_registration_path.unlink(missing_ok=True)
                return None
            self.pending_registration_path.unlink(missing_ok=True)
            client_id = data.get("client_id")
            host_id = data.get("host_id")
            if (
                isinstance(client_id, str)
                and client_id.strip()
                and isinstance(host_id, str)
                and host_id == self.host_id()
            ):
                return client_id.strip()
            return None

    def list_accounts(self) -> list[AccountMeta]:
        with self._lock:
            return self._parse_accounts(self._load()["accounts"])

    def get_account(self, account_id: str) -> AccountMeta | None:
        with self._lock:
            return next(
                (a for a in self._parse_accounts(self._load()["accounts"]) if a.id == account_id),
                None,
            )

    def selected_id(self) -> str | None:
        with self._lock:
            state = self._load()
            sid = state["selected_id"]
            if sid and any(a["id"] == sid for a in state["accounts"]):
                return sid
            return None

    def selected_account(self) -> AccountMeta | None:
        with self._lock:
            state = self._load()
            sid = state["selected_id"]
            if not sid:
                return None
            return next(
                (a for a in self._parse_accounts(state["accounts"]) if a.id == sid),
                None,
            )

    def select(self, account_id: str | None) -> None:
        with self._vault_lock(), self._lock:
            state = self._load()
            accounts = self._parse_accounts(state["accounts"])
            if account_id is not None and not any(a.id == account_id for a in accounts):
                raise ValueError("Selected account does not exist.")
            self._save(state["host_id"], account_id, accounts)

    def upsert_account(
        self,
        meta: AccountMeta,
        secret_payload: dict | None = None,
        *,
        select: bool = False,
        require_keyring: bool = False,
    ) -> AccountMeta:
        """Save an account. require_keyring refuses the plaintext file fallback for a new secret."""
        with self._vault_lock(), self._lock:
            state = self._load()
            accounts = self._parse_accounts(state["accounts"])
            existing = next((a for a in accounts if a.id == meta.id), None)
            if not meta.connected_at:
                meta = replace(meta, connected_at=datetime.now(UTC).isoformat())

            written_store: CredentialStore | None = None
            previous_secret: str | None = None
            stale_store: CredentialStore | None = None
            if secret_payload is not None:
                if require_keyring and self._explicit_store is None:
                    try:
                        target_store = self._secret_store_factory()
                    except Exception:
                        raise ValueError(
                            "The system keyring is not available, so this key was not saved. "
                            "Unlock or start your keyring (Secret Service) and try again."
                        ) from None
                    if existing and existing.credential_backend and existing.credential_backend != target_store.backend_name:
                        stale_store = self._store_for_backend(existing.credential_backend)
                elif existing and existing.credential_backend:
                    target_store = self._store_for_backend(existing.credential_backend)
                else:
                    target_store = self._store_for_write()
                previous_secret = target_store.get(meta.id)
                target_store.set(meta.id, json.dumps(secret_payload))
                written_store = target_store
                meta = replace(meta, credential_backend=target_store.backend_name)
            elif existing and existing.credential_backend and not meta.credential_backend:
                meta = replace(meta, credential_backend=existing.credential_backend)

            updated = [a for a in accounts if a.id != meta.id] + [meta]
            selected = meta.id if select else state["selected_id"]
            try:
                self._save(state["host_id"], selected, updated)
            except Exception as meta_err:
                # Roll back the credential write so no orphan secret survives a failed metadata commit.
                if written_store is not None:
                    if previous_secret is None:
                        removed = written_store.delete(meta.id)
                        if not removed:
                            raise ValueError(
                                "Metadata save failed and credential rollback could not be confirmed."
                            ) from meta_err
                    else:
                        written_store.set(meta.id, previous_secret)
                raise
            if stale_store is not None:
                try:
                    stale_store.delete(meta.id)
                except ValueError:
                    pass
            return meta

    def update_model(self, account_id: str, model: str) -> AccountMeta:
        with self._vault_lock(), self._lock:
            state = self._load()
            accounts = self._parse_accounts(state["accounts"])
            target = next((a for a in accounts if a.id == account_id), None)
            if not target:
                raise ValueError("Selected account does not exist.")
            if target.available_models and model not in target.available_models:
                raise ValueError(f"Model '{model}' is not in this account's eligible model list.")
            updated = [replace(a, model=model) if a.id == account_id else a for a in accounts]
            self._save(state["host_id"], state["selected_id"], updated)
            return next(a for a in updated if a.id == account_id)

    def update_models(self, account_id: str, names: dict[str, str], *, fetched_at: float) -> AccountMeta:
        """Replace the model list. A chosen model that is no longer listed is left empty for the person to pick."""
        with self._vault_lock(), self._lock:
            state = self._load()
            accounts = self._parse_accounts(state["accounts"])
            target = next((a for a in accounts if a.id == account_id), None)
            if not target:
                raise ValueError("Selected account does not exist.")
            updated = replace(
                target,
                available_models=tuple(names),
                model_names=dict(names),
                models_fetched_at=fetched_at,
                model=kept_model(target.model, names, ""),
            )
            self._save(state["host_id"], state["selected_id"], [updated if a.id == account_id else a for a in accounts])
            return updated

    def get_secret(self, account_id: str) -> dict | None:
        with self._lock:
            acct = self.get_account(account_id)
            if not acct or not acct.credential_backend:
                return None
            store = self._store_for_backend(acct.credential_backend)
            raw = store.get(account_id)
            if not raw:
                return None
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError("Stored credential record is corrupt.")
            return data

    def update_secret(
        self,
        account_id: str,
        secret_payload: dict,
        *,
        expires_at: float | None = None,
        scopes: tuple[str, ...] | None = None,
    ) -> None:
        """Persist a newly rotated credential without restoring an already-consumed refresh token."""
        with self.session_lock(account_id):
            state = self._load()
            accounts = self._parse_accounts(state["accounts"])
            acct = next((a for a in accounts if a.id == account_id), None)
            if not acct:
                raise ValueError("Cannot refresh credentials for a disconnected account.")
            if not acct.credential_backend:
                raise ValueError("Account has no owning credential store.")
            store = self._store_for_backend(acct.credential_backend)
            store.set(account_id, json.dumps(secret_payload))
            updated = []
            for a in accounts:
                if a.id == account_id:
                    a = replace(
                        a,
                        expires_at=acct.expires_at if expires_at is None else expires_at,
                        scopes=acct.scopes if scopes is None else scopes,
                    )
                updated.append(a)
            self._save(state["host_id"], state["selected_id"], updated)

    def record_error(self, account_id: str, message: str) -> None:
        with self._vault_lock(), self._lock:
            state = self._load()
            accounts = self._parse_accounts(state["accounts"])
            acct = next((a for a in accounts if a.id == account_id), None)
            if not acct:
                return
            secret_values = ()
            if acct.credential_backend:
                try:
                    secret = self.get_secret(account_id) or {}
                    secret_values = tuple(v for v in secret.values() if isinstance(v, str))
                except Exception:
                    pass
            safe_message = scrub_secrets(message, secret_values)
            updated = [
                replace(a, status="error", last_error=safe_message) if a.id == account_id else a
                for a in accounts
            ]
            self._save(state["host_id"], state["selected_id"], updated)

    def clear_error(self, account_id: str) -> None:
        with self._vault_lock(), self._lock:
            state = self._load()
            accounts = self._parse_accounts(state["accounts"])
            updated = [
                replace(a, status="connected", last_error="") if a.id == account_id else a
                for a in accounts
            ]
            self._save(state["host_id"], state["selected_id"], updated)

    def disconnect(self, account_id: str) -> None:
        """Delete credential from its owning backend before removing account metadata."""
        with self._vault_lock(), self._lock:
            state = self._load()
            accounts = self._parse_accounts(state["accounts"])
            target = next((a for a in accounts if a.id == account_id), None)
            if target and target.credential_backend:
                store = self._store_for_backend(target.credential_backend)
                removed = store.delete(account_id)
                if not removed and store.get(account_id) is not None:
                    raise ValueError(
                        f"Could not remove credential from '{target.credential_backend}'. Account remains listed."
                    )
            remaining = [a for a in accounts if a.id != account_id]
            selected = state["selected_id"]
            if selected == account_id:
                selected = None
            self._save(state["host_id"], selected, remaining)

    def public_state(self) -> dict:
        """Safe UI payload containing zero secrets."""
        with self._lock:
            state = self._load()
            accounts = self._parse_accounts(state["accounts"])
            sid = state["selected_id"]
            if sid and not any(a.id == sid for a in accounts):
                sid = None
            return {
                "vault_backend": self.backend_name,
                "selected_id": sid,
                "accounts": [a.to_public_dict() for a in accounts],
            }
