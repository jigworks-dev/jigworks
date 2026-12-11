"""The daemon's HTTP API (decisions D4, D13, D14).

One FastAPI app per listener: on the Unix socket every request is the daemon's own user (no
token); on TCP each request needs a bearer token whose scopes allow it, and may only run repos
the daemon is configured for (a repo URL or local path is code to run).

The OpenAPI document (``/openapi.json``) is generated from these models and committed under
``schemas/`` like the other formats.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from jigworks import __version__
from jigworks.api import webhooks
from jigworks.api.tokens import TokenEntry, TokenStore, allows
from jigworks.records.models import RunRecord, TestRecord

if TYPE_CHECKING:
    from jigworks.sched.daemon import Daemon

from jigworks.sched.engine import Priority


# ------------------------------------------------------------------ models
class FiltersIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tests: list[str] | None = None
    variants: list[str] | None = None
    kinds: list[str] | None = None
    targets: list[str] | None = None
    builds_only: bool = False


class AgentRegistration(BaseModel):
    """What `jigworks agent` sends to register (and to heartbeat)."""

    name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
    url: str = Field(pattern=r"^https?://")
    key: str = Field(min_length=16)
    protocol: int = 1
    version: str = ""
    stations: list[dict[str, Any]] = []
    leases: dict[str, str] = {}
    busy: list[str] = []
    profile: dict[str, Any] = {}  # its host (decision 0009); older agents send none
    builds: list[str] = []  # a build agent's systems (decision 0011)
    holds: list[str] = []  # and the Yocto work dirs it has


class SubmitRequest(BaseModel):
    """Start a run: a configured repo at a ref or commit (or, over the Unix socket only, a
    local plan directory)."""

    model_config = ConfigDict(extra="forbid")
    repo: str | None = Field(None, description="Repo URL; over TCP one of the daemon's repos")
    ref: str | None = None
    commit: str | None = None
    event: str = "manual"
    filters: FiltersIn = Field(default_factory=FiltersIn)
    station: str | None = None
    priority: Priority = "interactive"
    trigger: Literal["manual", "api", "hook"] | None = Field(
        None, description="hook: a git post-receive hook (jigworks enqueue); over TCP always api"
    )
    requested_by: str | None = Field(None, description="Set from the token over TCP")
    project: str | None = None
    plan_root: str | None = Field(None, description="Local plan directory (Unix socket only)")
    inventory: str | None = Field(None, description="Local inventory path (Unix socket only)")


class SubmitResponse(BaseModel):
    run_id: str


class RunEvents(BaseModel):
    events: list[dict[str, Any]]
    next: int
    done: bool


class StationOut(BaseModel):
    id: str
    state: str
    health: float | None = None
    owner: str | None = None
    labels: dict[str, Any] = Field(default_factory=dict)


class HookResult(BaseModel):
    action: Literal["poll", "ignored", "pong"]
    repo: str | None = None
    reason: str | None = None


class ByRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    by: str | None = None  # Unix socket only; over TCP it's the token's name


class DrainRequest(ByRequest):
    reason: str = Field("", max_length=500)


class LeaseRequest(ByRequest):
    selector: str = Field(description="A station id, or labels: board=nrf52840dk[,k=v]")
    seconds: float = Field(1800, gt=0, le=24 * 3600, description="How long; at most a day")


class ReproRequest(ByRequest):
    station: str | None = None
    any_station: bool = False


class ApproveRequest(BaseModel):
    commit: str = Field(min_length=7, max_length=40, description="SHA (or a 7+ digit prefix)")
    by: str | None = None  # Unix socket only; over TCP it's the token's name


class OverrideRequest(BaseModel):
    """Publish a lab-blocked run as success. Refused unless every non-passing job has only
    station diagnoses."""

    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1)
    by: str | None = Field(None, description="Who decided; set from the token over TCP")


class Ok(BaseModel):
    ok: bool = True


API_VERSION = "1"


# ------------------------------------------------------------------ app
def openapi_document() -> str:
    """The OpenAPI document as committed in ``schemas/openapi.json`` (TCP listener's view)."""
    from types import SimpleNamespace

    stub: Any = SimpleNamespace(home=SimpleNamespace(tokens=Path("/nonexistent/tokens.json")))
    doc = create_app(stub, tcp=True).openapi()
    doc["info"]["description"] = doc["info"]["description"].split(" Served by")[0]
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


def create_app(daemon: Daemon, *, tcp: bool) -> FastAPI:
    app = FastAPI(
        title="Jigworks",
        version=API_VERSION,
        description=(
            "The Jigworks daemon API. Over TCP, send `Authorization: Bearer <token>`. "
            f"Served by jigworks {__version__}."
        ),
    )
    store = TokenStore(daemon.home.tokens)

    @app.exception_handler(HTTPException)
    async def _http_error(_: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def _bad_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse({"error": str(exc.errors())}, status_code=422)

    def scope(name: str) -> Callable[[Request], TokenEntry | None]:
        def check(request: Request) -> TokenEntry | None:
            if not tcp:
                return None
            auth = request.headers.get("authorization", "")
            token = store.check(auth.removeprefix("Bearer ").strip()) if auth else None
            if token is None:
                raise HTTPException(401, "a valid token is required (Authorization: Bearer ...)")
            if not allows(token, name):
                raise HTTPException(403, f"token {token.name!r} lacks scope {name!r}")
            return token

        check.scope = name  # type: ignore[attr-defined]  # for the OpenAPI document
        return check

    read = Depends(scope("read"))
    submit_scope = Depends(scope("submit"))
    admin_scope = Depends(scope("admin"))
    lab_scope = Depends(scope("lab"))
    agent_scope = Depends(scope("agent"))

    def results() -> Path:
        return daemon.home.results / "runs"

    def run_json(run_id: str) -> dict[str, Any]:
        path = results() / run_id / "run.json"
        if "/" in run_id or not path.exists():
            raise HTTPException(404, "no such run")
        return json.loads(path.read_text())

    def job_row(job_id: str) -> dict[str, Any]:
        assert daemon.index is not None
        row = daemon.index.job(job_id)
        if row is None:
            raise HTTPException(404, "no such job")
        return row

    def attempt_dir(job: dict[str, Any], attempt: int | None) -> tuple[Path, int]:
        n = attempt or int(job.get("attempts") or 1)
        d = results() / job["run_id"] / "jobs" / job["id"] / "attempts" / str(n)
        if not (d / "record.json").exists():
            raise HTTPException(404, f"job {job['id']} has no attempt {n}")
        return d, n

    # -------------------------------------------------------------- reads
    @app.get("/status", dependencies=[read])
    def status() -> dict[str, Any]:
        """The queue, running jobs, stations, active leases and agents."""
        return daemon.status()

    @app.get("/runs", dependencies=[read])
    def runs(limit: int = Query(50, le=500), project: str | None = None) -> list[dict[str, Any]]:
        """Recent runs, newest first."""
        assert daemon.index is not None
        return daemon.index.runs(limit=limit, project=project)

    @app.get("/runs/{run_id}", response_model=RunRecord, dependencies=[read])
    def run(run_id: str) -> dict[str, Any]:
        """A run record: outcome, jobs, gates."""
        return run_json(run_id)

    @app.get("/runs/{run_id}/jobs", dependencies=[read])
    def run_jobs(run_id: str) -> list[dict[str, Any]]:
        """A run's jobs, as indexed (status, station, attempts, timings)."""
        assert daemon.index is not None
        run_json(run_id)
        return daemon.index.jobs(run_id)

    @app.get("/runs/{run_id}/events", response_model=RunEvents, dependencies=[read])
    def run_events(run_id: str, after: int = 0, wait: float = Query(10, le=30)) -> RunEvents:
        """A run's events after ``after``; waits up to ``wait`` seconds for new ones (long poll)."""
        ev = daemon.logs.get(run_id)
        if ev is None:
            raise HTTPException(
                404, "no events for this run (finished before this daemon started?)"
            )
        items, done = ev.since(after, wait)
        return RunEvents(events=items, next=after + len(items), done=done)

    @app.get("/jobs/{job_id}", dependencies=[read])
    def job(job_id: str) -> dict[str, Any]:
        """A job and its diagnoses."""
        assert daemon.index is not None
        row = job_row(job_id)
        return {**row, "diagnoses": daemon.index.diagnoses(job_id)}

    @app.get("/jobs/{job_id}/record", response_model=TestRecord, dependencies=[read])
    def job_record(job_id: str, attempt: int | None = None) -> dict[str, Any]:
        """A job's test record (the last attempt unless ``attempt`` is given)."""
        d, _ = attempt_dir(job_row(job_id), attempt)
        return json.loads((d / "record.json").read_text())

    @app.get("/jobs/{job_id}/attachments", dependencies=[read])
    def job_attachments(job_id: str, attempt: int | None = None) -> dict[str, Any]:
        """The files of a job attempt."""
        d, n = attempt_dir(job_row(job_id), attempt)
        files = sorted(
            str(p.relative_to(d)) for p in d.rglob("*") if p.is_file() and p.name != "record.json"
        )
        return {"attempt": n, "attachments": files}

    @app.get("/jobs/{job_id}/attachments/{name:path}", dependencies=[read])
    def job_attachment(job_id: str, name: str, attempt: int | None = None) -> FileResponse:
        """One file of a job attempt."""
        d, _ = attempt_dir(job_row(job_id), attempt)
        path = (d / name).resolve()
        if not path.is_relative_to(d.resolve()) or not path.is_file():
            raise HTTPException(404, "no such attachment")
        return FileResponse(path)

    @app.get("/stations", response_model=list[StationOut], dependencies=[read])
    def stations() -> list[StationOut]:
        """Stations with their state, health, owner and labels."""
        assert daemon.stations is not None
        inv = {s.qualified_id: s for s in (daemon.inventory.stations if daemon.inventory else [])}
        return [
            StationOut(
                id=sid,
                state=i.state,
                health=round(i.health, 3),
                owner=i.owner,
                labels=dict(inv[sid].labels) if sid in inv else {},
            )
            for sid, i in sorted(daemon.stations.info.items())
        ]

    @app.get("/stations/{station_id}/events", dependencies=[read])
    def station_events(station_id: str, limit: int = Query(50, le=500)) -> list[dict[str, Any]]:
        """A station's recent events (state changes, canaries, quarantines). Use ``~`` for ``/`` in the id."""
        assert daemon.index is not None
        return daemon.index.station_events(station_id.replace("~", "/"), limit=limit)

    @app.get("/leases", dependencies=[read])
    def leases() -> list[dict[str, Any]]:
        """Active leases."""
        assert daemon.index is not None
        return daemon.index.active_leases()

    # -------------------------------------------------------------- writes
    @app.post("/runs", status_code=201, response_model=SubmitResponse)
    def submit(body: SubmitRequest, token: TokenEntry | None = submit_scope) -> SubmitResponse:
        """Start a run: one of the daemon's repos at a ref or commit (or, locally, a plan directory)."""
        data = body.model_dump(exclude_none=True)
        if tcp:
            if body.plan_root or body.inventory:
                raise HTTPException(403, "plan_root and inventory are only accepted locally")
            repo = next(
                (
                    r
                    for r in daemon.config.repos
                    if body.repo and webhooks.norm_url(r.url) == webhooks.norm_url(body.repo)
                ),
                None,
            )
            if repo is None:
                raise HTTPException(403, "over TCP, repo must be one of the daemon's repos")
            data["repo"] = repo.url
            data["trigger"] = "api"
            data["requested_by"] = token.name if token else None
        elif not body.repo and not body.plan_root:
            raise HTTPException(422, "give repo or plan_root")
        return SubmitResponse(run_id=daemon.submit(data))

    @app.post("/stations/{station_id}/requalify", dependencies=[Depends(scope("lab"))])
    def requalify(station_id: str) -> dict[str, Any]:
        """Return a quarantined or suspect station to ready after repeated canary cycles pass."""
        try:
            return daemon.requalify(station_id.replace("~", "/"))
        except KeyError as e:
            raise HTTPException(404, f"no station {station_id}") from e

    def who(token: TokenEntry | None, by: str | None) -> str:
        import getpass

        return (token.name if token else "?") if tcp else (by or getpass.getuser())

    @app.post("/stations/{station_id}/drain")
    def drain(
        station_id: str, body: DrainRequest, token: TokenEntry | None = lab_scope
    ) -> dict[str, Any]:
        """Take a station out of scheduling; a busy one drains when its job or lease ends."""
        try:
            return daemon.drain(
                station_id.replace("~", "/"), by=who(token, body.by), reason=body.reason
            )
        except KeyError as e:
            raise HTTPException(404, f"no station {station_id}") from e

    @app.post("/stations/{station_id}/undrain")
    def undrain(
        station_id: str, body: ByRequest, token: TokenEntry | None = lab_scope
    ) -> dict[str, Any]:
        """Return a drained station to scheduling."""
        from jigworks.sched.operator import OperatorError

        try:
            return daemon.undrain(station_id.replace("~", "/"), by=who(token, body.by))
        except KeyError as e:
            raise HTTPException(404, f"no station {station_id}") from e
        except OperatorError as e:
            raise HTTPException(409, str(e)) from e

    @app.post("/leases", status_code=201)
    def lease_start(body: LeaseRequest, token: TokenEntry | None = lab_scope) -> dict[str, Any]:
        """Lease a station to a person for interactive work (``jigworks lab lease``)."""
        from jigworks.sched.operator import OperatorError

        try:
            return daemon.lease_start(body.selector, by=who(token, body.by), seconds=body.seconds)
        except OperatorError as e:
            raise HTTPException(409, str(e)) from e

    @app.post("/leases/{lease_id}/heartbeat")
    def lease_heartbeat(lease_id: str, _: TokenEntry | None = lab_scope) -> dict[str, Any]:
        """Keep a lease alive; 410 once it has ended or was revoked."""
        if not daemon.lease_heartbeat(lease_id):
            raise HTTPException(410, f"lease {lease_id} has ended or was revoked")
        return {"ok": True}

    @app.post("/leases/{lease_id}/end")
    def lease_end(lease_id: str, _: TokenEntry | None = lab_scope) -> dict[str, Any]:
        """End a lease: the station's teardown (and canary reflash) runs."""
        from jigworks.sched.operator import OperatorError

        try:
            return daemon.lease_end(lease_id)
        except OperatorError as e:
            raise HTTPException(404, str(e)) from e

    @app.post("/jobs/{job_id}/repro", status_code=201)
    def repro(
        job_id: str, body: ReproRequest, token: TokenEntry | None = lab_scope
    ) -> dict[str, Any]:
        """Rebuild the job's commit and rerun it, on the same station unless told otherwise."""
        from jigworks.sched.repro import ReproError

        try:
            return daemon.repro(
                job_id,
                by=who(token, body.by),
                station=body.station,
                any_station=body.any_station,
            )
        except ReproError as e:
            raise HTTPException(409 if "approve" in str(e) else 404, str(e)) from e

    @app.post("/runs/{run_id}/override")
    def override(
        run_id: str, body: OverrideRequest, token: TokenEntry | None = lab_scope
    ) -> dict[str, Any]:
        """Publish a run the lab blocked as success, with who and why; refused if any failure
        is the code's or the test's."""
        import getpass

        from jigworks.records.override import OverrideRefused

        run_json(run_id)  # 404 for unknown (or malformed) ids
        by = (token.name if token else "?") if tcp else (body.by or getpass.getuser())
        try:
            run = daemon.override(run_id, by=by, reason=body.reason)
        except OverrideRefused as e:
            raise HTTPException(409, "override refused: " + "; ".join(e.reasons)) from e
        return run.model_dump()

    @app.post("/approvals")
    def approve(body: ApproveRequest, token: TokenEntry | None = lab_scope) -> dict[str, Any]:
        """Approve an untrusted commit (a fork PR head): its hardware jobs run (D17)."""
        import getpass

        from jigworks.sched.daemon import ApprovalError

        by = (token.name if token else "?") if tcp else (body.by or getpass.getuser())
        try:
            return daemon.approve(body.commit, by=by, via="api" if tcp else "cli")
        except ApprovalError as e:
            raise HTTPException(409, str(e)) from e

    @app.post("/agents/register")
    def register_agent(
        body: AgentRegistration, _: TokenEntry | None = agent_scope
    ) -> dict[str, Any]:
        """A `jigworks agent` offers its stations; repeated every few seconds as its heartbeat."""
        try:
            return daemon.register_agent(body.model_dump())
        except ValueError as e:
            raise HTTPException(409, str(e)) from e

    @app.get("/agents")
    def agents(_: TokenEntry | None = read) -> dict[str, Any]:
        """Registered remote agents and their link health."""
        return {n: a.to_json() for n, a in sorted(daemon.agents.items())}

    @app.post("/shutdown", status_code=202, response_model=Ok)
    def shutdown(_: TokenEntry | None = admin_scope) -> Ok:
        """Stop the daemon (running jobs finish their teardown)."""
        daemon.stop_event.set()
        return Ok()

    # -------------------------------------------------------------- webhooks
    @app.post("/hooks", response_model=HookResult)
    async def hooks(request: Request) -> HookResult:
        """Forge webhooks (GitHub, GitLab, Forgejo/Gitea), verified by the repo's shared secret
        instead of a token: a push makes the daemon poll that repo now."""
        body = await request.body()
        hook = webhooks.parse(dict(request.headers), body)
        if hook is None:
            raise HTTPException(400, "not a GitHub, GitLab or Forgejo/Gitea webhook")
        repo = webhooks.match_repo(hook, daemon.config.repos)
        if repo is None:
            raise HTTPException(404, "no configured repo matches this webhook")
        secret = repo.secret()
        if not secret:
            raise HTTPException(403, f"set webhook_secret for {repo.url} in config.yaml")
        if not webhooks.verify(hook, secret, body):
            raise HTTPException(401, "bad webhook signature")
        if hook.kind == "ping":
            return HookResult(action="pong", repo=repo.url)
        if hook.kind in ("push", "tag"):
            daemon.poll_now(repo.url)
            return HookResult(action="poll", repo=repo.url)
        reason = (
            "pull request runs need trust levels and approval (not yet supported)"
            if hook.kind == "pull_request"
            else "event not used"
        )
        return HookResult(action="ignored", repo=repo.url, reason=reason)

    _document_scopes(app)
    return app


def _document_scopes(app: FastAPI) -> None:
    """Name each route's token scope in the OpenAPI document (``x-jigworks-scope``)."""
    from fastapi.routing import APIRoute

    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        deps = [*route.dependant.dependencies]
        scopes = set()
        while deps:
            d = deps.pop()
            if getattr(d.call, "scope", None):
                scopes.add(d.call.scope)  # type: ignore[union-attr]
            deps.extend(d.dependencies)
        if scopes:
            route.openapi_extra = {**(route.openapi_extra or {}), "x-jigworks-scope": min(scopes)}
