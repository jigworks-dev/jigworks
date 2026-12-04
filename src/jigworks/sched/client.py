"""Talk to a running daemon over its Unix socket (decision D4)."""

from __future__ import annotations

import http.client
import json
import socket
from collections.abc import Callable
from pathlib import Path
from typing import Any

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
    def __init__(self, home: Home):
        self.home = home

    def alive(self) -> bool:
        path = self.home.socket
        if not path.exists():
            return False
        try:
            self.get("/status", timeout=3)
            return True
        except (OSError, DaemonError):
            return False

    def _request(
        self, method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 60
    ) -> Any:
        conn = _UnixConnection(str(self.home.socket), timeout=timeout)
        try:
            data = json.dumps(body).encode() if body is not None else None
            headers = {"Content-Type": "application/json"} if data else {}
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            payload = json.loads(resp.read() or b"{}")
            if resp.status >= 400:
                raise DaemonError(payload.get("error") or f"HTTP {resp.status}")
            return payload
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
