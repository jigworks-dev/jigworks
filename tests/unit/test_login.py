"""Login and sessions (decision 0016, section 3): web and device logins against a fake
provider, sessions' lifetime and revocation, CSRF, the allow-list, and the CLI."""

from __future__ import annotations

import json
import logging
import os
import stat
import sys
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select
from typer.testing import CliRunner

from hillab import audit
from hillab.api.app import create_app
from hillab.api.tokens import TokenRegistry
from hillab.audit import AuditUnavailable
from hillab.cli import app as cli_app
from hillab.home import (
    AllowConfig,
    ApiConfig,
    AuthConfig,
    Config,
    ProviderConfig,
    SessionConfig,
)
from hillab.principal import Principal, from_token
from hillab.sched.daemon import Daemon
from hillab.service.auth import cli as cli_login
from hillab.service.auth import credentials, oidc, roles
from hillab.service.auth import sessions as sessions_mod
from hillab.service.auth.routes import safe_next
from hillab.service.auth.sessions import COOKIE, CSRF_HEADER, require_fresh, session_t
from tests.helpers.fake_idp import CLIENT_ID, CLIENT_SECRET, FakeIdP, fake_idp
from tests.helpers.ports import free_port

PUBLIC = "https://testserver"


def provider_cfg(idp: FakeIdP, kind: str = "oidc", **allow) -> ProviderConfig:
    allow = allow or ({"groups": ["fw-team"]} if kind == "oidc" else {"orgs": ["acme"]})
    if kind == "oidc":
        return ProviderConfig(
            name="corp",
            kind="oidc",
            client_id=CLIENT_ID,
            client_secret=CLIENT_SECRET,
            issuer=idp.url,
            allow=AllowConfig(**allow),
        )
    return ProviderConfig(
        name="github",
        kind="github",
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        web=idp.url,
        api=idp.url,
        allow=AllowConfig(**allow),
    )


def auth_config(
    idp: FakeIdP, *providers: ProviderConfig, public: str = PUBLIC, port: int | None = None
) -> Config:
    return Config(
        api=ApiConfig(listen=f"127.0.0.1:{port or free_port()}"),
        auth=AuthConfig(public_url=public, providers=list(providers) or [provider_cfg(idp)]),
    )


@pytest.fixture
def idp():
    with fake_idp() as i:
        yield i


@pytest.fixture
def started(home):
    """Start a daemon with the given config; stopped at the end."""
    made: list[Daemon] = []

    def start(cfg: Config) -> Daemon:
        d = Daemon(home, cfg, None, poll=False)
        d.start()
        made.append(d)
        return d

    yield start
    for d in made:
        d.stop()


@pytest.fixture
def clock(monkeypatch):
    t = [time.time()]
    monkeypatch.setattr(sessions_mod, "now", lambda: t[0])
    return t


def browser(d: Daemon, base: str = PUBLIC) -> TestClient:
    return TestClient(create_app(d, tcp=True), base_url=base, follow_redirects=False)


def web_login(b: TestClient, idp: FakeIdP, provider: str | None = None, nxt: str = "/runs"):
    params = {"next": nxt}
    if provider:
        params["provider"] = provider
    r = b.get("/auth/login", params=params)
    assert r.status_code == 302, r.text
    back = urlsplit(idp.approve(r.headers["location"]))
    return b.get(f"{back.path}?{back.query}")


def me(b: TestClient, **kw):
    return b.get("/auth/session", **kw)


def writes(b: TestClient) -> dict[str, str]:
    """What a page of the coordinator sends with a write: the CSRF header and its Origin."""
    return {CSRF_HEADER: me(b).json()["csrf"], "Origin": PUBLIC}


# ------------------------------------------------------------------ web login
@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_web_login_through_oidc(started, idp):
    d = started(auth_config(idp))
    b = browser(d)
    with audit.capture() as events:
        r = web_login(b, idp, nxt="/runs?project=fw")
    assert r.status_code == 302 and r.headers["location"] == "/runs?project=fw"
    cookie = r.headers["set-cookie"]
    for attr in ("__Host-hl_session=hlsess_", "Secure", "HttpOnly", "SameSite=lax", "Path=/"):
        assert attr.lower() in cookie.lower()
    assert r.headers["cache-control"] == "no-store"
    # no referrer to other sites, but not no-referrer: under that, a browser's form post from
    # the device page carries "Origin: null" and the Origin check refuses it (bench, 0.15.0)
    assert r.headers["referrer-policy"] == "same-origin"
    s = me(b).json()
    assert s["kind"] == "person" and s["name"] == "corp:alice" and s["id"] == "corp:id/583231"
    assert s["groups"] == ["fw-team"] and s["session_kind"] == "web" and s["csrf"]
    assert [e["kind"] for e in events] == ["auth.login"]
    assert events[0]["actor"]["id"] == "corp:id/583231"
    assert events[0]["details"]["via"] == "web"


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_web_login_through_github(started, idp):
    d = started(auth_config(idp, provider_cfg(idp, "github")))
    b = browser(d)
    r = b.get("/auth/login")
    loc = r.headers["location"]
    q = parse_qs(urlsplit(loc).query)
    assert loc.startswith(f"{idp.url}/login/oauth/authorize?")
    assert q["scope"] == ["read:user read:org"] and q["code_challenge_method"] == ["S256"]
    assert q["redirect_uri"] == [f"{PUBLIC}/auth/callback/github"]
    back = urlsplit(idp.approve(loc))
    assert b.get(f"{back.path}?{back.query}").status_code == 302
    s = me(b).json()
    assert s["name"] == "github:alice" and s["id"] == "github:id/583231"
    assert s["groups"] == ["acme", "acme/fw"]


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_the_redirect_uri_comes_from_public_url_not_the_host_header(started, idp):
    d = started(auth_config(idp))
    b = browser(d)
    r = b.get("/auth/login", headers={"Host": "evil.example"})
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert q["redirect_uri"] == [f"{PUBLIC}/auth/callback/corp"]


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_several_providers_get_a_choice(started, idp):
    d = started(auth_config(idp, provider_cfg(idp), provider_cfg(idp, "github")))
    r = browser(d).get("/auth/login", params={"next": "//evil.example"})
    assert r.status_code == 200
    assert "provider=corp" in r.text and "provider=github" in r.text
    assert "evil" not in r.text


