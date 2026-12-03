"""Forge clients (decision D16): commit statuses and one PR comment edited in place, for GitHub,
GitLab and Forgejo/Gitea, over their REST APIs with a token from ``config.yaml``.

States are Jigworks' own (``pending``, ``success``, ``failure``, ``error``); each client maps
them to its forge's vocabulary.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

from jigworks.adapters.http import Http, HttpError, call, urllib_http
from jigworks.api.webhooks import norm_url
from jigworks.home import ForgeConfig, RepoConfig, resolve_secret

State = Literal["pending", "success", "failure", "error"]
DESCRIPTION_MAX = 140  # GitHub's limit; the others accept more
PAGE_LIMIT = 20  # comment pages to search for our own comment


class ForgeError(Exception):
    pass


@dataclass
class PullRequest:
    number: int  # GitHub/Gitea PR number; GitLab MR iid
    url: str | None = None


class Forge:
    kind = ""
    per_page = 100

    def __init__(self, api: str, project: str, token: str, http: Http | None = None):
        self.api = api.rstrip("/")
        self.project = project
        self.token = token
        self.http = http or urllib_http

    # -- subclass hooks
    def headers(self) -> dict[str, str]:
        raise NotImplementedError

    def set_status(self, sha: str, context: str, state: State, description: str, url: str | None):
        raise NotImplementedError

    def pull_request_for(self, sha: str) -> PullRequest | None:
        raise NotImplementedError

    def _comments_path(self, pr: PullRequest) -> str:
        raise NotImplementedError

    def _comment_path(self, pr: PullRequest, comment_id: int) -> str:
        raise NotImplementedError

    _edit_method = "PATCH"

    # -- shared
    def _call(self, method: str, path: str, body: Any = None) -> Any:
        return call(self.http, method, f"{self.api}{path}", self.headers(), body)

    def find_comment(self, pr: PullRequest, marker: str) -> int | None:
        path = self._comments_path(pr)
        for page in range(1, PAGE_LIMIT + 1):
            sep = "&" if "?" in path else "?"
            items = self._call("GET", f"{path}{sep}per_page={self.per_page}&page={page}") or []
            for c in items:
                if marker in (c.get("body") or ""):
                    return int(c["id"])
            if len(items) < self.per_page:
                return None
        return None

    def upsert_comment(
        self, pr: PullRequest, marker: str, body: str
    ) -> Literal["created", "updated"]:
        """One comment per PR (found by ``marker``), edited in place on later runs."""
        if marker not in body:
            body = f"{body}\n\n{marker}"
        existing = self.find_comment(pr, marker)
        if existing is None:
            self._call("POST", self._comments_path(pr), {"body": body})
            return "created"
        self._call(self._edit_method, self._comment_path(pr, existing), {"body": body})
        return "updated"


def _short(text: str) -> str:
    return text if len(text) <= DESCRIPTION_MAX else text[: DESCRIPTION_MAX - 1] + "…"


class GitHub(Forge):
    kind = "github"

    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def set_status(self, sha: str, context: str, state: State, description: str, url: str | None):
        body: dict[str, Any] = {
            "state": state,
            "context": context,
            "description": _short(description),
        }
        if url:
            body["target_url"] = url
        self._call("POST", f"/repos/{self.project}/statuses/{sha}", body)

    def pull_request_for(self, sha: str) -> PullRequest | None:
        prs = self._call("GET", f"/repos/{self.project}/commits/{sha}/pulls") or []
        open_prs = [p for p in prs if p.get("state") == "open"]
        if not open_prs:
            return None
        p = open_prs[0]
        return PullRequest(int(p["number"]), p.get("html_url"))

    def _comments_path(self, pr: PullRequest) -> str:
        return f"/repos/{self.project}/issues/{pr.number}/comments"

    def _comment_path(self, pr: PullRequest, comment_id: int) -> str:
        return f"/repos/{self.project}/issues/comments/{comment_id}"


class Gitea(GitHub):
    """Forgejo and Gitea (same API)."""

    kind = "gitea"
    per_page = 50  # the server's default maximum

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"token {self.token}"}

    def pull_request_for(self, sha: str) -> PullRequest | None:
        try:
            p = self._call("GET", f"/repos/{self.project}/commits/{sha}/pull")
        except HttpError as e:
            if e.status == 404:  # no PR for this commit
                return None
            raise
        if not p or p.get("state") != "open":
            return None
        return PullRequest(int(p["number"]), p.get("html_url"))

    def find_comment(self, pr: PullRequest, marker: str) -> int | None:
        path = self._comments_path(pr)
        for page in range(1, PAGE_LIMIT + 1):
            items = self._call("GET", f"{path}?limit={self.per_page}&page={page}") or []
            for c in items:
                if marker in (c.get("body") or ""):
                    return int(c["id"])
            if len(items) < self.per_page:
                return None
        return None


class GitLab(Forge):
    kind = "gitlab"
    _edit_method = "PUT"
    STATES = {"pending": "pending", "success": "success", "failure": "failed", "error": "failed"}

    @property
    def pid(self) -> str:
        return quote(self.project, safe="")

    def headers(self) -> dict[str, str]:
        return {"PRIVATE-TOKEN": self.token}

    def set_status(self, sha: str, context: str, state: State, description: str, url: str | None):
        body: dict[str, Any] = {
            "state": self.STATES[state],
            "name": context,
            "description": _short(description),
        }
        if url:
            body["target_url"] = url
        try:
            self._call("POST", f"/projects/{self.pid}/statuses/{sha}", body)
        except HttpError as e:
            # GitLab refuses to "move" a status to the state it's already in.
            if e.status == 400 and "transition" in str(e.body):
                return
            raise

    def pull_request_for(self, sha: str) -> PullRequest | None:
        mrs = self._call("GET", f"/projects/{self.pid}/repository/commits/{sha}/merge_requests")
        open_mrs = [m for m in mrs or [] if m.get("state") == "opened"]
        if not open_mrs:
            return None
        m = open_mrs[0]
        return PullRequest(int(m["iid"]), m.get("web_url"))

    def _comments_path(self, pr: PullRequest) -> str:
        return f"/projects/{self.pid}/merge_requests/{pr.number}/notes"

    def _comment_path(self, pr: PullRequest, comment_id: int) -> str:
        return f"/projects/{self.pid}/merge_requests/{pr.number}/notes/{comment_id}"


def forge_for(repo: RepoConfig, http: Http | None = None) -> Forge | None:
    """The forge client for a configured repo, or None when it has no ``forge`` section."""
    fc: ForgeConfig | None = repo.forge
    if fc is None:
        return None
    token = resolve_secret(fc.token)
    if not token:
        raise ForgeError(
            f"{repo.url}: forge.token is not set (or its environment variable is empty)"
        )
    host, _, path = norm_url(repo.url).partition("/")
    kind = fc.kind
    if kind is None:
        if host == "github.com":
            kind = "github"
        elif host.startswith("gitlab.") or host == "gitlab.com":
            kind = "gitlab"
        elif host == "codeberg.org":
            kind = "forgejo"
        else:
            raise ForgeError(f"{repo.url}: set forge.kind (github, gitlab, gitea or forgejo)")
    project = fc.project or path
    if kind == "github":
        api = fc.api or (
            "https://api.github.com" if host == "github.com" else f"https://{host}/api/v3"
        )
        return GitHub(api, project, token, http)
    if kind == "gitlab":
        return GitLab(fc.api or f"https://{host}/api/v4", project, token, http)
    return Gitea(fc.api or f"https://{host}/api/v1", project, token, http)
