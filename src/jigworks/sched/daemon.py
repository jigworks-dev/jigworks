"""``jigworks daemon``: the queue, scheduler, workers, poller and a local API on a Unix socket.

The daemon is the only writer to the index while it runs (it holds ``writer.lock``); a
``jigworks run`` while it's up submits to it instead of driving hardware itself.
"""

from __future__ import annotations

import fcntl
import logging
import os
import re
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jigworks.home import Config, Home
from jigworks.plan.compile import Filters
from jigworks.records.index import Index
from jigworks.records.models import RunRecord
from jigworks.records.writer import ResultsTree
from jigworks.remote import protocol
from jigworks.remote.registry import AgentState
from jigworks.sched.engine import PRIORITY_VALUE, Engine, RunError, RunRequest
from jigworks.sched.health import HealthKeeper
from jigworks.sched.operator import OperatorError
from jigworks.sched.stations import StationBook
from jigworks.station.inventory import Inventory
from jigworks.triggers.git import GitError, Mirror
from jigworks.util.ids import new_id
from jigworks.util.timefmt import parse_duration

log = logging.getLogger("jigworks.daemon")


class WriterBusy(Exception):
    pass


class ApprovalError(Exception):
    pass


class WriterLock:
    """Exactly one writer to the index per home: the daemon or a daemon-less ``jigworks run``."""

    def __init__(self, home: Home):
        self.path = home.root / "writer.lock"
        self.fd: int | None = None

    def acquire(self, who: str) -> WriterLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = os.read(fd, 200).decode(errors="replace").strip()
            os.close(fd)
            raise WriterBusy(
                f"another Jigworks process is writing to this home ({holder or 'unknown'})"
            ) from None
        os.ftruncate(fd, 0)
        os.write(fd, f"{who} pid {os.getpid()}".encode())
        self.fd = fd
        return self

    def release(self) -> None:
        if self.fd is not None:
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
            self.fd = None


@dataclass
class EventLog:
    events: list[dict[str, Any]] = field(default_factory=list)
    done: bool = False
    cond: threading.Condition = field(default_factory=threading.Condition)

    def add(self, kind: str, data: dict[str, Any]) -> None:
        with self.cond:
            self.events.append({"seq": len(self.events), "kind": kind, "data": data})
            if kind == "run_finished":
                self.done = True
            self.cond.notify_all()

    def since(self, after: int, wait: float) -> tuple[list[dict[str, Any]], bool]:
        deadline = time.monotonic() + wait
        with self.cond:
            while len(self.events) <= after and not self.done:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.cond.wait(remaining)
            return self.events[after:], self.done


def request_to_json(req: RunRequest, **extra: Any) -> dict[str, Any]:
    f = req.filters
    return {
        "plan_root": str(req.plan_root) if req.plan_root else None,
        "event": req.event,
        "filters": {
            "tests": f.tests,
            "variants": f.variants,
            "kinds": f.kinds,
            "targets": f.targets,
            "builds_only": f.builds_only,
        },
        "station": req.station,
        "trigger": req.trigger,
        "priority": req.priority,
        "repo": req.repo,
        "ref": req.ref,
        "commit": req.commit,
        "requested_by": req.requested_by,
        # No seed (repro sets it inside the daemon) and no trust fields: clients never choose a run's trust; the daemon sets it (D17).
        **extra,
    }


def request_from_json(d: dict[str, Any], plan_root: Path) -> RunRequest:
    return RunRequest(
        plan_root=plan_root,
        event=d.get("event") or "manual",
        filters=Filters(**(d.get("filters") or {})),
        station=d.get("station"),
        trigger=d.get("trigger") or "api",
        priority=d.get("priority") or "interactive",
        repo=d.get("repo"),
        ref=d.get("ref"),
        commit=d.get("commit"),
        requested_by=d.get("requested_by"),
        trust=d.get("trust") or "trusted",
        pr=d.get("pr"),
        author=d.get("author"),
        approval=d.get("approval"),
        baseline_run=d.get("baseline_run"),
        seed=d.get("seed"),
        environments=d.get("environments"),
    )


