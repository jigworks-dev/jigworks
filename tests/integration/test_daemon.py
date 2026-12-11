from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from jigworks.home import Config, RepoConfig
from jigworks.records.index import Index
from jigworks.records.writer import ResultsTree
from jigworks.sched.client import DaemonClient
from jigworks.sched.daemon import Daemon, WriterBusy, WriterLock
from jigworks.sched.engine import RunRequest


@pytest.fixture
def daemon(home, fake_lab):
    d = Daemon(home, Config(), fake_lab, poll=False)
    d.start()
    yield d
    d.stop()


def wait_for(pred, timeout=60):
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout:
        v = pred()
        if v:
            return v
        time.sleep(0.2)
    raise AssertionError("timed out")


def test_submit_and_follow(daemon, home, project):
    client = DaemonClient(home)
    assert client.alive()
    events: list[str] = []
    run = client.submit_and_follow(RunRequest(plan_root=project), lambda k, d: events.append(k))
    assert run["outcome"] == "passed", run
    assert events[0] == "run_started" and events[-1] == "run_finished"
    status = client.get("/status")
    assert status["stations"]["fake-bench/nrf-a"]["state"] == "ready"


def test_writer_lock_excludes_second_writer(daemon, home):
    with pytest.raises(WriterBusy):
        WriterLock(home).acquire("test")


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_poller_triggers_on_push(home, fake_lab, project, tmp_path):
    # the project becomes a git repo with a push event on main
    plan = project / "jigworks.yaml"
    plan.write_text(plan.read_text() + "events:\n  push:\n    branches: [main]\n    run: [unit]\n")
    git(project, "init", "-q", "-b", "main")
    git(project, "-c", "user.email=t@example.com", "-c", "user.name=t", "add", "-A")
    git(project, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "one")
    cfg = Config(repos=[RepoConfig(url=str(project), poll_interval="1s")])
    d = Daemon(home, cfg, fake_lab, poll=True)
    d.start()
    try:
        idx = Index(home.index_location)
        wait_for(lambda: idx.poll_seen(str(project)))  # first poll records, no run
        time.sleep(1.5)
        assert idx.queue(("queued", "running", "done")) == []
        (project / "README").write_text("x")
        git(project, "-c", "user.email=t@example.com", "-c", "user.name=t", "add", "-A")
        git(project, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "two")
        sha = git(project, "rev-parse", "HEAD")
        q = wait_for(lambda: idx.queue(("queued", "running", "done")))
        run_id = q[0]["run_id"]
        run = wait_for(
            lambda: (
                (r := ResultsTree(home.results).read_run(run_id)).outcome
                in ("passed", "failed", "incomplete", "error")
                and r
            )
        )
        assert run.outcome == "passed", run.message
        assert run.commit == sha and run.event == "push" and run.trigger == "poller"
        assert [j.key for j in run.jobs] == [
            "build:app:nrf52840dk/nrf52840",
            "build:app:qemu_cortex_m3",
            "test:unit:host:native_sim",
        ]
    finally:
        d.stop()


def test_a_repos_plan_runs_from_where_config_says_it_is(home, fake_lab, project, tmp_path):
    """A plan in a subdirectory (examples/app/jigworks.yaml): the run loads that one, from
    there (its builds' paths are relative to it)."""
    import shutil

    repo = tmp_path / "repo"
    shutil.copytree(project, repo / "examples" / "app")
    git(repo, "init", "-q", "-b", "main")
    git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "add", "-A")
    git(repo, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "one")
    cfg = Config(repos=[RepoConfig(url=str(repo), plan="examples/app/jigworks.yaml")])
    d = Daemon(home, cfg, fake_lab, poll=False)
    d.start()
    try:
        run_id = d.submit({"repo": str(repo), "ref": "main", "event": "manual", "tests": ["unit"]})
        run = wait_for(
            lambda: (
                (r := ResultsTree(home.results).read_run(run_id)).outcome
                in ("passed", "failed", "incomplete", "error")
                and r
            )
        )
        assert run.outcome == "passed", run.message
        assert run.repo == str(repo) and run.commit
    finally:
        d.stop()
