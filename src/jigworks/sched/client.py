"""Talk to a running daemon over its Unix socket (decision D4)."""

from __future__ import annotations

import http.client
import json
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jigworks.home import Home


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float = 60):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._path)
        self.sock = s


class DaemonError(Exception):
    pass


class DaemonClient:
    """The daemon's API: over its Unix socket (``home``), or over TCP (``url`` and a token)."""

    def __init__(self, home: Home | None, url: str | None = None, token: str | None = None):
        if home is None and url is None:
            raise ValueError("give a home (Unix socket) or a url")
        self.home = home
        self.url = urlsplit(url) if url else None
        self.token = token

    def _connection(self, timeout: float) -> http.client.HTTPConnection:
        if self.url is None:
            assert self.home is not None
            return _UnixConnection(str(self.home.socket), timeout=timeout)
        cls = (
            http.client.HTTPSConnection
            if self.url.scheme == "https"
            else http.client.HTTPConnection
        )
        return cls(self.url.netloc, timeout=timeout)

    def alive(self) -> bool:
        if self.url is None:
            assert self.home is not None
            if not self.home.socket.exists():
                return False
        try:
            self.get("/status", timeout=3)
            return True
        except (OSError, DaemonError):
            return False

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 60
    ) -> Any:
        conn = self._connection(timeout)
        try:
            data = json.dumps(body).encode() if body is not None else None
            headers = {"Content-Type": "application/json"} if data else {}
            if self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            if self.url is not None:
                path = self.url.path.rstrip("/") + path
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            payload = json.loads(resp.read() or b"{}")
            if resp.status >= 400:
                raise DaemonError(payload.get("error") or f"HTTP {resp.status}")
            return payload
        finally:
            conn.close()

    def get_bytes(self, path: str, timeout: float = 60) -> bytes:
        """A raw GET (an attachment); errors as for JSON calls."""
        conn = self._connection(timeout)
        try:
            headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
            if self.url is not None:
                path = self.url.path.rstrip("/") + path
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            data = resp.read()
            if resp.status >= 400:
                try:
                    msg = json.loads(data).get("error")
                except ValueError:
                    msg = None
                raise DaemonError(msg or f"HTTP {resp.status}")
            return data
        finally:
            conn.close()

    def get(self, path: str, timeout: float = 60) -> Any:
        return self._request("GET", path, timeout=timeout)

    def post(self, path: str, body: dict[str, Any], timeout: float = 60) -> Any:
        return self._request("POST", path, body, timeout=timeout)

    def submit(self, body: dict[str, Any]) -> str:
        return self.post("/runs", body)["run_id"]

    def follow(
        self, run_id: str, listener: Callable[[str, dict[str, Any]], None] | None
    ) -> dict[str, Any]:
        after = 0
        while True:
            res = self.get(f"/runs/{run_id}/events?after={after}&wait=10", timeout=45)
            for ev in res["events"]:
                if listener is not None:
                    listener(ev["kind"], ev["data"])
            after = res["next"]
            if res["done"]:
                break
        return self.get(f"/runs/{run_id}")

    def submit_and_follow(
        self,
        req: Any,
        listener: Callable[[str, dict[str, Any]], None] | None,
        inventory: Path | None = None,
    ) -> dict[str, Any]:
        from jigworks.sched.daemon import request_to_json

        body = request_to_json(req, inventory=str(inventory.resolve()) if inventory else None)
        body["trigger"] = "manual"
        run_id = self.submit(body)
        return self.follow(run_id, listener)
