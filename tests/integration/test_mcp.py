"""``jigworks mcp`` (D22): the MCP tools against a running daemon and the fake lab, through the
SDK's own client (in memory, as an MCP host would over stdio)."""

from __future__ import annotations

import asyncio
import json

import pytest

pytest.importorskip("mcp")

from mcp import Client

from jigworks.home import Config
from jigworks.mcpserver import build_server
from jigworks.sched.client import DaemonClient
from jigworks.sched.daemon import Daemon


@pytest.fixture
def daemon(home, fake_lab):
    d = Daemon(home, Config(), fake_lab, poll=False)
    d.start()
    yield d
    d.stop()


def data(result):
    assert not result.is_error, result.content
    if result.structured_content is not None:
        sc = result.structured_content
        return sc.get("result", sc) if set(sc) == {"result"} else sc
    return json.loads(result.content[0].text)


def test_mcp_tools(daemon, home, project):
    server, leases = build_server(DaemonClient(home))

    async def session():
        async with Client(server) as c:
            tools = (await c.list_tools()).tools
            names = {t.name for t in tools}
            hints = {t.name: t.annotations.read_only_hint for t in tools if t.annotations}
            assert hints["get_run"] is True and hints["start_run"] is False
            assert names == {
                "status",
                "list_stations",
                "list_runs",
                "get_run",
                "start_run",
                "wait_for_run",
                "get_test_record",
                "list_attachments",
                "read_attachment",
                "repro_job",
                "lease_station",
                "end_lease",
            }

            # run the smoke test on the fake lab and wait for it
            res = data(
                await c.call_tool(
                    "start_run",
                    {
                        "plan_dir": str(project),
                        "tests": ["smoke"],
                        "kinds": ["hardware"],
                        "wait_seconds": 40,  # inside pytest's 60 s, to see the run if late
                    },
                )
            )
            assert res["done"] and res["run"]["outcome"] == "passed", res
            run_id = res["run"]["run_id"]
            runs = data(await c.call_tool("list_runs", {"limit": 5}))
            assert runs[0]["id"] == run_id
            [job] = [j for j in res["run"]["jobs"] if j["kind"] == "test"]

            rec = data(await c.call_tool("get_test_record", {"job_id": job["job_id"]}))
            assert rec["status"] == "passed" and rec["station_id"]
            files = data(await c.call_tool("list_attachments", {"job_id": job["job_id"]}))
            console = next(f for f in files["attachments"] if f.endswith("console-dut.log"))
            text = data(
                await c.call_tool(
                    "read_attachment",
                    {"job_id": job["job_id"], "name": console, "max_bytes": 100},
                )
            )
            assert text.startswith("[") and "bytes not shown" in text.splitlines()[0]

            # a lease keeps the scheduler off a station until it ends
            lease = data(
                await c.call_tool("lease_station", {"selector": "board=nrf52840dk", "minutes": 5})
            )
            status = data(await c.call_tool("status", {}))
            assert status["stations"][lease["station"]]["state"] == "leased"
            assert lease["lease_id"] in leases.active
            data(await c.call_tool("end_lease", {"lease_id": lease["lease_id"]}))
            assert lease["lease_id"] not in leases.active
            stations = data(await c.call_tool("list_stations", {}))
            assert {s["id"]: s["state"] for s in stations}[lease["station"]] == "ready"

            # errors come back as tool errors, with the daemon's message
            bad = await c.call_tool("get_run", {"run_id": "r_nope"})
            assert bad.is_error and "no such run" in bad.content[0].text.lower(), bad.content
            bad = await c.call_tool("start_run", {})
            assert bad.is_error and "plan_dir or repo" in bad.content[0].text

    asyncio.run(session())
    leases.close()


def test_mcp_command_without_a_daemon(home):
    from typer.testing import CliRunner

    from jigworks.cli import app

    res = CliRunner().invoke(
        app, ["mcp", "--url", "http://127.0.0.1:9"], env={"JIGWORKS_TOKEN": ""}
    )
    assert res.exit_code == 2 and "JIGWORKS_TOKEN" in res.output
