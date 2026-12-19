"""The CLI's sessions, per coordinator URL, in ``$XDG_CONFIG_HOME/hillab/credentials.json``
(default ``~/.config/hillab/``): the directory 0700, the file 0600, written atomically.

Keyed by the coordinator's normalized URL. ``HILLAB_TOKEN``, when set, wins over these
(``sched.client.credential_for``).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from hillab.util import hostos


def path() -> Path:
    return hostos.user_dir("config") / "credentials.json"


def normalize(url: str) -> str:
    """``https://Host:443/`` and ``https://host`` are one coordinator."""
    u = urlsplit(url.strip())
    scheme = (u.scheme or "https").lower()
    host = (u.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    port = u.port
    default = {"http": 80, "https": 443}.get(scheme)
    netloc = host + (f":{port}" if port and port != default else "")
    return f"{scheme}://{netloc}{u.path.rstrip('/')}"


def _read() -> dict[str, Any]:
    p = path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"schema_version": "1", "sessions": {}}
    if not isinstance(data, dict) or not isinstance(data.get("sessions"), dict):
        return {"schema_version": "1", "sessions": {}}
    return data


def _write(data: dict[str, Any]) -> None:
    p = path()
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(p.parent, 0o700)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".credentials-", suffix=".tmp")
    try:
        if sys.platform != "win32":  # Windows has no fchmod: the file is under the user's
            os.fchmod(fd, 0o600)  # own %LOCALAPPDATA%, which other users can't read
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _expired(entry: dict[str, Any]) -> bool:
    at = entry.get("expires_at")
    if not at:
        return False
    try:
        when = datetime.fromisoformat(str(at).replace("Z", "+00:00"))
    except ValueError:
        return False
    return when <= datetime.now(UTC)


def entry(url: str) -> dict[str, Any] | None:
    """This machine's entry for the coordinator (expired or not), without loading others."""
    got = _read()["sessions"].get(normalize(url))
    return got if isinstance(got, dict) else None


def urls() -> list[str]:
    return sorted(_read()["sessions"])


def load(url: str) -> str | None:
    """The session secret for this coordinator, if logged in and not expired."""
    e = entry(url)
    if e is None or _expired(e) or not e.get("session"):
        return None
    return str(e["session"])


def save(url: str, entry: dict[str, Any]) -> None:
    """Keep ``entry`` (``session``, ``person``, ``expires_at``) for this coordinator."""
    data = _read()
    data["sessions"][normalize(url)] = entry
    _write(data)


def delete(url: str) -> None:
    data = _read()
    if data["sessions"].pop(normalize(url), None) is not None:
        _write(data)
