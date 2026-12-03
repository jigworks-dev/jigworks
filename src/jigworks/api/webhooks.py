"""Forge webhooks (decision D15): GitHub, GitLab and Forgejo/Gitea on one endpoint.

A verified push or tag webhook makes the daemon poll that repo now, so the poller's rules decide
what runs (plan events, first-seen refs) and a webhook can't start anything polling wouldn't.
Pull request webhooks are acknowledged and ignored until trust levels and per-commit approval
exist (Phase 2a M4): PR code is untrusted.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass
from typing import Any

from jigworks.home import RepoConfig


@dataclass
class Hook:
    forge: str  # github | gitlab | gitea
    kind: str  # push | tag | pull_request | ping | other
    urls: list[str]  # the repo's URLs as the payload names them
    signature: str | None  # what to verify (header value)


def norm_url(url: str) -> str:
    """``git@github.com:o/r.git``, ``https://github.com/o/r`` and ``ssh://git@github.com/o/r.git``
    all become ``github.com/o/r``."""
    u = url.strip().rstrip("/")
    u = re.sub(r"^[a-z+]+://", "", u)
    u = re.sub(r"^[^@/]+@", "", u)
    m = re.match(r"^([^/:]+):(?!\d+/)(.*)$", u)  # scp-like host:path (not host:port/)
    if m:
        u = f"{m.group(1)}/{m.group(2)}"
    u = re.sub(r"^([^/]+):\d+/", r"\1/", u)  # drop a port
    u = u.removesuffix(".git")
    host, _, path = u.partition("/")
    return f"{host.lower()}/{path}"


def parse(headers: dict[str, str], body: bytes) -> Hook | None:
    h = {k.lower(): v for k, v in headers.items()}
    try:
        payload: dict[str, Any] = json.loads(body or b"{}")
    except ValueError:
        return None
    if "x-gitlab-event" in h:
        ev = h["x-gitlab-event"]
        kind = {"Push Hook": "push", "Tag Push Hook": "tag", "Merge Request Hook": "pull_request"}
        proj = payload.get("project") or {}
        urls = [proj.get(k) for k in ("git_http_url", "git_ssh_url", "web_url")]
        return Hook(
            "gitlab", kind.get(ev, "other"), [u for u in urls if u], h.get("x-gitlab-token")
        )
    gitea = h.get("x-forgejo-event") or h.get("x-gitea-event")
    ev = gitea or h.get("x-github-event")
    if ev is None:
        return None
    repo = payload.get("repository") or {}
    urls = [repo.get(k) for k in ("clone_url", "ssh_url", "html_url", "git_url")]
    if ev == "push":
        kind = "tag" if str(payload.get("ref", "")).startswith("refs/tags/") else "push"
    elif ev == "create" and payload.get("ref_type") == "tag":
        kind = "tag"
    else:
        kind = {"pull_request": "pull_request", "ping": "ping"}.get(ev, "other")
    sig = h.get("x-hub-signature-256")
    if gitea and not sig:
        sig = h.get("x-forgejo-signature") or h.get("x-gitea-signature")
    return Hook("gitea" if gitea else "github", kind, [u for u in urls if u], sig)


def verify(hook: Hook, secret: str, body: bytes) -> bool:
    if not hook.signature:
        return False
    if hook.forge == "gitlab":  # GitLab sends the secret itself
        return hmac.compare_digest(hook.signature, secret)
    want = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    got = hook.signature.removeprefix("sha256=")
    return hmac.compare_digest(got, want)


def match_repo(hook: Hook, repos: list[RepoConfig]) -> RepoConfig | None:
    names = {norm_url(u) for u in hook.urls}
    for r in repos:
        if norm_url(r.url) in names:
            return r
    return None
