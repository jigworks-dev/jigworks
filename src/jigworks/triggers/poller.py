"""Poll git remotes with ``git ls-remote``; no open ports.

Only refs matching the plan's ``events.push.branches`` and ``events.tag.tags`` trigger runs. PR
refs are never polled (PR code is untrusted). The first poll of a repo records every ref without
triggering, so starting the daemon doesn't re-run history.
"""

from __future__ import annotations

import fnmatch
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from jigworks.home import RepoConfig
from jigworks.plan.models import Plan
from jigworks.triggers.git import GitError, Mirror, ls_remote
from jigworks.util.yamlio import load_yaml

log = logging.getLogger("jigworks.poller")


@dataclass
class Trigger:
    repo: str
    ref: str  # short name: main, v1.2.0
    full_ref: str
    sha: str
    event: str  # push | tag
    priority: str


def _matches(name: str, patterns: list[str] | None) -> bool:
    return patterns is None or any(fnmatch.fnmatchcase(name, p) for p in patterns)


def event_for(plan: Plan, full_ref: str) -> tuple[str, str] | None:
    """(event, priority) for a ref, or None when the plan doesn't trigger on it."""
    if full_ref.startswith("refs/heads/"):
        branch = full_ref.removeprefix("refs/heads/")
        ev = plan.events.get("push")
        if ev is not None and _matches(branch, ev.branches):
            release = branch.startswith("release")
            return "push", "release" if release else "pr"
        return None
    if full_ref.startswith("refs/tags/"):
        tag = full_ref.removeprefix("refs/tags/")
        ev = plan.events.get("tag")
        if ev is not None and _matches(tag, ev.tags):
            return "tag", "release"
    return None


def poll_repo(
    repo: RepoConfig,
    repos_dir: Path,
    seen: dict[str, str],
    record: Callable[[str, str], None],
    first_poll: bool,
) -> list[Trigger]:
    """Compare remote refs with ``seen``; return the runs to start."""
    try:
        refs = ls_remote(repo.url)
    except GitError as e:
        log.warning("poll %s: %s", repo.url, e)
        return []
    changed = {
        r: sha
        for r, sha in refs.items()
        if seen.get(r) != sha and r.startswith(("refs/heads/", "refs/tags/"))
    }
    if not changed:
        return []
    triggers: list[Trigger] = []
    mirror = Mirror(repos_dir, repo.url)
    if not first_poll:
        try:
            mirror.fetch()
        except GitError as e:
            log.warning("fetch %s: %s", repo.url, e)
            return []
    for full_ref, sha in sorted(changed.items()):
        record(full_ref, sha)
        if first_poll:
            continue
        text = mirror.show(sha, repo.plan)
        if text is None:
            continue
        try:
            plan = Plan.model_validate(
                load_yaml(text, name=f"{repo.url}@{sha[:10]}:{repo.plan}").data
            )
        except Exception as e:
            log.warning("%s@%s: plan does not load: %s", repo.url, sha[:10], e)
            continue
        ev = event_for(plan, full_ref)
        if ev is None:
            continue
        short = full_ref.split("/", 2)[2]
        triggers.append(Trigger(repo.url, short, full_ref, sha, ev[0], ev[1]))
    return triggers
