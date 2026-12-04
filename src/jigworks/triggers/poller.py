"""Poll git remotes with ``git ls-remote``; no open ports.

Only refs matching the plan's ``events.push.branches`` and ``events.tag.tags`` trigger runs. With
``repos[].pull_requests``, PR heads (``refs/pull/N/head``) trigger ``pr`` runs when the default
branch's plan has an ``events.pr`` (a fork can't opt a repo in); the daemon decides their trust
(D17). A PR head that is also a branch head is skipped: the push run covers it. The first poll
of a repo records every ref without triggering, so starting the daemon doesn't re-run history.
"""

from __future__ import annotations

import fnmatch
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from jigworks.home import RepoConfig
from jigworks.plan.models import Plan
from jigworks.triggers.git import GitError, Mirror, ls_remote, pr_number
from jigworks.util.yamlio import load_yaml

log = logging.getLogger("jigworks.poller")


@dataclass
class Trigger:
    repo: str
    ref: str  # short name: main, v1.2.0
    full_ref: str
    sha: str
    event: str  # push | tag | pr
    priority: str
    pr: int | None = None
    project: str | None = None
    base_branches: list[str] | None = None  # pr: the plan's events.pr.branches (base branches)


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
        refs = ls_remote(repo.url, repo.pull_requests)
    except GitError as e:
        log.warning("poll %s: %s", repo.url, e)
        return []
    changed = {r: sha for r, sha in refs.items() if seen.get(r) != sha}
    if not changed:
        return []
    triggers: list[Trigger] = []
    mirror = Mirror(repos_dir, repo.url)
    if not first_poll:
        try:
            mirror.fetch(repo.pull_requests)
        except GitError as e:
            log.warning("fetch %s: %s", repo.url, e)
            return []
    branch_heads = {sha for r, sha in refs.items() if r.startswith("refs/heads/")}
    for full_ref, sha in sorted(changed.items()):
        record(full_ref, sha)
        if first_poll:
            continue
        number = pr_number(full_ref)
        if number is not None:
            if sha in branch_heads:
                continue
            t = _pr_trigger(repo, mirror, number, full_ref, sha)
            if t is not None:
                triggers.append(t)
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
        triggers.append(Trigger(repo.url, short, full_ref, sha, ev[0], ev[1], project=plan.name))
    return triggers


def _pr_trigger(
    repo: RepoConfig, mirror: Mirror, number: int, full_ref: str, sha: str
) -> Trigger | None:
    """A ``pr`` run for a PR head, if the default branch's plan asks for one."""
    default = mirror.default_branch() or "main"
    text = mirror.show(f"refs/heads/{default}", repo.plan)
    if text is None:
        return None
    try:
        plan = Plan.model_validate(load_yaml(text, name=f"{repo.url}@{default}:{repo.plan}").data)
    except Exception as e:
        log.warning("%s@%s: plan does not load: %s", repo.url, default, e)
        return None
    ev = plan.events.get("pr")
    if ev is None:
        return None
    return Trigger(
        repo.url,
        f"pull/{number}",
        full_ref,
        sha,
        "pr",
        "pr",
        pr=number,
        project=plan.name,
        base_branches=ev.branches,
    )