# ------------------------------------------------------------------ refusals at login
@pytest.mark.parametrize(
    "value",
    [
        "//evil.example/x",
        "/\\evil.example",
        "https://evil.example/",
        "javascript:alert(1)",
        "evil.example",
        "/\t/evil.example",
        "/ok\r\nSet-Cookie: x=1",
        "",
        None,
    ],
)
def test_next_must_be_a_local_path(value):
    assert safe_next(value) == "/"


def test_next_keeps_a_local_path():
    assert safe_next("/runs/r_1?x=1") == "/runs/r_1?x=1"


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_open_redirect_is_refused_end_to_end(started, idp):
    d = started(auth_config(idp))
    r = web_login(browser(d), idp, nxt="//evil.example/steal")
    assert r.status_code == 302 and r.headers["location"] == "/"


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_next_is_never_read_from_the_callback(started, idp):
    d = started(auth_config(idp))
    b = browser(d)
    r = b.get("/auth/login", params={"next": "/mine"})
    back = urlsplit(idp.approve(r.headers["location"]))
    r = b.get(f"{back.path}?{back.query}&next=https://evil.example")
    assert r.headers["location"] == "/mine"


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_a_replayed_state_is_refused(started, idp):
    d = started(auth_config(idp))
    b = browser(d)
    r = b.get("/auth/login")
    binding = r.cookies["__Host-hl_login"]
    back = urlsplit(idp.approve(r.headers["location"]))
    callback = f"{back.path}?{back.query}"
    assert b.get(callback).status_code == 302
    b.cookies.clear()
    b.cookies.set("__Host-hl_login", binding)  # even from the same browser
    with audit.capture() as events:
        again = b.get(callback)
    assert again.status_code == 403 and COOKIE not in again.headers.get("set-cookie", "")
    assert events[0]["kind"] == "auth.login_failed"
    assert events[0]["details"]["reason"] == "bad_state"


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_a_state_from_another_browser_is_refused(started, idp):
    """The state is bound to the browser that started the login (its login cookie)."""
    d = started(auth_config(idp))
    r = browser(d).get("/auth/login")
    back = urlsplit(idp.approve(r.headers["location"]))
    other = browser(d)
    res = other.get(f"{back.path}?{back.query}")
    assert res.status_code == 403
    assert me(other).status_code == 401


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_an_expired_state_is_refused(started, idp, clock):
    d = started(auth_config(idp))
    b = browser(d)
    r = b.get("/auth/login")
    back = urlsplit(idp.approve(r.headers["location"]))
    clock[0] += 601
    assert b.get(f"{back.path}?{back.query}").status_code == 403


@pytest.mark.plugin("auth")
@pytest.mark.parametrize(
    ("misbehave", "reason"),
    [
        ("wrong_nonce", "wrong_nonce"),
        ("wrong_aud", "wrong_audience"),
        ("wrong_iss", "wrong_issuer"),
        ("expired", "expired_id_token"),
        ("access_denied", "provider:access_denied"),
    ],
)
@pytest.mark.posix_only
def test_a_bad_answer_from_the_provider_is_refused(started, idp, misbehave, reason):
    d = started(auth_config(idp))
    b = browser(d)
    idp.misbehave.add(misbehave)
    with audit.capture() as events:
        r = web_login(b, idp)
    assert r.status_code == 403
    assert COOKIE not in r.headers.get("set-cookie", "")
    assert me(b).status_code == 401
    assert [(e["kind"], e["details"]["reason"]) for e in events] == [("auth.login_failed", reason)]


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_a_reused_code_is_refused(started, idp):
    d = started(auth_config(idp, provider_cfg(idp, "github")))
    b = browser(d)
    r = b.get("/auth/login")
    back = urlsplit(idp.approve(r.headers["location"]))
    code = parse_qs(back.query)["code"][0]
    assert b.get(f"{back.path}?{back.query}").status_code == 302
    # a fresh login, its state valid, but the old code: the provider refuses it
    fresh = browser(d)
    r = fresh.get("/auth/login")
    state = parse_qs(urlsplit(r.headers["location"]).query)["state"][0]
    with audit.capture() as events:
        res = fresh.get(back.path, params={"code": code, "state": state})
    assert res.status_code == 403 and me(fresh).status_code == 401
    assert events[0]["details"]["reason"] == "code_rejected"


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_the_allow_list_is_checked_at_login(started, idp):
    d = started(auth_config(idp, provider_cfg(idp, users=["id/bob"])))
    b = browser(d)
    with audit.capture() as events:
        r = web_login(b, idp)
    assert r.status_code == 403 and "alice may not log in" in r.text
    assert me(b).status_code == 401
    assert events[0]["kind"] == "auth.login_failed"
    assert events[0]["actor"]["id"] == "corp:id/583231"
    assert events[0]["details"]["reason"] == "not_allowed"


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_the_allow_list_is_checked_again_after_a_config_change(started, idp):
    cfg = auth_config(idp)
    d = started(cfg)
    b = browser(d)
    web_login(b, idp)
    assert me(b).status_code == 200
    d.config = cfg.model_copy(
        update={
            "auth": cfg.auth.model_copy(update={"providers": [provider_cfg(idp, users=["id/bob"])]})
        }
    )
    assert me(b).status_code == 401
    d.config = cfg.model_copy(update={"auth": cfg.auth.model_copy(update={"providers": []})})
    assert me(b).status_code == 401  # its provider removed


@pytest.mark.parametrize(
    ("allow", "user", "ok"),
    [
        ({"domains": ["acme.example"]}, {}, True),
        ({"domains": ["acme.example"]}, {"email_verified": False}, False),
        ({"groups": ["other"]}, {}, False),
        ({"users": ["ALICE"]}, {}, False),  # a bare name never matches an OIDC login
        ({"users": ["id/1"]}, {}, True),  # the subject does
        ({"users": ["ALICE@acme.example"]}, {}, True),
    ],
)
def test_oidc_allow_list(allow, user, ok):
    ident = oidc.Identity(
        provider="corp",
        subject="1",
        login="alice",
        email="alice@acme.example",
        email_verified=user.get("email_verified", True),
        groups=frozenset({("fw-team", "fw-team")}),
    )
    cfg = ProviderConfig(name="corp", kind="oidc", client_id="x", issuer="https://i", allow=allow)
    assert oidc.identity_allowed(ident, cfg) is ok


def test_github_teams_and_orgs_allow():
    ident = oidc.Identity(
        provider="github", subject="1", login="alice", groups=frozenset({("acme/fw", "2")})
    )

    def cfg(**allow):
        return ProviderConfig(name="github", kind="github", client_id="x", allow=allow)

    assert oidc.identity_allowed(ident, cfg(teams=["acme/fw"]))
    assert not oidc.identity_allowed(ident, cfg(orgs=["acme/fw"]))  # a team isn't an org
    assert not oidc.identity_allowed(ident, cfg(teams=["acme/other"]))


# ------------------------------------------------------------------ sessions
@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_only_the_session_hash_is_stored(started, idp):
    d = started(auth_config(idp))
    b = browser(d)
    web_login(b, idp)
    secret = b.cookies.get(COOKIE)
    assert secret and secret.startswith("hlsess_")
    with d.index.engine.begin() as c:
        rows = [dict(r) for r in c.execute(select(session_t)).mappings()]
    assert len(rows) == 1
    assert secret not in json.dumps(rows, default=str)
    assert rows[0]["sha256"] == sessions_mod.sha256(secret)


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_a_person_without_roles_may_do_nothing(started, idp):
    d = started(auth_config(idp))
    b = browser(d)
    web_login(b, idp)
    assert b.get("/status").status_code == 403
    assert b.get("/runs").status_code == 403
    assert b.get("/auth/sessions").status_code == 403


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_a_session_works_as_a_bearer_too(started, idp):
    d = started(auth_config(idp))
    b = browser(d)
    web_login(b, idp)
    secret = b.cookies.get(COOKIE)
    cli = browser(d)
    r = cli.get("/auth/session", headers={"Authorization": f"Bearer {secret}"})
    assert r.status_code == 200 and r.json()["name"] == "corp:alice"
    assert (
        cli.get("/auth/session", headers={"Authorization": "Bearer hlsess_nope"}).status_code == 401
    )


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_roles_grants_is_used_when_it_exists(started, idp, monkeypatch):
    """Stream C's ``roles.grants`` fills a person's rights; the session calls it."""

    def grants(p: Principal, config, **kw) -> Principal:
        from dataclasses import replace

        return replace(p, scopes=frozenset({"read"}), labs=None, projects=None, roles=("viewer:x",))

    monkeypatch.setattr(roles, "grants", grants, raising=False)
    d = started(auth_config(idp))
    b = browser(d)
    web_login(b, idp)
    assert b.get("/status").status_code == 200
    assert me(b).json()["roles"] == ["viewer:x"]


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_web_sessions_expire_when_idle(started, idp, clock):
    d = started(auth_config(idp))
    b = browser(d)
    web_login(b, idp)
    clock[0] += 2 * 3600 - 5
    assert me(b).status_code == 200  # in use: the idle clock restarts
    clock[0] += 2 * 3600 - 5
    assert me(b).status_code == 200
    clock[0] += 2 * 3600 + 5
    assert me(b).status_code == 401


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_web_sessions_expire_after_their_lifetime_even_in_use(started, idp, clock):
    d = started(auth_config(idp))
    b = browser(d)
    web_login(b, idp)
    for _ in range(11):
        clock[0] += 3600
        assert me(b).status_code == 200
    clock[0] += 3600 + 1
    d.sessions._swept = clock[0]  # refused by the check itself, not by the sweep
    assert me(b).status_code == 401


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_cli_sessions_have_no_idle_limit_but_expire(started, idp, clock):
    d = started(auth_config(idp))
    ident = oidc.Identity(
        provider="corp", subject="583231", login="alice", groups=frozenset({("fw-team", "fw-team")})
    )
    secret, _ = d.sessions.create(ident, kind="cli", client_addr="", client_agent="")
    cli = browser(d)
    h = {"Authorization": f"Bearer {secret}"}
    clock[0] += 11 * 3600
    assert cli.get("/auth/session", headers=h).status_code == 200
    clock[0] += 3600 + 1
    d.sessions._swept = clock[0]
    assert cli.get("/auth/session", headers=h).status_code == 401


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_session_lifetimes_come_from_config(started, idp, clock):
    cfg = auth_config(idp)
    cfg = cfg.model_copy(
        update={"auth": cfg.auth.model_copy(update={"session": SessionConfig(lifetime="1h")})}
    )
    d = started(cfg)
    b = browser(d)
    web_login(b, idp)
    clock[0] += 3601
    assert me(b).status_code == 401


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_last_seen_is_written_at_most_once_a_minute(started, idp, clock):
    d = started(auth_config(idp))
    b = browser(d)
    web_login(b, idp)
    sid = me(b).json()["session_id"]
    first = d.sessions.get(sid)["last_seen_at"]
    clock[0] += 30
    me(b)
    assert d.sessions.get(sid)["last_seen_at"] == first
    clock[0] += 31
    me(b)
    assert d.sessions.get(sid)["last_seen_at"] == clock[0]


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_expired_sessions_are_swept(started, idp, clock):
    d = started(auth_config(idp))
    b = browser(d)
    web_login(b, idp)
    clock[0] += 13 * 3600
    me(b)  # more than an hour since the last sweep: this request sweeps
    with d.index.engine.begin() as c:
        assert c.execute(select(session_t)).first() is None


