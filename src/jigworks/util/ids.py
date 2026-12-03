"""Type-prefixed ULIDs: sortable, unique without coordination (decision D7)."""

from __future__ import annotations

from ulid import ULID

PREFIXES = {"run": "r", "job": "j", "lease": "l", "attempt": "a", "token": "t"}


def new_id(kind: str) -> str:
    """Return a new id such as ``r_01J9...`` for ``kind`` in :data:`PREFIXES`."""
    return f"{PREFIXES[kind]}_{ULID()}"
