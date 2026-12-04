"""API tokens for the TCP listener (decision D14).

Tokens live in ``<home>/tokens.json`` (mode 0600), stored as SHA-256 hashes: the secret is shown
once, at creation. Each token has scopes:

* ``read``: every GET.
* ``submit``: start runs.
* ``lab``: station operations (requalify, drain, leases, overrides, approvals, repro).
* ``agent``: a ``jigworks agent`` registering its stations (and nothing else).
* ``admin``: everything, including shutting the daemon down.

The Unix socket needs no token: only the daemon's user can open it.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
from pathlib import Path

from pydantic import BaseModel, Field

from jigworks.util.ids import new_id
from jigworks.util.timefmt import iso

SCOPES = ("read", "submit", "lab", "agent", "admin")
PREFIX = "jwt_"  # recognizable in logs and secret scanners


class TokenEntry(BaseModel):
    id: str
    name: str
    scopes: list[str]
    sha256: str
    created_at: str
    last_used_at: str | None = None


class TokenFile(BaseModel):
    schema_version: str = "1"
    tokens: list[TokenEntry] = Field(default_factory=list)


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


class TokenStore:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def _load(self) -> TokenFile:
        if not self.path.exists():
            return TokenFile()
        return TokenFile.model_validate_json(self.path.read_text())

    def _save(self, data: TokenFile) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(data.model_dump_json(indent=2))
        os.chmod(tmp, 0o600)
        tmp.replace(self.path)

    def create(self, name: str, scopes: list[str]) -> tuple[TokenEntry, str]:
        bad = [s for s in scopes if s not in SCOPES]
        if bad or not scopes:
            raise ValueError(f"scopes must be some of {', '.join(SCOPES)} (got {scopes})")
        secret = PREFIX + secrets.token_urlsafe(32)
        entry = TokenEntry(
            id=new_id("token"),
            name=name,
            scopes=sorted(set(scopes)),
            sha256=_hash(secret),
            created_at=iso(),
        )
        with self._lock:
            data = self._load()
            data.tokens.append(entry)
            self._save(data)
        return entry, secret

    def list(self) -> list[TokenEntry]:
        return self._load().tokens

    def revoke(self, token_id_or_name: str) -> bool:
        with self._lock:
            data = self._load()
            keep = [t for t in data.tokens if token_id_or_name not in (t.id, t.name)]
            if len(keep) == len(data.tokens):
                return False
            data.tokens = keep
            self._save(data)
            return True

    def check(self, secret: str) -> TokenEntry | None:
        """The token for this secret, or None. Records when it was last used."""
        digest = _hash(secret)
        with self._lock:
            data = self._load()
            for t in data.tokens:
                if hmac.compare_digest(t.sha256, digest):
                    t.last_used_at = iso()
                    self._save(data)
                    return t
        return None


def allows(entry: TokenEntry, scope: str) -> bool:
    return "admin" in entry.scopes or scope in entry.scopes