# ------------------------------------------------------------------ CSRF
@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_cookie_writes_need_the_csrf_header_and_origin(started, idp):
    d = started(auth_config(idp))
    b = browser(d)
    web_login(b, idp)
    h = writes(b)
    assert b.post("/auth/logout").status_code == 403
    assert (
        b.post("/auth/logout", headers={**h, "Origin": "https://evil.example"}).status_code == 403
    )
    assert (
        b.post("/auth/logout", headers={CSRF_HEADER: "wrong", "Origin": PUBLIC}).status_code == 403
    )
    assert b.post("/auth/logout", headers={CSRF_HEADER: h[CSRF_HEADER]}).status_code == 403
    assert me(b).status_code == 200  # none of those logged out
    assert b.post("/auth/logout", headers=h).status_code == 200
    assert me(b).status_code == 401


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_csrf_is_checked_on_routes_behind_need(started, idp, monkeypatch):
    """The app's ``need()`` calls check_csrf for cookie requests."""
    from dataclasses import replace

    monkeypatch.setattr(
        roles,
        "grants",
        lambda p, c, **kw: replace(p, scopes=frozenset({"admin"}), roles=("admin",)),
        raising=False,
    )
    d = started(auth_config(idp))
    b = browser(d)
    web_login(b, idp)
    sid = me(b).json()["session_id"]
    assert b.delete(f"/auth/sessions/{sid}").status_code == 403
    assert me(b).status_code == 200
    assert b.delete(f"/auth/sessions/{sid}", headers=writes(b)).status_code == 200
    assert me(b).status_code == 401


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_bearer_requests_are_exempt_from_csrf(started, idp):
    d = started(auth_config(idp))
    b = browser(d)
    web_login(b, idp)
    secret = b.cookies.get(COOKIE)
    cli = browser(d)
    r = cli.post("/auth/logout", headers={"Authorization": f"Bearer {secret}"})
    assert r.status_code == 200


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_websocket_upgrades_with_a_cookie_need_csrf(started, idp):
    d = started(auth_config(idp))
    b = browser(d)
    web_login(b, idp)
    row = d.sessions.get(me(b).json()["session_id"])
    p = d.sessions.principal(row)

    def req(headers, query=None):
        return SimpleNamespace(method="GET", headers=headers, query_params=query or {}, cookies={})

    up = {"upgrade": "websocket", "origin": PUBLIC}
    assert d.sessions.check_csrf(req(up), p)
    assert d.sessions.check_csrf(req(up, {"csrf": row["csrf"]}), p) is None
    assert d.sessions.check_csrf(req({"upgrade": "websocket"}, {"csrf": row["csrf"]}), p)


# ------------------------------------------------------------------ logout and revocation
@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_logout_ends_only_this_session_and_all_ends_every_one(started, idp):
    d = started(auth_config(idp))
    one, two, three = browser(d), browser(d), browser(d)
    for b in (one, two, three):
        web_login(b, idp)
    with audit.capture() as events:
        r = one.post("/auth/logout", headers=writes(one))
    assert r.json() == {"ok": True, "revoked": 1}
    assert 'hl_session=""' in r.headers["set-cookie"] or "Max-Age=0" in r.headers["set-cookie"]
    assert [e["kind"] for e in events] == ["auth.logout"]
    assert me(one).status_code == 401 and me(two).status_code == 200
    with audit.capture() as events:
        r = two.post("/auth/logout", params={"all": "1"}, headers=writes(two))
    assert r.json()["revoked"] == 2
    assert [e["kind"] for e in events] == ["auth.session_revoked", "auth.logout"]
    assert me(two).status_code == 401 and me(three).status_code == 401


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_logout_all_revokes_and_says_so_without_the_audit_log(started, idp, caplog):
    """Revocation goes ahead without its audit event (as ``token revoke``): taking access away
    matters more than the record. The answer is an error saying it wasn't recorded."""
    d = started(auth_config(idp))
    one, two = browser(d), browser(d)
    web_login(one, idp)
    web_login(two, idp)

    class Down:
        def write(self, event, required):
            if required:
                raise AuditUnavailable("disk full")

    h = writes(one)
    audit.install(Down())
    try:
        r = one.post("/auth/logout", params={"all": "1"}, headers=h)
    finally:
        audit.install(audit.NullSink())
    assert r.status_code == 503 and "audit_unavailable" in r.json()["error"]
    assert "isn't in the audit log" in r.json()["error"]
    assert r.headers["cache-control"] == "no-store"
    assert me(two).status_code == 401
    assert me(one).status_code == 401
    assert any("isn't in the audit log" in m for m in caplog.messages)


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_an_admin_revoke_takes_effect_on_the_next_request(started, idp, home):
    d = started(auth_config(idp))
    b = browser(d)
    web_login(b, idp)
    _, admin = TokenRegistry(home.tokens).create("ops", ["admin"])
    ops = browser(d)
    h = {"Authorization": f"Bearer {admin}"}
    listed = ops.get("/auth/sessions", headers=h).json()
    assert [s["person"] for s in listed] == ["corp:alice"]
    assert "sha256" not in listed[0] and "csrf" not in listed[0]
    assert ops.get("/auth/sessions", headers=h, params={"person": "corp:bob"}).json() == []
    with audit.capture() as events:
        assert ops.delete(f"/auth/sessions/{listed[0]['id']}", headers=h).status_code == 200
    assert events[0]["kind"] == "auth.session_revoked"
    assert events[0]["subject"] == {"kind": "session", "id": listed[0]["id"]}
    assert me(b).status_code == 401
    assert ops.delete(f"/auth/sessions/{listed[0]['id']}", headers=h).status_code == 404
    assert ops.get("/auth/sessions", headers=h).json() == []


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_an_admin_revoke_revokes_and_says_so_without_the_audit_log(started, idp, home, caplog):
    """If auth.session_revoked can't be written, the session is revoked anyway, and the
    answer is an error saying the revocation isn't recorded."""
    d = started(auth_config(idp))
    b = browser(d)
    web_login(b, idp)
    _, admin = TokenRegistry(home.tokens).create("ops", ["admin"])
    h = {"Authorization": f"Bearer {admin}"}
    sid = me(b).json()["session_id"]

    class Down:
        def write(self, event, required):
            if required:
                raise AuditUnavailable("disk full")

    audit.install(Down())
    try:
        r = browser(d).delete(f"/auth/sessions/{sid}", headers=h)
    finally:
        audit.install(audit.NullSink())
    assert r.status_code == 503
    assert "isn't in the audit log" in r.json()["error"]
    assert me(b).status_code == 401
    assert any("isn't in the audit log" in m for m in caplog.messages)


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_managing_sessions_needs_admin(started, idp, home):
    d = started(auth_config(idp))
    _, reader = TokenRegistry(home.tokens).create("r", ["read", "lab"])
    r = browser(d).get("/auth/sessions", headers={"Authorization": f"Bearer {reader}"})
    assert r.status_code == 403


