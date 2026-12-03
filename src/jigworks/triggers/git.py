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


def ls_remote(url: str) -> dict[str, str]:
    """``refs/heads/main`` -> sha, for heads and tags (peeled tags win)."""
    refs: dict[str, str] = {}
    for line in _git(["ls-remote", "--heads", "--tags", url], timeout=60).splitlines():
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

    def fetch(self) -> Mirror:
        if not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _git(["clone", "--mirror", "--quiet", self.url, str(self.path)])
        else:
            _git(
                [
                    "fetch",
                    "--prune",
                    "--quiet",
                    "origin",
                    "+refs/heads/*:refs/heads/*",
                    "+refs/tags/*:refs/tags/*",
                ],
                cwd=self.path,
            )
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
