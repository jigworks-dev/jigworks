"""Git plumbing for triggers: bare mirrors, ref listing, per-run worktrees."""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
from pathlib import Path


class GitError(Exception):
    pass


def _git(args: list[str], cwd: Path | None = None, timeout: float = 300) -> str:
    try:
        out = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitError(f"git {' '.join(args)}: {e}") from e
    if out.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {out.stderr.strip()[-500:]}")
    return out.stdout


def slug(url: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", url.rstrip("/").split("/")[-1].removesuffix(".git"))[
        :40
    ]
    return f"{name}-{hashlib.sha256(url.encode()).hexdigest()[:8]}"


# Pull/merge request heads: GitHub and Forgejo/Gitea, then GitLab.
PR_REF_PATTERNS = ("refs/pull/*/head", "refs/merge-requests/*/head")


def pr_number(full_ref: str) -> int | None:
    """``refs/pull/12/head`` -> 12 (GitLab: ``refs/merge-requests/12/head``)."""
    parts = full_ref.split("/")
    if len(parts) == 4 and parts[1] in ("pull", "merge-requests") and parts[3] == "head":
        return int(parts[2]) if parts[2].isdigit() else None
    return None


def ls_remote(url: str, pull_requests: bool = False) -> dict[str, str]:
    """``refs/heads/main`` -> sha, for heads and tags (peeled tags win), and PR heads if asked."""
    refs: dict[str, str] = {}
    args = ["ls-remote", url, "refs/heads/*", "refs/tags/*"]
    if pull_requests:
        args += list(PR_REF_PATTERNS)
    for line in _git(args, timeout=60).splitlines():
        sha, _, ref = line.partition("\t")
        if ref.endswith("^{}"):
            refs[ref[:-3]] = sha
        else:
            refs.setdefault(ref, sha)
    return refs


class Mirror:
    def __init__(self, repos_dir: Path, url: str):
        self.url = url
        self.path = repos_dir / f"{slug(url)}.git"

    def fetch(self, pull_requests: bool = False) -> Mirror:
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _git(["clone", "--mirror", "--quiet", self.url, str(self.path)])
        refspecs = ["+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*"]
        if pull_requests:
            refspecs += [f"+{p}:{p}" for p in PR_REF_PATTERNS]
        _git(["fetch", "--prune", "--quiet", "origin", *refspecs], cwd=self.path)
        return self

    def resolve(self, ref: str) -> str:
        for candidate in (ref, f"refs/heads/{ref}", f"refs/tags/{ref}"):
            try:
                return _git(
                    ["rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"], cwd=self.path
                ).strip()
            except GitError:
                continue
        raise GitError(f"{self.url}: no ref {ref!r}")

    def on_branch_or_tag(self, sha: str) -> bool:
        """True if a branch or tag of the repo contains ``sha`` (so it isn't only a PR head)."""
        try:
            out = _git(
                [
                    "for-each-ref",
                    "--count=1",
                    f"--contains={sha}",
                    "--format=%(refname)",
                    "refs/heads",
                    "refs/tags",
                ],
                cwd=self.path,
            )
        except GitError:
            return False
        return bool(out.strip())

    def default_branch(self) -> str | None:
        """The remote's default branch (the mirror's HEAD), e.g. ``main``."""
        try:
            ref = _git(["symbolic-ref", "--quiet", "HEAD"], cwd=self.path).strip()
        except GitError:
            return None
        return ref.removeprefix("refs/heads/") or None

    def show(self, sha: str, path: str) -> str | None:
        try:
            return _git(["show", f"{sha}:{path}"], cwd=self.path)
        except GitError:
            return None

    def checkout(self, sha: str, dest: Path) -> Path:
        if dest.exists():
            self.remove_checkout(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        _git(["worktree", "add", "--detach", "--force", str(dest), sha], cwd=self.path)
        return dest

    def remove_checkout(self, dest: Path) -> None:
        try:
            _git(["worktree", "remove", "--force", str(dest)], cwd=self.path)
        except GitError:
            shutil.rmtree(dest, ignore_errors=True)
            _git(["worktree", "prune"], cwd=self.path)
