"""Forge and chat adapters against recorded API responses; what a run publishes."""

from __future__ import annotations

import pytest

from jigworks.adapters import chat
from jigworks.adapters.forge import ForgeError, Gitea, GitHub, GitLab, PullRequest, forge_for
from jigworks.adapters.publish import chat_event, chat_message, comment, statuses
from jigworks.home import ForgeConfig, NotifyConfig, RepoConfig
from jigworks.records.models import GateRecord, JobSummary, RunRecord
from tests.helpers.replay import Replay

SHA = "0f3c2a9d1b7e4c5a6f8e9d0c1b2a3f4e5d6c7b8a"
MARK = "<!-- jigworks:fw -->"


def repo(url: str, **forge) -> RepoConfig:
    return RepoConfig(url=url, forge=ForgeConfig(token="env:FORGE_TOKEN", **forge))


@pytest.fixture(autouse=True)
def _token(monkeypatch):
    monkeypatch.setenv("FORGE_TOKEN", "tok123")


# ------------------------------------------------------------------ config -> client
def test_forge_is_inferred_from_the_repo_url():
    gh = forge_for(repo("git@github.com:acme/fw.git"))
    assert isinstance(gh, GitHub) and gh.api == "https://api.github.com" and gh.project == "acme/fw"
    gl = forge_for(repo("https://gitlab.com/acme/firmware/fw.git"))
    assert isinstance(gl, GitLab) and gl.api == "https://gitlab.com/api/v4"
    assert gl.pid == "acme%2Ffirmware%2Ffw"
    cb = forge_for(repo("https://codeberg.org/acme/fw.git"))
    assert isinstance(cb, Gitea) and cb.api == "https://codeberg.org/api/v1"
    own = forge_for(repo("https://git.acme.dev/fw/app.git", kind="forgejo", project="fw/app2"))
    assert isinstance(own, Gitea) and own.project == "fw/app2"
    ghe = forge_for(repo("https://ghe.acme.dev/fw/app.git", kind="github"))
    assert isinstance(ghe, GitHub) and ghe.api == "https://ghe.acme.dev/api/v3"
    assert forge_for(RepoConfig(url="https://github.com/acme/fw.git")) is None


def test_forge_config_errors_are_explained(monkeypatch):
    with pytest.raises(ForgeError, match=r"forge\.kind"):
        forge_for(repo("https://git.acme.dev/fw/app.git"))
    monkeypatch.delenv("FORGE_TOKEN")
    with pytest.raises(ForgeError, match="token"):
        forge_for(repo("https://github.com/acme/fw.git"))


# ------------------------------------------------------------------ GitHub
def test_github_statuses_pr_lookup_and_comment_edit():
    http = (
        Replay()
        .on("POST", r"/statuses/", 201, "github/status_created.json")
        .on("GET", rf"/commits/{SHA}/pulls$", 200, "github/commit_pulls.json")
        .on("GET", r"/issues/42/comments\?per_page=100&page=1$", 200, "github/issue_comments.json")
        .on("PATCH", r"/issues/comments/2410000007$", 200, "github/comment.json")
    )
    gh = forge_for(repo("https://github.com/acme/fw.git"), http)
    assert gh is not None
    gh.set_status(SHA, "jigworks/fw", "failure", "x" * 200, "https://bench/r.html")
    call = http.calls[0]
    assert call.url == f"https://api.github.com/repos/acme/fw/statuses/{SHA}"
    assert call.headers["Authorization"] == "Bearer tok123"
    assert call.body["state"] == "failure" and len(call.body["description"]) == 140
    assert call.body["target_url"] == "https://bench/r.html"

    pr = gh.pull_request_for(SHA)
    assert pr == PullRequest(42, "https://github.com/acme/fw/pull/42")  # the open one
    assert gh.upsert_comment(pr, MARK, f"new body\n\n{MARK}") == "updated"
    assert http.sent("PATCH")[0].body == {"body": f"new body\n\n{MARK}"}
    assert not http.sent("POST", "comments")


def test_github_creates_the_comment_when_absent_and_skips_closed_prs():
    http = (
        Replay()
        .on("GET", r"/commits/.*/pulls$", 200, "github/commit_pulls.json")
        .on("GET", r"/issues/42/comments", 200, [])
        .on("POST", r"/issues/42/comments$", 201, "github/comment.json")
    )
    gh = forge_for(repo("https://github.com/acme/fw.git"), http)
    assert gh is not None
    assert gh.upsert_comment(PullRequest(42), MARK, "body") == "created"
    assert http.sent("POST")[0].body["body"].endswith(MARK)  # marker appended

    closed_only = Replay().on("GET", r"/pulls$", 200, [{"number": 41, "state": "closed"}])
    gh2 = forge_for(repo("https://github.com/acme/fw.git"), closed_only)
    assert gh2 is not None and gh2.pull_request_for(SHA) is None


# ------------------------------------------------------------------ GitLab
def test_gitlab_maps_states_ignores_same_state_and_edits_notes():
    http = (
        Replay()
        .on("POST", r"/statuses/", 400, "gitlab/status_transition_error.json")
        .on(
            "GET",
            r"/repository/commits/.*/merge_requests$",
            200,
            "gitlab/commit_merge_requests.json",
        )
        .on("GET", r"/merge_requests/7/notes\?", 200, "gitlab/notes.json")
        .on("PUT", r"/merge_requests/7/notes/1900001$", 200, {"id": 1900001})
    )
    gl = forge_for(repo("https://gitlab.com/acme/firmware/fw.git"), http)
    assert gl is not None
    gl.set_status(SHA, "jigworks/fw", "failure", "failed", None)  # 400 "transition": ignored
    sent = http.calls[0]
    assert sent.url.endswith(f"/projects/acme%2Ffirmware%2Ffw/statuses/{SHA}")
    assert sent.body == {"state": "failed", "name": "jigworks/fw", "description": "failed"}
    assert sent.headers == {"PRIVATE-TOKEN": "tok123"}

    pr = gl.pull_request_for(SHA)
    assert pr is not None and pr.number == 7
    assert gl.upsert_comment(pr, MARK, f"b\n\n{MARK}") == "updated"
    assert http.sent("PUT")

    bad = Replay().on("POST", r"/statuses/", 403, {"message": "403 Forbidden"})
    gl2 = forge_for(repo("https://gitlab.com/acme/fw.git"), bad)
    assert gl2 is not None
    with pytest.raises(Exception, match="403"):
        gl2.set_status(SHA, "c", "success", "d", None)


# ------------------------------------------------------------------ Forgejo / Gitea
def test_gitea_pr_lookup_404_means_no_pr_and_comments_page_with_limit():
    http = (
        Replay()
        .on("POST", r"/statuses/", 201, "gitea/status_created.json")
        .on("GET", r"/commits/.*/pull$", 200, "gitea/commit_pull.json")
        .on("GET", r"/issues/3/comments\?limit=50&page=1$", 200, "gitea/comments.json")
        .on("POST", r"/issues/3/comments$", 201, {"id": 880002})
    )
    cb = forge_for(repo("https://codeberg.org/acme/fw.git"), http)
    assert cb is not None
    cb.set_status(SHA, "jigworks/fw", "pending", "running", None)
    assert http.calls[0].headers == {"Authorization": "token tok123"}
    pr = cb.pull_request_for(SHA)
    assert pr is not None and pr.number == 3
    assert cb.upsert_comment(pr, MARK, "b") == "created"

    none = Replay().on("GET", r"/pull$", 404, "gitea/not_found.json")
    cb2 = forge_for(repo("https://codeberg.org/acme/fw.git"), none)
    assert cb2 is not None and cb2.pull_request_for(SHA) is None


# ------------------------------------------------------------------ what a run publishes
def a_run(**kw) -> RunRecord:
    base = dict(
        run_id="r_01TEST",
        project="fw",
        repo="https://github.com/acme/fw.git",
        commit=SHA,
        ref="main",
        event="push",
        outcome="failed",
        jobs=[
            JobSummary(
                job_id="j1",
                key="a",
                kind="test",
                test_id="smoke",
                variant="hw",
                target="nrf52840dk",
                status="failed",
                diagnoses=["assertion"],
            ),
            JobSummary(
                job_id="j2",
                key="b",
                kind="test",
                test_id="boot",
                variant="hw",
                target="nrf52840dk",
                status="broken",
                diagnoses=["console_silent", "usb_gone"],
            ),
            JobSummary(
                job_id="j3", key="c", kind="test", test_id="unit", variant="host", status="passed"
            ),
        ],
        gates=[
            GateRecord(id="hw", result="failed", kind="tests", details=["failed: a | b"]),
            GateRecord(id="size", result="passed", kind="measurement", details=["ok"]),
        ],
    )
    base.update(kw)
    return RunRecord.model_validate(base)


def test_status_states_per_gate_and_run():
    s = {x.context: x for x in statuses(a_run())}
    assert s["jigworks/fw"].state == "failure"
    assert s["jigworks/fw"].description == "failed: 1 passed, 1 failed, 1 broken"
    assert s["jigworks/fw/hw"].state == "failure" and s["jigworks/fw/size"].state == "success"

    inc = a_run(outcome="incomplete", gates=[GateRecord(id="hw", result="unknown")])
    s = {x.context: x for x in statuses(inc)}
    assert s["jigworks/fw"].state == "pending" and s["jigworks/fw/hw"].state == "pending"

    running = statuses(a_run(outcome="running", gates=[]), ["hw", "size"])
    assert [(x.context, x.state) for x in running] == [
        ("jigworks/fw", "pending"),
        ("jigworks/fw/hw", "pending"),
        ("jigworks/fw/size", "pending"),
    ]

    over = a_run(override={"by": "lab-lead", "reason": "USB hub died", "at": "t"})
    s = {x.context: x for x in statuses(over)}
    assert all(x.state == "success" for x in s.values())
    assert s["jigworks/fw/hw"].description == "overridden by lab-lead: USB hub died"


def test_pr_comment_has_gates_categories_known_issues_and_marker():
    links = {"console_silent": {"url": "https://issues/7", "note": "hub resets"}}
    body = comment(a_run(), links=links, report_url="https://bench/runs/r_01TEST.html")
    assert body.startswith("### Jigworks · fw · **failed**")
    assert "run [r_01TEST](https://bench/runs/r_01TEST.html)" in body
    assert "| hw | failed | failed: a \\| b |" in body  # pipes escaped
    assert "| `console_silent` | 1: boot:hw @ nrf52840dk | [hub resets](https://issues/7) |" in body
    assert "| `assertion` | 1: smoke:hw @ nrf52840dk |  |" in body
    assert body.endswith(MARK)
    over = comment(a_run(override={"by": "lab-lead", "reason": "hub", "at": "t"}))
    assert "**overridden**" in over and "> Overridden by lab-lead: hub" in over


def test_chat_events_and_payloads():
    branches = ["main"]
    assert chat_event(a_run(), None, branches) == "main_failed"
    assert chat_event(a_run(ref="feature/x"), None, branches) is None
    assert chat_event(a_run(outcome="passed"), "failed", branches) == "main_fixed"
    assert chat_event(a_run(outcome="passed"), "passed", branches) is None
    assert chat_event(a_run(outcome="incomplete"), None, branches) is None

    text = chat_message(a_run(), "main_failed", "https://bench/r.html")
    assert "**fw**: `main` @ `0f3c2a9d1b` **failed**" in text
    assert "failed gates: hw" in text and "`assertion` x1" in text

    slack = chat.payload("slack", "**fw** <b> [run](https://x/y)")
    assert slack == {"text": "*fw* &lt;b&gt; <https://x/y|run>"}
    matrix = chat.payload("matrix", "**fw** `main` [run](https://x/y)")
    assert matrix["text"] == "**fw** `main` run (https://x/y)"
    assert matrix["html"] == '<b>fw</b> <code>main</code> <a href="https://x/y">run</a>'

    http = Replay().on("POST", r"hooks\.slack\.com", 200, "ok")
    chat.send(NotifyConfig(kind="zulip", url="https://hooks.slack.com/T/B/x"), "hi", http)
    assert http.calls[0].body == {"text": "hi"}
    with pytest.raises(ValueError, match="url is not set"):
        chat.send(NotifyConfig(url="env:NOPE_NOT_SET"), "hi", http)


def test_ntfy_posts_json_to_the_server_root_with_title_and_click():
    http = Replay().on("POST", r"^https://ntfy\.lab/$", 200, {"id": "abc", "event": "message"})
    target = NotifyConfig(kind="ntfy", url="https://ntfy.lab/jigworks", token="env:FORGE_TOKEN")
    chat.send(
        target, chat_message(a_run(), "main_failed", "https://bench/r.html"), http, "main_failed"
    )
    [c] = http.calls
    assert c.headers == {"Authorization": "Bearer tok123"}
    assert c.body["topic"] == "jigworks" and c.body["priority"] == 4
    assert c.body["title"] == "fw: main @ 0f3c2a9d1b failed (run r_01TEST, push)"
    assert c.body["click"] == "https://bench/r.html" and c.body["tags"] == ["rotating_light"]
    assert "failed gates: hw" in c.body["message"] and c.body["markdown"] is True
    with pytest.raises(ValueError, match="topic"):
        chat.send(NotifyConfig(kind="ntfy", url="https://ntfy.lab/"), "x", http)


def test_sizes_compare_with_the_size_gates_baseline(tmp_path):
    from jigworks.records.writer import ResultsTree
    from jigworks.report.summary import read_baseline

    tree = ResultsTree(tmp_path)
    for rid in ("r_01MAIN", "r_01BRANCH"):
        tree.write_run(a_run(run_id=rid, gates=[]))
    pr = a_run(
        run_id="r_01PR",
        baseline_run="r_01BRANCH",  # previous run on the PR branch
        gates=[GateRecord(id="rom", result="passed", kind="measurement", baseline_run="r_01MAIN")],
    )
    base = read_baseline(tree, pr)
    assert base is not None and base.run_id == "r_01MAIN"
    plain = a_run(run_id="r_01X", baseline_run="r_01BRANCH", gates=[])
    base = read_baseline(tree, plain)
    assert base is not None and base.run_id == "r_01BRANCH"


# ------------------------------------------------------------------ trust (M4)
def test_pull_info_and_write_access_per_forge():
    from jigworks.adapters.forge import Comment, Gitea, GitLab

    gl = GitLab(
        "https://gitlab.example/api/v4",
        "grp/fw",
        "tok",
        Replay()
        .on(
            "GET",
            r"/projects/grp%2Ffw/merge_requests/3$",
            200,
            {
                "iid": 3,
                "state": "opened",
                "author": {"username": "eve", "id": 9},
                "source_project_id": 2,
                "target_project_id": 1,
                "target_branch": "main",
                "sha": "abc",
            },
        )
        .on("GET", r"/members/all/9$", 200, {"access_level": 20})  # Reporter
        .on("GET", r"/members/all/5$", 200, {"access_level": 30}),  # Developer
    )
    info = gl.pull(3)
    assert (info.author, info.from_fork, info.base_ref, info.open) == ("eve", True, "main", True)
    assert gl.can_write("eve", 9) is False and gl.can_write("dev", 5) is True
    assert gl.can_write("ghost", 77) is False  # 404: not a member

    gt = Gitea(
        "https://codeberg.org/api/v1",
        "acme/fw",
        "tok",
        Replay()
        .on("GET", r"/collaborators/owner/permission$", 200, {"permission": "owner"})
        .on("GET", r"/collaborators/r/permission$", 200, {"permission": "read"})
        .on(
            "GET",
            r"/issues/4/comments\?limit=50&page=1",
            200,
            [{"id": 1, "user": {"login": "owner", "id": 1}, "body": "/jigworks approve abcdef1"}],
        ),
    )
    assert gt.can_write("owner") and not gt.can_write("r") and not gt.can_write("nobody")
    from jigworks.adapters.forge import PullRequest

    assert gt.comments(PullRequest(4)) == [Comment(1, "owner", 1, "/jigworks approve abcdef1")]


def test_approve_commands_name_the_commit():
    from jigworks.adapters.forge import Comment
    from jigworks.triggers.trust import approve_commands

    sha = "abcdef1234567890"
    cs = [
        Comment(1, "a", 1, "/jigworks approve"),  # no commit: ignored
        Comment(2, "a", 1, "/jigworks approve abcdef0"),  # another commit
        Comment(3, "a", 1, "please `/jigworks approve abcdef1`"),  # not at line start
        Comment(4, "a", 1, "looks good\n/jigworks approve ABCDEF12"),
        Comment(5, "a", 1, "/jigworks  approve  abcdef1234567890"),
    ]
    assert [c.id for c in approve_commands(cs, sha)] == [4, 5]

    # Jigworks' own comment (awaiting approval) never approves, however it's formatted.
    run = RunRecord(
        run_id="r_1",
        project="fw",
        event="pr",
        commit=sha,
        outcome="awaiting_approval",
        jobs=[
            JobSummary(
                job_id="j",
                key="k",
                kind="test",
                test_id="t",
                variant="hw",
                status="skipped",
                reason="pending_approval",
            )
        ],
    )
    body = comment(run)
    assert "/jigworks approve abcdef1234" in body
    own = Comment(6, "bot", 1, body.replace("> `", "").replace("`", ""))
    assert approve_commands([own], sha) == []
