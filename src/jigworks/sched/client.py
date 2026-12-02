"""Talk to a running daemon over its Unix socket (decision D4)."""

from __future__ import annotations

import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any

from jigworks.home import Home


class DaemonClient:
    def __init__(self, home: Home):
        self.home = home

    def alive(self) -> bool:
        path = self.home.socket
        if not path.exists():
            return False
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(1)
        try:
            s.connect(str(path))
            return True
        except OSError:
            return False
        finally:
            s.close()

    def submit_and_follow(
        self,
        req: Any,
        listener: Callable[[str, dict[str, Any]], None] | None,
        inventory: Path | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError
