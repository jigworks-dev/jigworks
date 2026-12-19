"""The daemon's loops: dispatch (each queued run on its own thread), the schedule, and the poller.

Functions of the daemon (``dm``), split from ``daemon.py`` (decision 0020, section 6)."""

from __future__ import annotations

import functools
import logging
import threading
import time
import traceback
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hillab import plugins
from hillab.git.mirror import GitError, Mirror
from hillab.records.models import RunRecord
from hillab.records.writer import ResultsTree
from hillab.remote.client import unix_url
from hillab.sched import agents, approvals
from hillab.sched.approvals import ApprovalLog
from hillab.sched.engine import Engine, RunError
from hillab.sched.runstate import EventLog, request_from_json
from hillab.station.inventory import Inventory
from hillab.util.timefmt import parse_duration

if TYPE_CHECKING:
    from hillab.sched.daemon import Daemon

log = logging.getLogger("hillab.daemon")


# ------------------------------------------------------------------ loops
def dispatch_loop(dm: Daemon) -> None:
    assert dm.index is not None
    while not dm.stop_event.is_set():
        with dm._lock:
            dm.running = {k: t for k, t in dm.running.items() if t.is_alive()}
            free = dm.max_runs - len(dm.running)
        if free > 0:
            claimed = dm.state.claim_next(rank=plugins.queue_rank(dm))
            if claimed is not None:
                run_id, body = claimed
                with dm._lock:
                    dm.logs.setdefault(run_id, EventLog())
                t = threading.Thread(
                    target=functools.partial(run_one, dm),
                    args=(run_id, body),
                    name=f"run:{run_id}",
                    daemon=True,
                )
                with dm._lock:  # started under the lock: stop() never sees an unstarted one
                    t.start()
                    dm.running[run_id] = t
                continue
        dm.stop_event.wait(0.2)


def run_one(dm: Daemon, run_id: str, body: dict[str, Any]) -> None:
    assert dm.index is not None
    events = dm.logs[run_id]
    checkout: Path | None = None
    mirror: Mirror | None = None
    try:
        if body.get("repo") and not body.get("plan_root"):
            mirror = Mirror(dm.home.work / "repos", body["repo"]).fetch(
                pull_requests=body.get("pr") is not None
            )
            # Resolved once, to a full SHA, before the trust decision: the checkout, the
            # request and the record all use this one, never a name that could move.
            sha = mirror.resolve(body.get("commit") or body.get("ref") or "HEAD")
            body["commit"] = sha
            if (body.get("trust") or "trusted") == "trusted" and not mirror.on_branch_or_tag(sha):
                # Only a PR head (or unknown): a submit token mustn't make fork code trusted.
                log.warning("run %s: %s is on no branch or tag: untrusted", run_id, sha[:10])
                body["trust"] = "untrusted"
            if body.get("trust") == "untrusted":
                # a commit approved before runs approved, as the PR poller's do (D17): a second
                # run of it must not wait for an approval that `hillab approve` can't repeat
                approved = ApprovalLog(dm.home.approvals).get(body["repo"], sha)
                if approved is not None:
                    log.info("run %s: %s was approved by %s", run_id, sha[:10], approved["by"])
                    body["trust"] = "approved"
                    body["approval"] = {
                        k: approved[k] for k in ("by", "by_id", "at") if k in approved
                    }
            checkout = mirror.checkout(sha, dm.home.work / "checkouts" / run_id)
            # the repo's plan where config.yaml says it is (examples/x/hillab.yaml)
            cfg = next((r for r in dm.config.repos if r.url == body["repo"]), None)
            plan_root = checkout / cfg.plan if cfg is not None else checkout
        else:
            plan_root = Path(body["plan_root"])
        req = request_from_json(body, plan_root)
        req.run_id = run_id
        # a restricted token's agents take only runs of its projects (decision 0015); a
        # local directory's run is no configured project's
        run_project = None if body.get("plan_root") else dm.config.project_of(body.get("repo"))
        inventory = dm.inventory
        if body.get("inventory"):
            inventory = Inventory.load(Path(body["inventory"]))
        engine = Engine(
            dm.home,
            dm.config,
            inventory,
            index=dm.index,
            listener=events.add,
            stations=dm.stations if inventory is dm.inventory else None,
            health=dm.health if inventory is dm.inventory else None,
            connected_workers=lambda: agents.connected_workers(dm, run_project),
            grants=dm.grants,
            links=dm.tunnels.link,
            link_fault=dm.note_link_fault,
            proxy_url=unix_url(dm.home.socket),
        )
        engine.publish_http = dm.publish_http
        # secrets go to configured repos' runs only, never a local directory's (one cloned
        # by path for a repro, say: decision 0016, section 5.1)
        from hillab.policy import repo_config

        configured = repo_config(dm.config, body.get("repo")) is not None
        engine.secrets = dm.secrets if configured else dm.secrets.empty()
        with dm._lock:
            dm.engines[run_id] = engine
            by = dm.cancelled.pop(run_id, None)
        if by is not None:  # cancelled while it was being set up: its jobs end skipped
            engine.cancel(by=by)
        prepared = engine.prepare(req)
        engine.execute(prepared)
    except (RunError, GitError) as e:
        fail_run(dm, run_id, body, str(e))
        events.add("error", {"error": str(e)})
        events.add("run_finished", {"run_id": run_id, "outcome": "error"})
    except Exception:
        msg = traceback.format_exc()
        log.error("run %s crashed: %s", run_id, msg)
        fail_run(dm, run_id, body, msg)
        events.add("error", {"error": msg})
        events.add("run_finished", {"run_id": run_id, "outcome": "error"})
    finally:
        dm.engines.pop(run_id, None)
        dm.state.queue_done(run_id)
        if mirror is not None and checkout is not None:
            mirror.remove_checkout(checkout)


