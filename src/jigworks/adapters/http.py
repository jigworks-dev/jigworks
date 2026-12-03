"""A small JSON-over-HTTP helper for the adapters (no extra dependency).

Adapters take an ``Http`` callable so tests can replay recorded responses.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

from jigworks import __version__

# (method, url, headers, json body or None) -> (status, parsed body or None)
Http = Callable[[str, str, dict[str, str], Any], tuple[int, Any]]

TIMEOUT_S = 15


class HttpError(Exception):
    def __init__(self, status: int, url: str, body: Any):
        self.status = status
        self.url = url
        self.body = body
        detail = body.get("message") if isinstance(body, dict) else body
        super().__init__(f"HTTP {status} from {url.split('?')[0]}: {str(detail)[:200]}")


def urllib_http(method: str, url: str, headers: dict[str, str], body: Any) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode()
    h = {"User-Agent": f"jigworks/{__version__}", "Accept": "application/json", **headers}
    if data is not None:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            return resp.status, _parse(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, _parse(e.read())


def _parse(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode(errors="replace")


def call(http: Http, method: str, url: str, headers: dict[str, str], body: Any = None) -> Any:
    """Make a request; raise ``HttpError`` on a non-2xx status."""
    status, parsed = http(method, url, headers, body)
    if not 200 <= status < 300:
        raise HttpError(status, url, parsed)
    return parsed