# ------------------------------------------------------------------ freshness
def test_require_fresh(clock):
    cfg = Config(
        api=ApiConfig(listen="127.0.0.1:1"),
        auth=AuthConfig(public_url=PUBLIC, fresh="1h"),
    )
    from datetime import UTC, datetime

    def person(age: float) -> Principal:
        at = datetime.fromtimestamp(clock[0] - age, UTC)
        return Principal(kind="person", id="corp:id/1", name="corp:a", authenticated_at=at)

    require_fresh(person(3000), "approve", cfg)
    with pytest.raises(HTTPException) as e:
        require_fresh(person(3700), "approve", cfg)
    assert e.value.status_code == 401 and "log in again" in str(e.value.detail)
    require_fresh(person(3700), "read", cfg)  # not a sensitive action
    entry = SimpleNamespace(id="t1", name="ci", scopes=["admin"], labs=None, projects=None)
    require_fresh(from_token(entry), "approve", cfg)  # type: ignore[arg-type]
    with pytest.raises(HTTPException):
        require_fresh(Principal(kind="person", id="x", name="x"), "approve", cfg)


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_managing_sessions_needs_a_fresh_login(started, idp, monkeypatch, clock):
    from dataclasses import replace

    monkeypatch.setattr(
        roles,
        "grants",
        lambda p, c, **kw: replace(p, scopes=frozenset({"admin"}), roles=("admin",)),
        raising=False,
    )
    d = started(auth_config(idp))
    b = browser(d)
    web_login(b, idp)
    assert b.get("/auth/sessions").status_code == 200
    clock[0] += 3601
    r = b.get("/auth/sessions")
    assert r.status_code == 401 and "log in again" in r.json()["error"]


# ------------------------------------------------------------------ tokens and no auth
@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_tokens_still_work_with_auth(started, idp, home):
    d = started(auth_config(idp))
    _, secret = TokenRegistry(home.tokens).create("ci", ["read"])
    c = browser(d)
    h = {"Authorization": f"Bearer {secret}"}
    assert c.get("/status", headers=h).status_code == 200
    s = c.get("/auth/session", headers=h).json()
    assert s["kind"] == "token" and s["name"] == "ci" and "csrf" not in s
    assert c.post("/runs", headers=h, json={"repo": "x"}).status_code == 403  # scope, as before


@pytest.mark.posix_only
def test_without_auth_there_are_no_auth_routes_and_tokens_work(started, home):
    d = started(Config(api=ApiConfig(listen=f"127.0.0.1:{free_port()}")))
    assert d.sessions is None
    _, secret = TokenRegistry(home.tokens).create("ci", ["read"])
    c = browser(d)
    for path in ("/auth/login", "/auth/session", "/auth/device", "/auth/sessions"):
        assert c.get(path).status_code == 404, path
    assert c.post("/auth/device/token", json={}).status_code == 404
    assert c.get("/status", headers={"Authorization": f"Bearer {secret}"}).status_code == 200
    assert c.get("/status").status_code == 401
    # a session-looking bearer or cookie is just not a valid credential
    assert c.get("/status", headers={"Authorization": "Bearer hlsess_x"}).status_code == 401
    c.cookies.set(COOKIE, "hlsess_x")
    assert c.get("/status").status_code == 401


@pytest.mark.posix_only
def test_auth_routes_are_tcp_only(started, idp):
    d = started(auth_config(idp))
    sock = TestClient(create_app(d, tcp=False), base_url=PUBLIC)
    assert sock.get("/auth/login").status_code == 404
    assert sock.get("/status").status_code == 200  # the socket's user, as before


# ------------------------------------------------------------------ the device flow
def start_device(c: TestClient) -> dict:
    r = c.post("/auth/device", json={"client": "hillab test"})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    return r.json()


def approve(b: TestClient, user_code: str, decision: str = "approve", **over):
    data = {"user_code": user_code, "csrf": me(b).json()["csrf"], "decision": decision}
    data.update(over.pop("data", {}))
    headers = {"Origin": PUBLIC, **over.pop("headers", {})}
    return b.post("/auth/device", data=data, headers=headers)