def fail_run(dm: Daemon, run_id: str, body: dict[str, Any], message: str) -> None:
    tree = ResultsTree(dm.home.results)
    try:
        run = tree.read_run(run_id)
    except FileNotFoundError:
        run = RunRecord(run_id=run_id, project="?", event=body.get("event") or "manual")
    run.outcome = "error"
    run.message = message[-2000:]
    run.commit = run.commit or body.get("commit")
    tree.write_run(run)
    assert dm.index is not None
    dm.index.upsert_run(run)
    if run.project != "?":
        pub = dm.publisher()
        pub.finished(run)
        for err in pub.errors:
            log.warning("publish %s: %s", run_id, err)


def schedule_loop(dm: Daemon) -> None:
    """Start runs for plan events with ``cron`` (triggers/schedule.py)."""
    from datetime import datetime

    from hillab.git.schedule import due
    from hillab.plan.models import Plan
    from hillab.util.yamlio import load_yaml

    since = datetime.now().astimezone()
    while not dm.stop_event.wait(dm.schedule_tick_s):
        if not dm.poll_enabled:
            continue
        now = datetime.now().astimezone()
        for repo in dm.config.repos:
            try:
                mirror = Mirror(dm.home.work / "repos", repo.url)
                if not mirror.path.exists():
                    mirror.fetch()
                default = mirror.default_branch() or "main"
                text = mirror.show(f"refs/heads/{default}", repo.plan)
                if text is None:
                    continue
                plan = Plan.model_validate(load_yaml(text, name=repo.plan).data)
                for d in due(plan, since, now):
                    rid = dm.submit(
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


def poll_loop(dm: Daemon) -> None:
    from hillab.git.poller import poll_repo

    assert dm.index is not None
    next_poll = dm._next_poll
    while not dm.stop_event.wait(1):
        if not dm.poll_enabled:
            continue
        for repo in dm.config.repos:
            now = time.monotonic()
            if now < next_poll.get(repo.url, 0):
                continue
            next_poll[repo.url] = now + parse_duration(repo.poll_interval)
            seen = dm.state.poll_seen(repo.url)
            sched_state = dm.state
            try:
                triggers = poll_repo(
                    repo,
                    dm.home.work / "repos",
                    seen,
                    lambda ref, sha, u=repo.url, st=sched_state: st.poll_set(u, ref, sha),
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
                    extra = approvals.pr_body(dm, repo, t)
                    if extra is None:
                        continue
                    body.update(extra)
                rid = dm.submit(body)
                log.info("%s %s@%s -> run %s (%s)", t.event, t.ref, t.sha[:10], rid, t.priority)
            for err in plugins.after_poll(dm, repo):  # forge: /hillab approve comments
                log.error("after polling %s: %s", repo.url, err)
