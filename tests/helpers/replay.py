"""Replay recorded HTTP responses to the adapters and record what they sent."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

FORGE = Path(__file__).parents[1] / "fixtures" / "forge"


def fixture(name: str) -> Any:
    return json.loads((FORGE / name).read_text())


@dataclass
class Call:
    method: str
    url: str
    headers: dict[str, str]
    body: Any


@dataclass
class Replay:
    """Routes are (method, URL regex, status, body or fixture path); first match wins.
    Unmatched requests get 404."""

    routes: list[tuple[str, str, int, Any]] = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)

    def on(self, method: str, pattern: str, status: int = 200, body: Any = None) -> Replay:
        self.routes.append((method, pattern, status, body))
        return self

    def __call__(
        self, method: str, url: str, headers: dict[str, str], body: Any
    ) -> tuple[int, Any]:
        self.calls.append(Call(method, url, headers, body))
        for m, pattern, status, resp in self.routes:
            if m == method and re.search(pattern, url):
                if isinstance(resp, str) and resp.endswith(".json"):
                    resp = fixture(resp)
                return status, resp
        return 404, {"message": "Not Found"}

    def sent(self, method: str, pattern: str = "") -> list[Call]:
        return [c for c in self.calls if c.method == method and re.search(pattern, c.url)]