def poll(c: TestClient, start: dict):
    return c.post("/auth/device/token", json={"device_code": start["device_code"]})


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_device_flow(started, idp, clock):
    d = started(auth_config(idp))
    cli = browser(d)
    start = start_device(cli)
    assert start["verification_uri"] == f"{PUBLIC}/auth/device"
    assert start["verification_uri_complete"].endswith(f"?code={start['user_code']}")
    assert poll(cli, start).json()["error"] == "authorization_pending"
    assert poll(cli, start).json()["error"] == "slow_down"  # too soon
    clock[0] += 10
    b = browser(d)
    # not logged in: the page sends the browser through login, then back to the code
    r = b.get("/auth/device", params={"code": start["user_code"]})
    assert r.status_code == 302 and r.headers["location"].startswith("/auth/login?next=")
    nxt = parse_qs(urlsplit(r.headers["location"]).query)["next"][0]
    assert nxt == f"/auth/device?code={start['user_code']}"
    assert web_login(b, idp, nxt=nxt).headers["location"] == nxt
    page = b.get(nxt)
    assert start["user_code"] in page.text and "hillab test" in page.text
    assert "testclient" in page.text  # the requesting address
    with audit.capture() as events:
        assert approve(b, start["user_code"]).status_code == 200
        got = poll(cli, start).json()
    assert [e["kind"] for e in events] == ["auth.device_approved", "auth.login"]
    assert events[1]["details"]["via"] == "cli"
    assert got["person"] == "corp:alice" and got["session"].startswith("hlsess_")
    s = cli.get("/auth/session", headers={"Authorization": f"Bearer {got['session']}"}).json()
    assert s["session_kind"] == "cli" and s["name"] == "corp:alice"
    # the CLI's login is as old as the browser's
    assert s["authenticated_at"] == me(b).json()["authenticated_at"]
    assert poll(cli, start).json()["error"] == "expired_token"  # used once


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_device_flow_denied(started, idp):
    d = started(auth_config(idp))
    cli, b = browser(d), browser(d)
    start = start_device(cli)
    web_login(b, idp)
    approve(b, start["user_code"], "deny")
    assert poll(cli, start).json()["error"] == "access_denied"


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_device_approval_needs_csrf_and_origin(started, idp):
    d = started(auth_config(idp))
    cli, b = browser(d), browser(d)
    start = start_device(cli)
    web_login(b, idp)
    r = approve(b, start["user_code"], data={"csrf": "wrong"})
    assert r.status_code == 403
    r = approve(b, start["user_code"], headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    r = browser(d).post(
        "/auth/device", data={"user_code": start["user_code"], "csrf": "x", "decision": "approve"}
    )
    assert r.status_code == 401  # not logged in
    assert poll(cli, start).json()["error"] == "authorization_pending"


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_device_codes_expire(started, idp, clock):
    d = started(auth_config(idp))
    cli, b = browser(d), browser(d)
    start = start_device(cli)
    web_login(b, idp)
    clock[0] += 601
    assert approve(b, start["user_code"]).status_code == 400
    assert poll(cli, start).json()["error"] == "expired_token"


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_device_approval_rechecks_the_approver(started, idp):
    """A session revoked between approval and the CLI's poll gives no session."""
    d = started(auth_config(idp))
    cli, b = browser(d), browser(d)
    start = start_device(cli)
    web_login(b, idp)
    approve(b, start["user_code"])
    b.post("/auth/logout", headers=writes(b))
    assert poll(cli, start).json()["error"] == "access_denied"


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_an_unknown_user_code_shows_the_form(started, idp):
    d = started(auth_config(idp))
    b = browser(d)
    web_login(b, idp)
    r = b.get("/auth/device", params={"code": "BCDF-GHJK"})
    assert r.status_code == 400 and "isn't valid" in r.text
    assert b.get("/auth/device").status_code == 200


# ------------------------------------------------------------------ no secret leaks
@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_no_secret_reaches_the_log_or_the_audit_log(started, idp, caplog):
    d = started(auth_config(idp))
    b, cli = browser(d), browser(d)
    caplog.set_level(logging.DEBUG)
    with audit.capture() as events:
        r = b.get("/auth/login")
        loc = r.headers["location"]
        state = parse_qs(urlsplit(loc).query)["state"][0]
        back = urlsplit(idp.approve(loc))
        code = parse_qs(back.query)["code"][0]
        b.get(f"{back.path}?{back.query}")
        b.get(f"{back.path}?{back.query}")  # a replay, refused: logged and audited
        start = start_device(cli)
        approve(b, start["user_code"])
        got = poll(cli, start).json()
        web_secret = b.cookies.get(COOKIE) or ""
        b.post("/auth/logout", params={"all": "1"}, headers=writes(b))
    cookie = r.cookies.get("__Host-hl_login") or ""
    secrets_seen = [
        web_secret,
        got["session"],
        state,
        code,
        start["device_code"],
        cookie,
        CLIENT_SECRET,
    ]
    assert all(secrets_seen[:5])
    # the daemon's log: hillab and its server (the test's own HTTP clients log URLs)
    daemon_log = "\n".join(
        r.getMessage() for r in caplog.records if r.name.startswith(("hillab", "uvicorn"))
    )
    assert "refused (bad_state)" in daemon_log
    dump = json.dumps(events) + daemon_log
    for s in filter(None, secrets_seen):
        assert s not in dump
    assert {e["kind"] for e in events} >= {"auth.login", "auth.login_failed", "auth.logout"}


# ------------------------------------------------------------------ config checks
def errors_of(**auth) -> str:
    from pydantic import ValidationError

    base = {
        "public_url": "https://ci.example",
        "providers": [
            {"name": "gh", "kind": "github", "client_id": "x", "allow": {"users": ["a"]}}
        ],
    }
    api = auth.pop("api", {"listen": "0.0.0.0:8470"})
    try:
        Config.model_validate({"api": api, "auth": {**base, **auth}})
    except ValidationError as e:
        return str(e)
    return ""


def test_a_good_auth_config_passes():
    assert errors_of() == ""
    assert errors_of(public_url="http://127.0.0.1:8470") == ""
    assert errors_of(public_url="http://localhost:8470/") == ""


@pytest.mark.plugin("auth")
@pytest.mark.parametrize(
    ("auth", "message"),
    [
        ({"api": {}}, "auth: needs api.listen"),
        ({"public_url": "http://ci.example"}, "auth.public_url: must be https://"),
        ({"public_url": "https://ci.example/hl"}, "auth.public_url: the coordinator's origin"),
        ({"public_url": "ci.example"}, "auth.public_url: not a URL"),
        ({"fresh": "soon"}, "auth.fresh"),
        (
            {"providers": [{"name": "gh", "kind": "github", "client_id": "x"}]},
            "auth.providers[0] (gh).allow: needs users",
        ),
        (
            {
                "providers": [
                    {"name": "gh", "kind": "github", "client_id": "x", "allow": {"users": ["a"]}},
                    {"name": "gh", "kind": "github", "client_id": "y", "allow": {"users": ["a"]}},
                ]
            },
            "a second provider named 'gh'",
        ),
        (
            {
                "providers": [
                    {"name": "corp", "kind": "oidc", "client_id": "x", "allow": {"groups": ["a"]}}
                ]
            },
            "auth.providers[0] (corp).issuer",
        ),
        (
            {
                "providers": [
                    {"name": "gh", "kind": "github", "client_id": "x", "allow": {"domains": ["a"]}}
                ]
            },
            "GitHub doesn't give a verified email",
        ),
    ],
)
def test_auth_config_errors(auth, message):
    assert message in errors_of(**auth)


def test_check_id_token_unit():
    import base64

    cfg = ProviderConfig(
        name="c", kind="oidc", client_id="me", issuer="https://i", allow={"users": ["a"]}
    )
    p = oidc.OIDCProvider(cfg)

    def tok(**claims):
        base = {"iss": "https://i", "sub": "1", "aud": "me", "exp": 2000, "iat": 1000, "nonce": "n"}
        body = base64.urlsafe_b64encode(json.dumps({**base, **claims}).encode()).decode()
        return f"e30.{body.rstrip('=')}.sig"

    assert p.check_id_token(tok(), "n", now=1500)["sub"] == "1"
    assert p.check_id_token(tok(aud=["me", "x"], azp="me"), "n", now=1500)
    for bad, why in [
        (tok(aud=["me", "x"]), "wrong_audience"),  # several audiences: azp required
        (tok(azp="x"), "wrong_audience"),
        (tok(iat=9999), "bad_id_token"),
        (tok(nonce=None), "wrong_nonce"),
        ("not-a-hlt", "bad_id_token"),
    ]:
        with pytest.raises(oidc.LoginError) as e:
            p.check_id_token(bad, "n", now=1500)
        assert e.value.reason == why
    with pytest.raises(oidc.LoginError):
        p.check_id_token(tok(), "n", now=2001)


def test_pkce_challenge_is_rfc7636():
    # RFC 7636, appendix B
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert oidc.pkce_challenge(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"


# ------------------------------------------------------------------ the CLI's credentials
@pytest.fixture
def xdg(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))  # Windows: never the real one
    monkeypatch.delenv("HILLAB_TOKEN", raising=False)
    return tmp_path / "xdg"


def test_credentials_file(xdg):
    credentials.save(
        "https://CI.example:443/", {"session": "hlsess_a", "expires_at": "2999-01-01T00:00:00Z"}
    )
    p = credentials.path()
    assert p.is_file()
    if sys.platform != "win32":  # Windows: private by the folder's ACL, not by mode bits
        assert p == xdg / "hillab" / "credentials.json"
        assert stat.S_IMODE(p.stat().st_mode) == 0o600
        assert stat.S_IMODE(p.parent.stat().st_mode) == 0o700
    assert credentials.load("https://ci.example") == "hlsess_a"
    assert credentials.load("https://ci.example:8443") is None
    credentials.save(
        "http://127.0.0.1:8470", {"session": "hlsess_b", "expires_at": "2000-01-01T00:00:00Z"}
    )
    assert credentials.load("http://127.0.0.1:8470/") is None  # expired
    assert credentials.urls() == ["http://127.0.0.1:8470", "https://ci.example"]
    credentials.delete("https://ci.example/")
    assert credentials.load("https://ci.example") is None
    assert [f for f in os.listdir(p.parent) if f.endswith(".tmp")] == []


@pytest.mark.plugin("auth")
def test_hillab_token_wins_over_a_session(xdg, monkeypatch):
    from hillab.sched.client import credential_for

    credentials.save("https://ci.example", {"session": "hlsess_a", "expires_at": None})
    assert credential_for("https://ci.example") == "hlsess_a"
    monkeypatch.setenv("HILLAB_TOKEN", "hlt_x")
    assert credential_for("https://ci.example") == "hlt_x"


# ------------------------------------------------------------------ the CLI, end to end
def browser_side(d: Daemon, idp: FakeIdP, public: str, done: list) -> None:
    """A person at a browser: waits for the CLI's code, logs in and approves it."""
    try:
        deadline = time.monotonic() + 20
        while not d.sessions.devices and time.monotonic() < deadline:
            time.sleep(0.05)
        user_code = next(iter(d.sessions.devices.values())).user_code
        b = TestClient(
            create_app(d, tcp=True),
            base_url=public.replace("http:", "https:"),
            follow_redirects=False,
        )
        web_login(b, idp)
        h = {"Origin": public}
        data = {"user_code": user_code, "csrf": me(b).json()["csrf"], "decision": "approve"}
        done.append(b.post("/auth/device", data=data, headers=h).status_code)
    except Exception as e:  # pragma: no cover - reported by the main thread
        done.append(e)


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_cli_login_whoami_logout(started, idp, xdg, monkeypatch):
    port = free_port()
    public = f"http://127.0.0.1:{port}"
    d = started(auth_config(idp, public=public, port=port))
    monkeypatch.setattr(cli_login, "_sleep", lambda s: time.sleep(0.05))
    done: list = []
    t = threading.Thread(target=browser_side, args=(d, idp, public, done))
    t.start()
    runner = CliRunner()
    r = runner.invoke(cli_app, ["login", "--url", public])
    t.join()
    assert done == [200], done
    assert r.exit_code == 0, r.output
    assert "/auth/device?code=" in r.output and "Logged in to" in r.output
    assert "corp:alice" in r.output
    secret = credentials.load(public)
    assert secret and secret.startswith("hlsess_") and secret not in r.output
    r = runner.invoke(cli_app, ["whoami", "--url", public])
    assert r.exit_code == 0 and r.output.startswith("corp:alice (person"), r.output
    r = runner.invoke(cli_app, ["whoami", "--url", public, "--json"])
    assert json.loads(r.output)["data"]["name"] == "corp:alice"
    r = runner.invoke(cli_app, ["logout"])  # the only coordinator logged in to
    assert r.exit_code == 0 and "Logged out" in r.output
    assert credentials.load(public) is None
    c = browser(d)
    assert c.get("/auth/session", headers={"Authorization": f"Bearer {secret}"}).status_code == 401
    r = runner.invoke(cli_app, ["whoami", "--url", public])
    assert r.exit_code == 2 and "not logged in" in r.output


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_cli_session_list_and_revoke(started, idp, xdg, home):
    port = free_port()
    public = f"http://127.0.0.1:{port}"
    d = started(auth_config(idp, public=public, port=port))
    ident = oidc.Identity(
        provider="corp", subject="583231", login="alice", groups=frozenset({("fw-team", "fw-team")})
    )
    victim, row = d.sessions.create(ident, kind="cli", client_addr="10.0.0.9", client_agent="x")
    _, admin = TokenRegistry(home.tokens).create("ops", ["admin"])
    runner = CliRunner()
    env = {"HILLAB_TOKEN": admin}
    r = runner.invoke(cli_app, ["session", "list", "--url", public], env=env)
    assert r.exit_code == 0 and row["id"] in r.output and "10.0.0.9" in r.output
    r = runner.invoke(cli_app, ["session", "revoke", row["id"], "--url", public], env=env)
    assert r.exit_code == 0, r.output
    c = browser(d)
    assert c.get("/auth/session", headers={"Authorization": f"Bearer {victim}"}).status_code == 401


@pytest.mark.plugin("auth")
def test_cli_logout_without_the_server_still_forgets_the_session(xdg):
    url = f"http://127.0.0.1:{free_port()}"
    credentials.save(url, {"session": "hlsess_a", "expires_at": None})
    r = CliRunner().invoke(cli_app, ["logout", "--url", url])
    assert r.exit_code == 0
    assert "warning: couldn't end the session" in r.output
    assert credentials.load(url) is None


@pytest.mark.plugin("auth")
def test_cli_whoami_on_the_socket(xdg):
    import getpass

    r = CliRunner().invoke(cli_app, ["whoami"])
    assert r.exit_code == 0 and r.output.strip() == f"local ({getpass.getuser()})"


@pytest.mark.plugin("auth")
def test_cli_login_obeys_slow_down(xdg, monkeypatch):
    from hillab.sched.client import DaemonError

    answers = ["authorization_pending", "slow_down", "authorization_pending"]
    slept: list[float] = []

    class Fake:
        def post(self, path, body):
            if path == "/auth/device":
                return {
                    "device_code": "dc",
                    "user_code": "BCDF-GHJK",
                    "verification_uri_complete": "https://ci/auth/device?code=BCDF-GHJK",
                    "interval": 5,
                    "expires_in": 600,
                }
            if answers:
                raise DaemonError(answers.pop(0))
            return {"session": "hlsess_z", "person": "corp:a", "expires_at": "2999-01-01T00:00:00Z"}

    monkeypatch.setattr(cli_login, "_client", lambda url, secret: Fake())
    monkeypatch.setattr(cli_login, "_sleep", slept.append)
    r = CliRunner().invoke(cli_app, ["login", "--url", "https://ci"])
    assert r.exit_code == 0, r.output
    assert slept == [5, 5, 10, 10]
    assert credentials.load("https://ci") == "hlsess_z"


@pytest.mark.plugin("auth")
def test_cli_login_reports_a_denial(xdg, monkeypatch):
    from hillab.sched.client import DaemonError

    class Fake:
        def post(self, path, body):
            if path == "/auth/device":
                return {
                    "device_code": "dc",
                    "user_code": "BCDF-GHJK",
                    "verification_uri_complete": "u",
                    "interval": 1,
                }
            raise DaemonError("access_denied")

    monkeypatch.setattr(cli_login, "_client", lambda url, secret: Fake())
    monkeypatch.setattr(cli_login, "_sleep", lambda s: None)
    r = CliRunner().invoke(cli_app, ["login", "--url", "https://ci"])
    assert r.exit_code == 1 and "denied" in r.output
    assert credentials.load("https://ci") is None


def test_need_asks_a_person_for_a_fresh_login_on_every_sensitive_route():
    """need() itself checks freshness, so no route with a sensitive action can forget it."""
    import inspect

    from hillab.api import access

    src = inspect.getsource(access.make_access)
    need_src = src[src.index("def need(") : src.index("read = Depends(need(")]
    assert "require_fresh(p, action, daemon.config)" in need_src


@pytest.mark.posix_only
@pytest.mark.plugin("auth")
def test_the_root_page_says_who_is_logged_in(started, idp):
    """A login with no ``next`` lands on ``/``: it used to be a 404 (bench, 0.15.0)."""
    d = started(auth_config(idp))
    b = browser(d)
    r = b.get("/")
    assert r.status_code == 200 and "/auth/login" in r.text
    web_login(b, idp)
    r = b.get("/")
    assert r.status_code == 200 and "corp:alice" in r.text
    assert r.headers["referrer-policy"] == "same-origin"
