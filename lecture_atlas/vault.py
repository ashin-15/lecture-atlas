"""Account metadata separated from protected credentials (Secret 1 or 0600 file vault)."""

from __future__ import annotations

import json
import os
import re
import stat
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol
from uuid import uuid4

SECRET_SCHEMA_NAME = "io.lecture_atlas.Credentials"
_TOKEN_SCRUB = re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/=]+", re.IGNORECASE)


def scrub_secrets(text: str, secrets: tuple[str, ...] = ()) -> str:
    """Remove bearer tokens and known credential substrings before logging or UI display."""
    cleaned = _TOKEN_SCRUB.sub(r"\1[redacted]", text)
    for secret in secrets:
        if secret and len(secret) >= 6:
            cleaned = cleaned.replace(secret, "[redacted]")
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

    def delete(self, key: str) -> None: ...


class MemoryStore:
    """In-memory store for isolated unit tests."""

    backend_name = "memory"

    def __init__(self):
        self._data: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self._data.get(key)

    def set(self, key: str, value: str) -> None:
        self._data[key] = value

    def delete(self, key: str) -> None:
        self._data.pop(key, None)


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

    def delete(self, key: str) -> None:
        if not self.path.exists():
            return
        data = _read_private_json(self.path, require_0600=True)
        if key in data:
            del data[key]
            _atomic_write_private(self.path, json.dumps(data, indent=2, sort_keys=True))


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
        # Probe keyring availability with a harmless lookup; never writes.
        Secret.password_lookup_sync(self._schema, {"account_key": "__probe__"}, None)

    def get(self, key: str) -> str | None:
        return self._secret.password_lookup_sync(self._schema, {"account_key": key}, None)

    def set(self, key: str, value: str) -> None:
        ok = self._secret.password_store_sync(
            self._schema,
            {"account_key": key},
            self._secret.COLLECTION_DEFAULT,
            f"Lecture Atlas ({key})",
            value,
            None,
        )
        if not ok:
            raise ValueError("Could not store credential in the system keyring.")

    def delete(self, key: str) -> None:
        self._secret.password_clear_sync(self._schema, {"account_key": key}, None)


def default_credential_store(directory: Path) -> CredentialStore:
    """Prefer Secret 1 OS keyring; fall back to strict 0600 file vault."""
    try:
        return Secret1Store()
    except Exception:
        return FileStore(directory / "credentials.vault.json")


@dataclass(frozen=True)
class AccountMeta:
    """Non-secret account metadata saved in accounts.json and shown in the picker."""

    id: str
    provider: str  # chatgpt_plan | local_model | prompt_pack | offline
    label: str
    status: str  # connected | disconnected | error
    billing_note: str
    usage_note: str = ""
    identity: str = ""
    scopes: tuple[str, ...] = ()
    endpoint: str = ""
    model: str = ""
    connected_at: str = ""
    last_error: str = ""

    def to_public_dict(self) -> dict:
        data = asdict(self)
        data["scopes"] = list(self.scopes)
        return data


class AccountVault:
    """Manages account metadata separately from secrets, with no preset account."""

    def __init__(self, directory: Path, store: CredentialStore | None = None):
        self.directory = directory
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.meta_path = directory / "accounts.json"
        self.store = store if store is not None else default_credential_store(directory)

    def _load(self) -> dict:
        data = _read_private_json(self.meta_path, require_0600=True)
        return {
            "selected_id": data.get("selected_id"),
            "accounts": data.get("accounts", []),
        }

    def _save(self, selected_id: str | None, accounts: list[AccountMeta]) -> None:
        payload = {
            "selected_id": selected_id,
            "accounts": [a.to_public_dict() for a in accounts],
        }
        _atomic_write_private(self.meta_path, json.dumps(payload, indent=2, sort_keys=True))

    def list_accounts(self) -> list[AccountMeta]:
        raw = self._load()["accounts"]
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
                    scopes=tuple(item.get("scopes", [])),
                    endpoint=item.get("endpoint", ""),
                    model=item.get("model", ""),
                    connected_at=item.get("connected_at", ""),
                    last_error=item.get("last_error", ""),
                )
            )
        return result

    def selected_id(self) -> str | None:
        sid = self._load()["selected_id"]
        if sid and any(a.id == sid for a in self.list_accounts()):
            return sid
        return None

    def selected_account(self) -> AccountMeta | None:
        sid = self.selected_id()
        if not sid:
            return None
        return next((a for a in self.list_accounts() if a.id == sid), None)

    def select(self, account_id: str | None) -> None:
        accounts = self.list_accounts()
        if account_id is not None and not any(a.id == account_id for a in accounts):
            raise ValueError("Selected account does not exist.")
        self._save(account_id, accounts)

    def upsert_account(
        self,
        meta: AccountMeta,
        secret_payload: dict | None = None,
        *,
        select: bool = False,
    ) -> AccountMeta:
        if not meta.connected_at:
            meta = replace(meta, connected_at=datetime.now(timezone.utc).isoformat())
        if secret_payload is not None:
            self.store.set(meta.id, json.dumps(secret_payload))
        accounts = [a for a in self.list_accounts() if a.id != meta.id]
        accounts.append(meta)
        selected = meta.id if select else self.selected_id()
        self._save(selected, accounts)
        return meta

    def get_secret(self, account_id: str) -> dict | None:
        raw = self.store.get(account_id)
        if not raw:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("Stored credential record is corrupt.")
        return data

    def record_error(self, account_id: str, message: str) -> None:
        secret_values = ()
        try:
            secret = self.get_secret(account_id) or {}
            secret_values = tuple(v for v in secret.values() if isinstance(v, str))
        except Exception:
            pass
        safe_message = scrub_secrets(message, secret_values)
        accounts = [
            replace(a, status="error", last_error=safe_message) if a.id == account_id else a
            for a in self.list_accounts()
        ]
        self._save(self.selected_id(), accounts)

    def disconnect(self, account_id: str) -> None:
        self.store.delete(account_id)
        accounts = [a for a in self.list_accounts() if a.id != account_id]
        selected = self.selected_id()
        if selected == account_id:
            selected = None
        self._save(selected, accounts)

    def public_state(self) -> dict:
        """Safe UI payload containing zero secrets."""
        return {
            "vault_backend": self.store.backend_name,
            "selected_id": self.selected_id(),
            "accounts": [a.to_public_dict() for a in self.list_accounts()],
        }
