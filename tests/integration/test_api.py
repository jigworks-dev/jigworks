"""The daemon's HTTP API: Unix socket and TCP listener, tokens, webhooks, schedules."""

from __future__ import annotations

import hashlib
import hmac
import json
import socket
import stat
import time
import urllib.error
import urllib.request
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from jigworks.api.app import create_app
from jigworks.api.tokens import TokenStore
from jigworks.home import ApiConfig, Config, RepoConfig
from jigworks.plan.models import Plan
from jigworks.sched.client import DaemonClient
from jigworks.sched.daemon import Daemon
from jigworks.sched.engine import RunRequest
from jigworks.triggers.schedule import due

REPO = "https://github.com/acme/fw.git"
SECRET = "s3cret"


@pytest.fixture
def daemon(home, fake_lab):
    cfg = Config(repos=[RepoConfig(url=REPO, webhook_secret=SECRET)])
    d = Daemon(home, cfg, fake_lab, poll=False)
    d.start()
    yield d
    d.stop()


@pytest.fixture
def tokens(home):
    return TokenStore(home.tokens)


def bearer(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


def test_socket_is_private(daemon, home):
    assert stat.S_IMODE(home.socket.stat().st_mode) == 0o600


def test_a_run_claimed_as_soon_as_it_is_queued_is_followed(daemon, home, project):
    """The dispatch loop may claim a run before ``submit()`` returns. Its client must still
    follow the events the run writes (a log created after the claim was one nobody wrote to,
    and following it hung), and its record mustn't be reset to the queued placeholder."""
    real_enqueue = daemon.index.enqueue

    def enqueue_and_wait_for_the_claim(run_id, priority, body):
        real_enqueue(run_id, priority, body)
        deadline = time.monotonic() + 10
        while run_id not in daemon.running and time.monotonic() < deadline:
            time.sleep(0.01)
        assert run_id in daemon.running

    daemon.index.enqueue = enqueue_and_wait_for_the_claim
    run = DaemonClient(home).submit_and_follow(RunRequest(plan_root=project), None)
    assert run["outcome"] == "passed"


def test_local_api_reads_runs_jobs_records_attachments(daemon, home, project):
    run = DaemonClient(home).submit_and_follow(RunRequest(plan_root=project), None)
    assert run["outcome"] == "passed"
    api = TestClient(create_app(daemon, tcp=False))

    assert api.get("/runs").json()[0]["id"] == run["run_id"]
    jobs = api.get(f"/runs/{run['run_id']}/jobs").json()
    test_job = next(j for j in jobs if j["kind"] == "test")
    job = api.get(f"/jobs/{test_job['id']}").json()
    assert job["status"] == "passed" and "diagnoses" in job
    record = api.get(f"/jobs/{test_job['id']}/record").json()
    assert record["status"] == "passed" and record["job_id"] == test_job["id"]

    files = api.get(f"/jobs/{test_job['id']}/attachments").json()["attachments"]
    assert files
    assert api.get(f"/jobs/{test_job['id']}/attachments/{files[0]}").status_code == 200
    assert api.get(f"/jobs/{test_job['id']}/attachments/../../../run.json").status_code == 404
    assert api.get("/jobs/j_nope").status_code == 404
    assert api.get("/runs/r_nope").json() == {"error": "no such run"}

    stations = api.get("/stations").json()
    assert {s["id"] for s in stations} == {"fake-bench/nrf-a", "fake-bench/nrf-b"}
    assert api.get("/leases").json() == []


def test_tcp_needs_a_token_with_the_right_scope(daemon, tokens, project):
    api = TestClient(create_app(daemon, tcp=True))
    assert api.get("/status").status_code == 401
    assert api.get("/status", headers=bearer("jwt_wrong")).status_code == 401

    _, reader = tokens.create("dashboard", ["read"])
    assert api.get("/status", headers=bearer(reader)).status_code == 200
    r = api.post("/runs", json={"repo": REPO}, headers=bearer(reader))
    assert r.status_code == 403 and "submit" in r.json()["error"]
    assert api.post("/shutdown", headers=bearer(reader)).status_code == 403

    _, ci = tokens.create("ci", ["submit"])
    # over TCP only configured repos, never local paths: both are code the daemon would run
    r = api.post("/runs", json={"plan_root": str(project)}, headers=bearer(ci))
    assert r.status_code == 403
    r = api.post("/runs", json={"repo": "https://evil.example/x.git"}, headers=bearer(ci))
    assert r.status_code == 403
    r = api.post("/runs", json={"repo": "git@github.com:acme/fw.git"}, headers=bearer(ci))
    assert r.status_code == 201
    queued = daemon.index.queue(("queued", "running", "done"))
    body = json.loads(next(q for q in queued if q["run_id"] == r.json()["run_id"])["request"])
    assert body["repo"] == REPO and body["trigger"] == "api" and body["requested_by"] == "ci"

    tokens.revoke("ci")
    assert api.post("/runs", json={"repo": REPO}, headers=bearer(ci)).status_code == 401


def test_enqueue_from_a_git_hook_is_accepted_locally(daemon, home, tmp_path):
    import subprocess

    from typer.testing import CliRunner

    from jigworks.cli import app as cli

    repo = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
    r = CliRunner().invoke(
        cli, ["enqueue", str(repo), "main", "--event", "push", "--home", str(home.root)]
    )
    assert "literal_error" not in r.output, r.output
    queued = daemon.index.queue(("queued", "running", "done"))
    assert json.loads(queued[-1]["request"])["trigger"] == "hook"


def test_unknown_fields_are_rejected(daemon):
    api = TestClient(create_app(daemon, tcp=False))
    r = api.post("/runs", json={"plan_root": "/x", "colour": "red"})
    assert r.status_code == 422


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_tcp_listener_serves_with_tokens(home, fake_lab):
    port = free_port()
    cfg = Config(api=ApiConfig(listen=f"127.0.0.1:{port}"))
    d = Daemon(home, cfg, fake_lab, poll=False)
    d.start()
    try:
        _, secret = TokenStore(home.tokens).create("t", ["read"])
        url = f"http://127.0.0.1:{port}/stations"
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(url, timeout=5)
        assert e.value.code == 401
        req = urllib.request.Request(url, headers=bearer(secret))
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert len(json.loads(resp.read())) == 2
        # the CLI's socket still works alongside
        assert DaemonClient(home).alive()
        # and DaemonClient speaks TCP with a token (jigworks mcp --url)
        tcp = DaemonClient(None, url=f"http://127.0.0.1:{port}/", token=secret)
        assert tcp.alive() and len(tcp.get("/stations")) == 2
        assert not DaemonClient(None, url=f"http://127.0.0.1:{port}", token="wrong").alive()
    finally:
        d.stop()


# ---------------------------------------------------------------- webhooks
def github(event: str, payload: dict, secret: str = SECRET) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return body, {"X-GitHub-Event": event, "X-Hub-Signature-256": sig}


GH_REPO = {"repository": {"clone_url": REPO, "ssh_url": "git@github.com:acme/fw.git"}}


def test_github_push_webhook_polls_now(daemon):
    api = TestClient(create_app(daemon, tcp=True))  # webhooks need no token, only the HMAC
    body, headers = github("push", {"ref": "refs/heads/main", **GH_REPO})
    r = api.post("/hooks", content=body, headers=headers)
    assert r.json() == {"action": "poll", "repo": REPO, "reason": None}
    assert daemon._next_poll[REPO] == 0.0

    body, headers = github("push", {"ref": "refs/heads/main", **GH_REPO}, secret="wrong")
    assert api.post("/hooks", content=body, headers=headers).status_code == 401

    body, headers = github("pull_request", {"action": "opened", **GH_REPO})
    r = api.post("/hooks", content=body, headers=headers).json()
    assert r["action"] == "ignored" and "trust" in r["reason"]

    body, headers = github("ping", GH_REPO)
    assert api.post("/hooks", content=body, headers=headers).json()["action"] == "pong"

    other = {"repository": {"clone_url": "https://github.com/acme/other.git"}}
    body, headers = github("push", other)
    assert api.post("/hooks", content=body, headers=headers).status_code == 404


def test_gitlab_and_forgejo_webhooks(daemon):
    api = TestClient(create_app(daemon, tcp=True))
    gl = {"project": {"git_http_url": "https://github.com/acme/fw.git"}}
    headers = {"X-Gitlab-Event": "Tag Push Hook", "X-Gitlab-Token": SECRET}
    assert api.post("/hooks", json=gl, headers=headers).json()["action"] == "poll"
    headers["X-Gitlab-Token"] = "nope"
    assert api.post("/hooks", json=gl, headers=headers).status_code == 401

    body = json.dumps({"ref": "refs/heads/main", **GH_REPO}).encode()
    sig = hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
    headers = {"X-Forgejo-Event": "push", "X-Forgejo-Signature": sig}
    assert api.post("/hooks", content=body, headers=headers).json()["action"] == "poll"


def test_webhook_without_a_configured_secret_is_refused(home, fake_lab):
    d = Daemon(home, Config(repos=[RepoConfig(url=REPO)]), fake_lab, poll=False)
    api = TestClient(create_app(d, tcp=True))
    body, headers = github("push", {"ref": "refs/heads/main", **GH_REPO})
    r = api.post("/hooks", content=body, headers=headers)
    assert r.status_code == 403 and "webhook_secret" in r.json()["error"]


# ---------------------------------------------------------------- schedules
def plan_with(events: dict) -> Plan:
    return Plan.model_validate({"schema_version": "1", "name": "p", "events": events})


def test_cron_events_fire_once_per_passed_time():
    plan = plan_with(
        {
            "nightly": {"cron": "0 2 * * *", "branches": ["main"]},
            "weekly": {"cron": "0 3 * * 0"},
            "push": {"branches": ["main"]},
        }
    )
    tz = datetime.now().astimezone().tzinfo
    since = datetime(2026, 12, 2, 1, 59, 50, tzinfo=tz)  # a Wednesday
    fired = due(plan, since, since.replace(hour=2, minute=0, second=10))
    assert [(d.event, d.branch) for d in fired] == [("nightly", "main")]
    assert due(plan, since.replace(hour=2, second=10), since.replace(hour=2, minute=30)) == []
    # a long gap still fires at most once per event
    assert len(due(plan, since, since.replace(day=20))) == 2


def test_daemon_starts_scheduled_runs(home, fake_lab, project, monkeypatch):
    import subprocess

    from jigworks.triggers import schedule

    def git(*a):
        subprocess.run(["git", *a], cwd=project, check=True, capture_output=True)

    plan = project / "jigworks.yaml"
    plan.write_text(
        plan.read_text() + 'events:\n  nightly:\n    cron: "0 2 * * *"\n    run: [unit]\n'
    )
    git("init", "-q", "-b", "main")
    git("-c", "user.email=t@example.com", "-c", "user.name=t", "add", "-A")
    git("-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "one")

    fired = []

    def always_due(p, since, now):
        if fired:
            return []
        fired.append(now)
        return [schedule.Due(next(iter(schedule.scheduled_events(p))), None, now)]

    monkeypatch.setattr(schedule, "due", always_due)
    d = Daemon(home, Config(repos=[RepoConfig(url=str(project))]), fake_lab, poll=True)
    d.schedule_tick_s = 0.2
    d.start()
    try:
        t0 = time.monotonic()
        while time.monotonic() - t0 < 30:
            q = d.index.queue(("queued", "running", "done"))
            if q:
                break
            time.sleep(0.2)
        body = json.loads(q[0]["request"])
        assert (body["event"], body["ref"], body["trigger"]) == ("nightly", "main", "schedule")
    finally:
        d.stop()
