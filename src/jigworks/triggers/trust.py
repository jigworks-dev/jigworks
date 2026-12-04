"""Who counts as trusted, and per-commit approval (decision D17).

* Pushes to the polled repo's branches are ``trusted`` (the pusher has write access).
* A PR whose head branch lives in the repo itself, or whose author has write access, is
  ``trusted``. A PR from a fork by anyone else is ``untrusted``; without a forge configured,
  every PR is (the author can't be checked).
* An untrusted commit becomes ``approved`` when a maintainer runs ``jigworks approve <sha>`` or
  comments ``/jigworks approve <sha>`` on the PR. The comment names the commit, so a push that
  lands while the maintainer is typing can't ride on the approval. A new commit needs a new
  approval.

Approvals live in ``<home>/approvals.json``, keyed by repo and full commit SHA.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jigworks.adapters.forge import Comment, Forge, PullInfo
from jigworks.api.webhooks import norm_url
from jigworks.util.fs import atomic_write_text
from jigworks.util.timefmt import iso

log = logging.getLogger("jigworks.trust")

APPROVE = re.compile(r"^\s*/jigworks\s+approve\s+([0-9a-fA-F]{7,40})\b", re.MULTILINE)


class ApprovalStore:
    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict[str, dict[str, dict[str, Any]]]:
        if not self.path.exists():
            return {}
        return json.loads(self.path.read_text())

    def get(self, repo: str, sha: str) -> dict[str, Any] | None:
        return self.load().get(norm_url(repo), {}).get(sha)

    def add(self, repo: str, sha: str, *, by: str, via: str, pr: int | None) -> dict[str, Any]:
        data = self.load()
        entry = {"by": by, "at": iso(), "via": via, **({"pr": pr} if pr is not None else {})}
        data.setdefault(norm_url(repo), {})[sha] = entry
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(self.path, json.dumps(data, indent=2, sort_keys=True) + "\n")
        return entry


@dataclass
class PrDecision:
    run: bool
    trust: str = "untrusted"
    author: str | None = None
    base_ref: str | None = None
    why: str = ""


def decide_pr(
    forge: Forge | None, number: int, sha: str, base_branches: list[str] | None
) -> PrDecision:
    """Whether to run a PR head, and its trust. Forge errors mean ``untrusted``."""
    if forge is None:
        return PrDecision(True, "untrusted", why="no forge configured: PR authors can't be checked")
    try:
        info: PullInfo = forge.pull(number)
    except Exception as e:
        log.warning("PR %s: %s; treating it as untrusted", number, e)
        return PrDecision(True, "untrusted", why=f"PR lookup failed: {e}")
    if not info.open:
        return PrDecision(False, why="closed")
    if info.head_sha and info.head_sha != sha:
        return PrDecision(False, why="head moved on; the next poll runs the new head")
    if base_branches is not None and not any(
        fnmatch.fnmatchcase(info.base_ref, p) for p in base_branches
    ):
        return PrDecision(False, why=f"base {info.base_ref} not in events.pr.branches")
    if not info.from_fork:
        return PrDecision(True, "trusted", info.author, info.base_ref, "branch in this repo")
    try:
        writer = forge.can_write(info.author, info.author_id)
    except Exception as e:
        log.warning("PR %s: permission check: %s; treating it as untrusted", number, e)
        writer = False
    if writer:
        return PrDecision(True, "trusted", info.author, info.base_ref, "author has write access")
    return PrDecision(True, "untrusted", info.author, info.base_ref, "fork PR")


def approve_commands(comments: list[Comment], sha: str) -> list[Comment]:
    """Comments that approve ``sha`` (by prefix), oldest first."""
    sha = sha.lower()
    return [
        c
        for c in comments
        # Jigworks' own PR comment shows the command, posted with a token that can write.
        if "<!-- jigworks:" not in c.body
        and any(sha.startswith(m.lower()) for m in APPROVE.findall(c.body))
    ]


def approver(forge: Forge, comments: list[Comment], sha: str) -> Comment | None:
    """The first approving comment by someone with write access."""
    for c in approve_commands(comments, sha):
        try:
            if forge.can_write(c.author, c.author_id):
                return c
        except Exception as e:
            log.warning("approval by %s: permission check: %s", c.author, e)
    return None
