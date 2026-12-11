"""The Jigworks home directory (decision D1) and its ``config.yaml`` (decision D3)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from jigworks.util.yamlio import load_yaml


def resolve_secret(value: str | None) -> str | None:
    """A config secret: ``env:NAME`` reads the environment; anything else is the value."""
    if value and value.startswith("env:"):
        return os.environ.get(value[4:]) or None
    return value


class ForgeConfig(BaseModel):
    """Where to publish commit statuses and the PR comment for a repo (decision D16)."""

    model_config = ConfigDict(extra="forbid")
    # github | gitlab | gitea (Forgejo too); None: from the host (github.com, gitlab.*)
    kind: Literal["github", "gitlab", "gitea", "forgejo"] | None = None
    api: str | None = None  # default: https://api.github.com, https://<host>/api/v4 or /api/v1
    project: str | None = None  # owner/repo (GitLab: group/project); default: from the URL
    token: str | None = None  # "env:NAME" (recommended) or the token itself
    statuses: bool = True
    pr_comment: bool = True


class RepoConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str
    name: str | None = None
    poll_interval: str | int = "60s"
    plan: str = "jigworks.yaml"
    # Shared secret for this repo's webhooks (GitHub, GitLab, Forgejo/Gitea). "env:NAME" reads
    # it from the environment. A verified push webhook makes the daemon poll the repo now.
    webhook_secret: str | None = None
    forge: ForgeConfig | None = None
    # Poll pull/merge request heads too (refs/pull/*/head, refs/merge-requests/*/head). PRs from
    # forks are untrusted until approved (decision D17); the plan needs an ``events.pr``.
    pull_requests: bool = False

    def secret(self) -> str | None:
        return resolve_secret(self.webhook_secret)


class ApiConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # TCP listener for the HTTP API, e.g. "127.0.0.1:8470" or "0.0.0.0:8470"; off by default
    # (the CLI uses the Unix socket). Every TCP request needs a token (`jigworks token create`).
    # Put TLS in front with a reverse proxy.
    listen: str | None = None


NotifyEvent = Literal["main_failed", "main_fixed", "quarantined"]


class NotifyConfig(BaseModel):
    """A chat room to tell about failures on main and station quarantines (incoming webhooks)."""

    model_config = ConfigDict(extra="forbid")
    kind: Literal["slack", "matrix", "zulip", "ntfy"] = "slack"
    url: str  # the incoming webhook URL (ntfy: the topic's URL); "env:NAME" reads the environment
    token: str | None = None  # ntfy access token, for servers that require one; "env:NAME"
    events: list[NotifyEvent] = Field(
        default_factory=lambda: ["main_failed", "main_fixed", "quarantined"]
    )
    branches: list[str] = Field(default_factory=lambda: ["main", "master"])


class HealthConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    canary_idle: str | int | None = "30m"  # null disables canaries before a lease
    ewma_alpha: float = 0.3
    quarantine_threshold: float = 0.5
    quarantine_min_jobs: int = 4
    retry_budget: int = 2
    requalify_cycles: int = 3
    # Reflash the station's canary after every job and lease, so no test's firmware (or a
    # half-flashed image) is left running and the next job starts from a known state.
    reflash_after_job: bool = True
    notify_command: str | None = None


class WorkerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    host: int = 2
    emulated: int = 2
    build: int = 1


class AdaptersConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    git_notes: bool = False


class ReportConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    auto: bool = True  # regenerate after every run
    out: str | None = None  # default <home>/report
    history: int = 20
    # Where the report is served (e.g. https://bench.example.com/jigworks); statuses, PR
    # comments and chat messages link to it.
    url: str | None = None


class TrustConfig(BaseModel):
    """What untrusted code (PRs from forks, by authors without write access) may do (D17)."""

    model_config = ConfigDict(extra="forbid")
    # Before approval: "wait" runs nothing; "build" runs builds, host and emulated tests on this
    # machine (as the daemon's user: only on a bench host with nothing else to lose).
    # Hardware jobs always wait for approval.
    untrusted: Literal["wait", "build"] = "wait"
    # Extra environment variables untrusted runs keep (util/env.py has the defaults).
    env_allow: list[str] = Field(default_factory=list)


class EnvironmentsConfig(BaseModel):
    """Environments Jigworks builds itself (decision 0010)."""

    model_config = ConfigDict(extra="forbid")
    build: Literal["auto", "off"] = "auto"  # off: only the ambient and adopted ones
    keep_days: float = 90  # an unused built environment (or SDK) is deleted after this
    min_free_gb: float = 20  # below this, the least recently used go; none is built


class BuildsConfig(BaseModel):
    """This machine's share for builds in a container runtime (decision 0011): a Yocto build
    takes every core it's given, and a shared machine has other work."""

    model_config = ConfigDict(extra="forbid")
    cpus: float | None = None  # the container's --cpus; bitbake's threads and make jobs
    memory: str | None = None  # the container's --memory (and --memory-swap), e.g. "24g"
    # licenses this machine's owner accepts for its builds (decision 0012): never a plan's to
    # accept. fsl-eula: NXP's binary EULA (i.MX firmware), ACCEPT_FSL_EULA in Yocto.
    accept_licenses: list[Literal["fsl-eula"]] = Field(default_factory=list)


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["1"] = "1"
    inventory: str | None = None
    repos: list[RepoConfig] = Field(default_factory=list)
    workers: WorkerConfig = Field(default_factory=WorkerConfig)
    health: HealthConfig = Field(default_factory=HealthConfig)
    adapters: AdaptersConfig = Field(default_factory=AdaptersConfig)
    report: ReportConfig = Field(default_factory=ReportConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    notify: list[NotifyConfig] = Field(default_factory=list)
    trust: TrustConfig = Field(default_factory=TrustConfig)
    build_cache_size: int = 20
    builds: BuildsConfig = Field(default_factory=BuildsConfig)
    environments: EnvironmentsConfig = Field(default_factory=EnvironmentsConfig)


def default_home() -> Path:
    env = os.environ.get("JIGWORKS_HOME")
    if env:
        return Path(env).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "jigworks"


@dataclass
class Home:
    root: Path

    @classmethod
    def resolve(cls, root: Path | None = None) -> Home:
        home = cls((root or default_home()).expanduser().resolve())
        return home

    def ensure(self) -> Home:
        for p in (self.results, self.artifacts, self.locks, self.work, self.stations):
            p.mkdir(parents=True, exist_ok=True)
        return self

    @property
    def results(self) -> Path:
        return self.root / "results"

    @property
    def runs(self) -> Path:
        return self.results / "runs"

    @property
    def stations(self) -> Path:
        return self.results / "stations"

    @property
    def artifacts(self) -> Path:
        return self.root / "artifacts"

    @property
    def index_db(self) -> Path:
        return self.root / "index.db"

    @property
    def tokens(self) -> Path:
        return self.root / "tokens.json"

    @property
    def triage(self) -> Path:
        return self.root / "triage.json"

    @property
    def approvals(self) -> Path:
        return self.root / "approvals.json"

    @property
    def index_location(self) -> Path | str:
        """Where the index lives: ``$JIGWORKS_INDEX_URL`` (a SQLAlchemy URL, e.g. PostgreSQL)
        if set, else ``index.db`` in the home."""
        return os.environ.get("JIGWORKS_INDEX_URL") or self.index_db

    def has_index(self) -> bool:
        return "JIGWORKS_INDEX_URL" in os.environ or self.index_db.exists()

    @property
    def locks(self) -> Path:
        """Per-station lock files. Host-wide, not per home: two Jigworks homes on one bench host
        must never drive the same board. ``$JIGWORKS_LOCK_DIR`` overrides (tests use it)."""
        env = os.environ.get("JIGWORKS_LOCK_DIR")
        return Path(env) if env else Path("/tmp") / f"jigworks-locks-{os.getuid()}"

    @property
    def work(self) -> Path:
        return self.root / "work"

    @property
    def toolchains(self) -> Path:
        """Toolchains Jigworks finds first (``zephyr-sdk-<version>``; decision 0010)."""
        return self.root / "toolchains"

    @property
    def envs(self) -> Path:
        """Environments (decision 0010): ``locks/<key>.json`` now, instances later."""
        return self.root / "envs"

    @property
    def socket(self) -> Path:
        """The daemon's Unix socket. Unix socket paths are limited to ~104 bytes, so long homes
        use a short path under /tmp derived from the home path."""
        path = self.root / "daemon.sock"
        if len(str(path)) <= 100:
            return path
        import hashlib

        return (
            Path("/tmp")
            / f"jigworks-{hashlib.sha256(str(self.root).encode()).hexdigest()[:12]}.sock"
        )

    @property
    def report_dir(self) -> Path:
        return self.root / "report"

    @property
    def config_path(self) -> Path:
        return self.root / "config.yaml"

    def config(self) -> Config:
        if not self.config_path.exists():
            return Config()
        loaded = load_yaml(self.config_path)
        if loaded.lint:
            raise ValueError("\n".join(str(e) for e in loaded.lint))
        return Config.model_validate(loaded.data)