class Daemon:
    def __init__(
        self,
        home: Home,
        config: Config,
        inventory: Inventory | None,
        *,
        max_runs: int = 4,
        poll: bool = True,
    ):
        self.home = home.ensure()
        self.config = config
        self.inventory = inventory
        self.max_runs = max_runs
        self.poll_enabled = poll
        self.index: Index | None = None
        self.writer = WriterLock(home)
        self.stop_event = threading.Event()
        self.logs: dict[str, EventLog] = {}
        self.running: dict[str, threading.Thread] = {}
        self.engines: dict[str, Engine] = {}
        self.stations: StationBook | None = None
        self.health: HealthKeeper | None = None
        self._lock = threading.Lock()
        self._servers: list[Any] = []
        self._next_poll: dict[str, float] = {}
        self.schedule_tick_s = 20.0
        self.publish_http: Any = None  # tests replay recorded forge/chat responses here
        self._approve_lock = threading.Lock()
        self._interactive: dict[str, str] = {}  # interactive lease id -> station
        self.lease_sweep_s = 5.0
        self._threads: list[threading.Thread] = []
        # Remote agents (M5): their stations live in <home>/agents/*.yaml inventory files.
        if self.inventory is None:
            self.inventory = Inventory()
        self.agents: dict[str, AgentState] = {}
        self.agents_dir = self.home.root / "agents"
        self._load_agent_files()

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self.writer.acquire("daemon")
        self.index = Index(self.home.index_location)
        n = self.index.requeue_running()
        if n:
            log.info("requeued %d runs left running by a previous daemon", n)
        h = self.config.health
        self.stations = StationBook(
            self.inventory,
            self.home.locks,
            ResultsTree(self.home.results),
            ewma_alpha=h.ewma_alpha,
            quarantine_threshold=h.quarantine_threshold,
            quarantine_min_jobs=h.quarantine_min_jobs,
            persist=self.index.save_station,
            record_event=self.index.station_event,
            initial=self.index.station_states(),
        )
        self.stations.reachable = self.agent_reachable
        self.stations.free_elsewhere = self.agent_free
        self.health = HealthKeeper(
            self.stations,
            self.inventory,
            self.home,
            self.config.health,
            on_quarantine=lambda sid, detail: self.publisher().quarantined(sid, detail),
            reachable=self.agent_reachable,
        ).start()
        self._start_server()
        for target, name in (
            (self._dispatch_loop, "dispatch"),
            (self._lease_sweeper, "leases"),
            (self._poll_loop, "poller"),
            (self._schedule_loop, "schedule"),
            (self._agent_watch, "agents"),
        ):
            t = threading.Thread(target=target, name=name, daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self) -> None:
        self.stop_event.set()
        for eng in list(self.engines.values()):
            eng.cancel()
        with self._lock:
            threads = list(self.running.values())
        for t in threads:
            if t.ident is not None:  # started
                t.join(timeout=60)
        if self.health is not None:
            self.health.stop()
        for server in self._servers:
            server.should_exit = True
        self.home.socket.unlink(missing_ok=True)
        self.writer.release()

    def serve_forever(self) -> None:
        self.start()
        try:
            while not self.stop_event.wait(0.5):
                pass
        finally:
            self.stop()

    # ------------------------------------------------------------------ API
    def submit(self, body: dict[str, Any]) -> str:
        assert self.index is not None
        run_id = new_id("run")
        priority = body.get("priority") or "interactive"
        # The event log and the placeholder record exist before the run is queued: the dispatch
        # loop may claim it at once, and a log created after that would be one nobody writes to
        # (clients following it never saw the run finish), a placeholder written after it would
        # overwrite the running run's record.
        with self._lock:
            self.logs.setdefault(run_id, EventLog())
        # A placeholder run record so `status` shows it before it starts.
        ResultsTree(self.home.results).write_run(
            RunRecord(
                run_id=run_id,
                project=body.get("project") or "?",
                repo=body.get("repo") or body.get("plan_root"),
                ref=body.get("ref"),
                event=body.get("event") or "manual",
                trigger=body.get("trigger") or "api",
                requested_by=body.get("requested_by"),
                priority=priority,
                outcome="queued",
                trust=body.get("trust") or "trusted",
                pr=body.get("pr"),
                author=body.get("author"),
            )
        )
        self.index.enqueue(run_id, PRIORITY_VALUE.get(priority, 50), body)
        return run_id

    # ------------------------------------------------------------------ remote agents
    def _load_agent_files(self) -> None:
        """Stations of agents registered before a restart: usable once they re-register."""
        assert self.inventory is not None
        for f in sorted(self.agents_dir.glob("*--*.yaml")):
            try:
                part = Inventory.load(f)
            except Exception as e:
                log.warning("ignoring %s: %s", f, e)
                continue
            for st in part.stations:
                assert st.agent is not None
                a = self.agents.setdefault(st.agent.name, AgentState(st.agent.name, st.agent.url))
                a.stations.append(st.qualified_id)
                if f not in a.files:
                    a.files.append(f)
            self.inventory.stations += part.stations
            self.inventory.sources += part.sources

    def register_agent(self, body: dict[str, Any]) -> dict[str, Any]:
        """An agent's registration, repeated every few seconds as its heartbeat."""
        from jigworks.remote.registry import stations_digest, write_agent_inventory

        assert self.inventory is not None
        from jigworks.remote.protocol import PROTOCOL_VERSION

        if int(body.get("protocol") or 1) != PROTOCOL_VERSION:
            raise ValueError(
                f"agent {body['name']} speaks protocol {body.get('protocol')}, this daemon "
                f"{PROTOCOL_VERSION}: run the same jigworks version on both"
            )
        name = body["name"]
        now = time.monotonic()
        with self._lock:
            a = self.agents.get(name)
            stations = sorted(f"{s.get('lab')}/{s['id']}" for s in body.get("stations") or [])
            digest = stations_digest(body)
            changed = (
                a is None
                or a.url != body["url"]
                or sorted(a.stations) != stations
                or a.key != body["key"]
                # an edit on the agent's host (labels, ports, power wiring): the scheduler
                # matches on these, so the coordinator's copy must follow
                or a.digest != digest
            )
            if changed:
                local = {s.qualified_id for s in self.inventory.stations if s.agent is None}
                clash = sorted(set(stations) & local)
                if clash:
                    raise ValueError(
                        f"agent {name}: stations already served by this host: {', '.join(clash)}"
                    )
                others = {sid for n, o in self.agents.items() if n != name for sid in o.stations}
                clash = sorted(set(stations) & others)
                if clash:
                    raise ValueError(
                        f"agent {name}: stations already served by another agent: {', '.join(clash)}"
                    )
                files, ids = write_agent_inventory(self.agents_dir, body)
                fresh = Inventory.load_many(files) if files else Inventory()
                old_files = {str(f) for f in (a.files if a else [])}
                self.inventory.stations[:] = [
                    s
                    for s in self.inventory.stations
                    if not (s.agent is not None and s.agent.name == name)
                ] + fresh.stations
                self.inventory.sources[:] = [
                    s for s in self.inventory.sources if s not in old_files
                ] + fresh.sources
                if a is None:
                    a = AgentState(name, body["url"])
                    self.agents[name] = a
                a.url, a.stations, a.files, a.digest = body["url"], ids, files, digest
                if self.stations is not None:
                    for sid in ids:
                        self.stations.add(sid)
                log.info(
                    "agent %s registered from %s: %s", name, a.url, ", ".join(ids) or "no stations"
                )
            assert a is not None
            a.busy = list(body.get("busy") or [])
            profile = body.get("profile") or {}
            if profile and profile != a.profile:
                from jigworks.remote.registry import write_profile

                write_profile(self.agents_dir, name, profile)
                a.profile = profile
            a.key = body["key"]
            a.version = body.get("version", "")
            if list(body.get("builds") or []) != a.builds:
                log.info("agent %s builds: %s", name, ", ".join(body.get("builds") or []) or "none")
            a.builds = list(body.get("builds") or [])
            a.holds = list(body.get("holds") or [])
            a.last_seen = now
            back = a.lost
            a.lost = False
        if back:
            log.info("agent %s is back", name)
            if self.stations is not None:
                for sid in a.stations:
                    # suspect stations get a canary from the health loop now the agent answers
                    self.stations.record(sid, "agent_back", f"agent {name} reachable again")
        return {"ok": True, "stations": a.stations}

    def build_agents(self) -> list[Any]:
        """Connected agents that run builds, for the engine (decision 0011)."""
        from jigworks.remote.buildclient import BuildAgent

        with self._lock:
            return [
                BuildAgent(a.name, a.url, a.key, list(a.builds), list(a.holds))
                for a in self.agents.values()
                if a.builds and a.link() == "ok"
            ]

    def agent_free(self, sid: str) -> bool:
        """False while something on the agent's own host holds the station's lock."""
        assert self.inventory is not None
        try:
            st = self.inventory.get(sid)
        except KeyError:
            return True
        if st.agent is None:
            return True
        a = self.agents.get(st.agent.name)
        return a is None or sid not in a.busy

    def agent_reachable(self, sid: str) -> bool:
        assert self.inventory is not None
        try:
            st = self.inventory.get(sid)
        except KeyError:
            return False
        if st.agent is None:
            return True
        a = self.agents.get(st.agent.name)
        # An agent named in a static inventory file never registers: no heartbeats to judge by.
        return a is None or a.link() == "ok"

    def _agent_watch(self) -> None:
        """D19: an agent silent for protocol.LOST_S makes its free stations suspect."""
        while not self.stop_event.wait(1.0):
            for a in list(self.agents.values()):
                if a.lost or a.link() == "ok":
                    continue
                a.lost = True
                log.warning(
                    "agent %s: no heartbeat for %.0fs: its stations are suspect",
                    a.name,
                    protocol.LOST_S,
                )
                if self.stations is None:
                    continue
                for sid in a.stations:
                    if sid in self.stations.info:
                        self.stations.set_state(
                            sid, "station_diagnosis", f"agent {a.name} unreachable"
                        )

    def status(self) -> dict[str, Any]:
        assert self.index is not None and self.stations is not None
        return {
            "queue": self.index.queue(),
            "running": sorted(self.running),
            "stations": {
                sid: {"state": i.state, "health": round(i.health, 3), "owner": i.owner}
                for sid, i in self.stations.info.items()
            },
            "leases": self.index.active_leases(),
            "agents": {n: a.to_json() for n, a in sorted(self.agents.items())},
        }

    def requalify(self, station: str) -> dict[str, Any]:
        assert self.stations is not None and self.health is not None and self.inventory is not None
        sid = self.inventory.get(station).qualified_id
        if not self.stations.acquire(
            sid,
            "requalify",
            allow_states={"ready", "suspect", "quarantined", "drained", "leased"},
            lease=False,
        ):
            return {"ok": False, "message": f"{sid} is busy"}
        try:
            res = self.health.requalify(sid)
        finally:
            self.stations.release(sid)
        return {
            "ok": res.ok,
            "state": self.stations.state(sid),
            "cycles": [{"ok": c.ok, "message": c.message} for c in res.cycles],
        }

    # ------------------------------------------------------------------ operator commands
    def drain(self, station: str, *, by: str, reason: str = "") -> dict[str, Any]:
        assert self.stations is not None and self.inventory is not None
        sid = self.inventory.get(station).qualified_id
        state = self.stations.drain(sid, f"drained by {by}" + (f": {reason}" if reason else ""))
        pending = self.stations.info[sid].drain_pending is not None
        return {"station": sid, "state": state, "pending": pending}

    def undrain(self, station: str, *, by: str) -> dict[str, Any]:
        assert self.stations is not None and self.inventory is not None
        sid = self.inventory.get(station).qualified_id
        if self.stations.state(sid) != "drained" and self.stations.info[sid].drain_pending is None:
            raise OperatorError(f"{sid} is {self.stations.state(sid)}, not drained")
        return {"station": sid, "state": self.stations.undrain(sid, f"returned by {by}")}

    def lease_start(self, selector: str, *, by: str, seconds: float) -> dict[str, Any]:
        """Lease a station to a person (``jigworks lab lease``) for up to ``seconds``."""
        from jigworks.sched.operator import take

        assert self.stations is not None and self.inventory is not None
        assert self.index is not None
        taken = take(self.stations, self.inventory, selector, f"lease:{by}")
        lid = self.index.grant_lease(f"interactive:{by}", [taken.sid], by, ttl_s=seconds)
        with self._lock:
            self._interactive[lid] = taken.sid
        log.info("station %s leased to %s for %.0fs (lease %s)", taken.sid, by, seconds, lid)
        return {
            "lease_id": lid,
            "station": taken.sid,
            "seconds": seconds,
            "inventory": [str(s) for s in self.inventory.sources],
        }

    def lease_heartbeat(self, lease_id: str) -> bool:
        assert self.index is not None
        return lease_id in self._interactive and self.index.heartbeat(lease_id)

    def lease_end(self, lease_id: str, why: str = "ended by the holder") -> dict[str, Any]:
        from jigworks.sched.operator import give_back

        assert self.stations is not None and self.inventory is not None
        assert self.index is not None
        with self._lock:
            sid = self._interactive.pop(lease_id, None)
        if sid is None:
            raise OperatorError(f"no interactive lease {lease_id}")
        self.index.end_lease(lease_id)
        state = give_back(
            self.stations,
            self.health,
            self.inventory.get(sid),
            reflash=self.config.health.reflash_after_job,
            why=why,
        )
        log.info("lease %s on %s ended (%s): %s", lease_id, sid, why, state)
        return {"lease_id": lease_id, "station": sid, "state": state}

    def repro(
        self, job_id: str, *, by: str, station: str | None = None, any_station: bool = False
    ) -> dict[str, Any]:
        """Rebuild a job's commit and rerun it (``jigworks repro``)."""
        from jigworks.sched.repro import find_job, job_environments, job_seed, request_body

        tree = ResultsTree(self.home.results)
        run, job = find_job(tree, job_id)
        body = request_body(
            run,
            job,
            by=by,
            station=station,
            any_station=any_station,
            seed=job_seed(tree, run.run_id, job_id),
            environments=job_environments(tree, run.run_id),
        )
        rid = self.submit(body)
        log.info("repro of %s (run %s) -> run %s", job_id, run.run_id, rid)
        return {"run_id": rid, "original_run": run.run_id, "job_id": job_id}

    # ------------------------------------------------------------------ loops
    def _dispatch_loop(self) -> None:
        assert self.index is not None
        while not self.stop_event.is_set():
            with self._lock:
                self.running = {k: t for k, t in self.running.items() if t.is_alive()}
                free = self.max_runs - len(self.running)
            if free > 0:
                claimed = self.index.claim_next()
                if claimed is not None:
                    run_id, body = claimed
                    with self._lock:
                        self.logs.setdefault(run_id, EventLog())
                    t = threading.Thread(
                        target=self._run, args=(run_id, body), name=f"run:{run_id}", daemon=True
                    )
                    with self._lock:  # started under the lock: stop() never sees an unstarted one
                        t.start()
                        self.running[run_id] = t
                    continue
            self.stop_event.wait(0.2)

    def _run(self, run_id: str, body: dict[str, Any]) -> None:
        assert self.index is not None
        events = self.logs[run_id]
        checkout: Path | None = None
        mirror: Mirror | None = None
        try:
            if body.get("repo") and not body.get("plan_root"):
                mirror = Mirror(self.home.work / "repos", body["repo"]).fetch(
                    pull_requests=body.get("pr") is not None
                )
                sha = body.get("commit") or mirror.resolve(body.get("ref") or "HEAD")
                body["commit"] = sha
                if (body.get("trust") or "trusted") == "trusted" and not mirror.on_branch_or_tag(
                    sha
                ):
                    # Only a PR head (or unknown): a submit token mustn't make fork code trusted.
                    log.warning("run %s: %s is on no branch or tag: untrusted", run_id, sha[:10])
                    body["trust"] = "untrusted"
                checkout = mirror.checkout(sha, self.home.work / "checkouts" / run_id)
                # the repo's plan where config.yaml says it is (examples/x/jigworks.yaml)
                cfg = next((r for r in self.config.repos if r.url == body["repo"]), None)
                plan_root = checkout / cfg.plan if cfg is not None else checkout
            else:
                plan_root = Path(body["plan_root"])
            req = request_from_json(body, plan_root)
            req.run_id = run_id
            inventory = self.inventory
            if body.get("inventory"):
                inventory = Inventory.load(Path(body["inventory"]))
            engine = Engine(
                self.home,
                self.config,
                inventory,
                index=self.index,
                listener=events.add,
                stations=self.stations if inventory is self.inventory else None,
                health=self.health if inventory is self.inventory else None,
                build_agents=self.build_agents,
            )
            engine.publish_http = self.publish_http
            self.engines[run_id] = engine
            prepared = engine.prepare(req)
            engine.execute(prepared)
        except (RunError, GitError) as e:
            self._fail_run(run_id, body, str(e))
            events.add("error", {"error": str(e)})
            events.add("run_finished", {"run_id": run_id, "outcome": "error"})
        except Exception:
            msg = traceback.format_exc()
            log.error("run %s crashed: %s", run_id, msg)
            self._fail_run(run_id, body, msg)
            events.add("error", {"error": msg})
            events.add("run_finished", {"run_id": run_id, "outcome": "error"})
        finally:
            self.engines.pop(run_id, None)
            self.index.queue_done(run_id)
            if mirror is not None and checkout is not None:
                mirror.remove_checkout(checkout)

    def _fail_run(self, run_id: str, body: dict[str, Any], message: str) -> None:
        tree = ResultsTree(self.home.results)
        try:
            run = tree.read_run(run_id)
        except FileNotFoundError:
            run = RunRecord(run_id=run_id, project="?", event=body.get("event") or "manual")
        run.outcome = "error"
        run.message = message[-2000:]
        run.commit = run.commit or body.get("commit")
        tree.write_run(run)
        assert self.index is not None
        self.index.upsert_run(run)
        if run.project != "?":
            pub = self.publisher()
            pub.finished(run)
            for err in pub.errors:
                log.warning("publish %s: %s", run_id, err)

    def override(self, run_id: str, *, by: str, reason: str) -> RunRecord:
        """Record an override and republish the run's statuses and PR comment."""
        from jigworks.records.override import apply_override

        run = apply_override(
            ResultsTree(self.home.results), self.index, run_id, by=by, reason=reason
        )
        log.info("run %s overridden by %s: %s", run_id, by, reason)
        pub = self.publisher()
        pub.finished(run)
        for err in pub.errors:
            log.warning("publish %s: %s", run_id, err)
        return run

    def publisher(self) -> Any:
        from jigworks.adapters.publish import Publisher

        return Publisher(self.home, self.config, self.publish_http)

    # ------------------------------------------------------------------ trust (D17)
    def approve(self, commit: str, *, by: str, via: str = "cli") -> dict[str, Any]:
        """Approve an untrusted commit: re-run it as ``approved`` (hardware jobs included)."""
        from jigworks.triggers.trust import ApprovalStore

        assert self.index is not None
        commit = commit.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{7,40}", commit):
            raise ApprovalError("give a commit SHA (at least 7 hex digits)")
        with self._approve_lock:
            rows = self.index.awaiting_approval(commit)
            if not rows:
                raise ApprovalError(f"no run is waiting for approval of commit {commit}")
            if len({r["commit"] for r in rows}) > 1:
                raise ApprovalError(f"{commit} matches several commits; give more digits")
            tree = ResultsTree(self.home.results)
            run = tree.read_run(rows[0]["id"])
            assert run.commit is not None and run.repo is not None
            store = ApprovalStore(self.home.approvals)
            done = store.get(run.repo, run.commit)
            if done is not None:
                raise ApprovalError(
                    f"{run.commit[:10]} was already approved by {done['by']} ({done['at']})"
                )
            entry = store.add(run.repo, run.commit, by=by, via=via, pr=run.pr)
            rid = self.submit(
                {
                    "repo": run.repo,
                    "ref": run.ref,
                    "commit": run.commit,
                    "event": run.event,
                    "trigger": "approval",
                    "priority": "pr",
                    "trust": "approved",
                    "pr": run.pr,
                    "author": run.author,
                    "approval": {"by": by, "at": entry["at"]},
                    "baseline_run": run.baseline_run,
                    "project": run.project,
                }
            )
            for row in rows:  # the runs that waited now point at the approved one
                waited = tree.read_run(row["id"])
                waited.message = f"approved by {by}: continued in run {rid}"
                tree.write_run(waited)
        log.info("commit %s approved by %s (%s) -> run %s", run.commit[:10], by, via, rid)
        return {"run_id": rid, "commit": run.commit, "approved_runs": [r["id"] for r in rows]}

    def _pr_body(self, repo: Any, t: Any) -> dict[str, Any] | None:
        """Trust and baseline for a PR head the poller found; None: don't run it."""
        from jigworks.adapters.forge import ForgeError, forge_for
        from jigworks.triggers.trust import ApprovalStore, decide_pr

        assert self.index is not None
        forge = None
        if repo.forge is not None:
            try:
                forge = forge_for(repo, self.publish_http)
            except ForgeError as e:
                log.warning("%s: %s", repo.url, e)
        d = decide_pr(forge, t.pr, t.sha, t.base_branches)
        if not d.run:
            log.info("PR %s@%s not run: %s", t.pr, t.sha[:10], d.why)
            return None
        body: dict[str, Any] = {"trust": d.trust, "pr": t.pr, "author": d.author}
        if d.trust == "untrusted":
            approved = ApprovalStore(self.home.approvals).get(repo.url, t.sha)
            if approved is not None:
                body["trust"] = "approved"
                body["approval"] = {"by": approved["by"], "at": approved["at"]}
        if d.base_ref and t.project:
            rows = self.index.find_runs(project=t.project, ref=d.base_ref)
            if rows:
                body["baseline_run"] = rows[0]["id"]
        log.info("PR %s@%s: %s (%s)", t.pr, t.sha[:10], body["trust"], d.why)
        return body

    def _scan_approvals(self, repo: Any) -> None:
        """``/jigworks approve <sha>`` comments by maintainers on PRs that wait for approval."""
        from jigworks.adapters.forge import PullRequest, forge_for
        from jigworks.api.webhooks import norm_url
        from jigworks.triggers.trust import ApprovalStore, approver

        assert self.index is not None
        rows = [
            r
            for r in self.index.awaiting_approval()
            if r["repo"] and norm_url(r["repo"]) == norm_url(repo.url)
        ]
        if not rows:
            return
        forge = forge_for(repo, self.publish_http)
        if forge is None:
            return
        store = ApprovalStore(self.home.approvals)
        tree = ResultsTree(self.home.results)
        checked: set[str] = set()
        for row in rows:
            run = tree.read_run(row["id"])
            if run.pr is None or not run.commit or run.commit in checked:
                continue
            checked.add(run.commit)
            if store.get(repo.url, run.commit) is not None:
                continue
            c = approver(forge, forge.comments(PullRequest(run.pr)), run.commit)
            if c is not None:
                try:
                    self.approve(run.commit, by=c.author, via=f"PR comment {c.id}")
                except ApprovalError as e:
                    log.info("approval comment %s: %s", c.id, e)

    def _lease_sweeper(self) -> None:
        assert self.index is not None
        while not self.stop_event.wait(self.lease_sweep_s):
            for lid in self.index.revoke_stale_leases():
                log.warning("lease %s revoked: no heartbeat or out of time", lid)
                if lid in self._interactive:
                    try:
                        self.lease_end(lid, "revoked: no heartbeat or out of time")
                    except Exception:
                        log.error("ending lease %s: %s", lid, traceback.format_exc())

    def _schedule_loop(self) -> None:
        """Start runs for plan events with ``cron`` (triggers/schedule.py)."""
        from datetime import datetime

        from jigworks.plan.models import Plan
        from jigworks.triggers.schedule import due
        from jigworks.util.yamlio import load_yaml

        since = datetime.now().astimezone()
        while not self.stop_event.wait(self.schedule_tick_s):
            if not self.poll_enabled:
                continue
            now = datetime.now().astimezone()
            for repo in self.config.repos:
                try:
                    mirror = Mirror(self.home.work / "repos", repo.url)
                    if not mirror.path.exists():
                        mirror.fetch()
                    default = mirror.default_branch() or "main"
                    text = mirror.show(f"refs/heads/{default}", repo.plan)
                    if text is None:
                        continue
                    plan = Plan.model_validate(load_yaml(text, name=repo.plan).data)
                    for d in due(plan, since, now):
                        rid = self.submit(
                            {
                                "repo": repo.url,
                                "ref": d.branch or default,
                                "event": d.event,
                                "trigger": "schedule",
                                "priority": "nightly",
                            }
                        )
                        log.info("scheduled %s on %s -> run %s", d.event, repo.url, rid)
                except Exception:
                    log.error("schedule %s: %s", repo.url, traceback.format_exc())
            since = now

    def _poll_loop(self) -> None:
        from jigworks.triggers.poller import poll_repo

        assert self.index is not None
        next_poll = self._next_poll
        while not self.stop_event.wait(1):
            if not self.poll_enabled:
                continue
            for repo in self.config.repos:
                now = time.monotonic()
                if now < next_poll.get(repo.url, 0):
                    continue
                next_poll[repo.url] = now + parse_duration(repo.poll_interval)
                seen = self.index.poll_seen(repo.url)
                idx = self.index
                try:
                    triggers = poll_repo(
                        repo,
                        self.home.work / "repos",
                        seen,
                        lambda ref, sha, u=repo.url, i=idx: i.poll_set(u, ref, sha),
                        first_poll=not seen,
                    )
                except Exception:
                    log.error("poll %s crashed: %s", repo.url, traceback.format_exc())
                    continue
                for t in triggers:
                    body: dict[str, Any] = {
                        "repo": t.repo,
                        "ref": t.ref,
                        "commit": t.sha,
                        "event": t.event,
                        "trigger": "poller",
                        "priority": t.priority,
                        "project": t.project,
                    }
                    if t.pr is not None:
                        extra = self._pr_body(repo, t)
                        if extra is None:
                            continue
                        body.update(extra)
                    rid = self.submit(body)
                    log.info("%s %s@%s -> run %s (%s)", t.event, t.ref, t.sha[:10], rid, t.priority)
                if repo.pull_requests and repo.forge is not None:
                    try:
                        self._scan_approvals(repo)
                    except Exception:
                        log.error("approvals %s: %s", repo.url, traceback.format_exc())

    # ------------------------------------------------------------------ HTTP API
    def _start_server(self) -> None:
        """The API on the Unix socket (the CLI's), plus TCP if ``api.listen`` is set."""
        import socket as socketlib

        import uvicorn

        from jigworks.api.app import create_app

        path = self.home.socket
        path.unlink(missing_ok=True)
        # Bound here, not by uvicorn, which would make the socket world-writable.
        uds = socketlib.socket(socketlib.AF_UNIX, socketlib.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            uds.bind(str(path))
        finally:
            os.umask(old)
        os.chmod(path, 0o600)
        servers: list[tuple[uvicorn.Server, list[socketlib.socket] | None]] = [
            (self._uvicorn(create_app(self, tcp=False)), [uds])
        ]
        if self.config.api.listen:
            host, _, port = self.config.api.listen.rpartition(":")
            servers.append(
                (
                    self._uvicorn(
                        create_app(self, tcp=True), host=host or "127.0.0.1", port=int(port)
                    ),
                    None,
                )
            )
        for server, socks in servers:
            t = threading.Thread(
                target=server.run, kwargs={"sockets": socks}, name="api", daemon=True
            )
            t.start()
            self._threads.append(t)
            deadline = time.monotonic() + 10
            while not server.started and t.is_alive() and time.monotonic() < deadline:
                time.sleep(0.02)
            if not server.started:
                raise RuntimeError("the API server didn't start (port in use?)")
        self._servers = [s for s, _ in servers]

    @staticmethod
    def _uvicorn(app: Any, **kw: Any) -> Any:
        import uvicorn

        cfg = uvicorn.Config(app, log_level="warning", lifespan="off", access_log=False, **kw)
        return uvicorn.Server(cfg)

    def poll_now(self, repo_url: str) -> None:
        """Poll this repo at the next poller tick (a verified webhook)."""
        self._next_poll[repo_url] = 0.0
