"""A loopback ``jigworks agent`` for tests: the real HTTP/WebSocket server on 127.0.0.1."""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import uvicorn

from jigworks.remote.agent import Agent, create_agent_app, station_json
from jigworks.remote.registry import write_agent_inventory
from jigworks.station.inventory import Inventory
from tests.helpers.netfault import NetFault


@dataclass
class Loopback:
    agent: Agent
    url: str
    inventory_dir: Path  # the coordinator's view: stations with an `agent:` block
    server: uvicorn.Server
    net: NetFault | None = None  # between the coordinator and the agent, when asked for

    @property
    def inventory(self) -> Inventory:
        return Inventory.load(self.inventory_dir)


@contextlib.contextmanager
def loopback_agent(
    inventory: Inventory,
    root: Path,
    *,
    name: str = "bench1",
    lost_s: float = 15.0,
    faults: bool = False,
    builds: list[str] | None = None,
) -> Iterator[Loopback]:
    """``builds``: a build agent too, running jobs in the home ``root/agent-jigworks``."""
    jobs = None
    if builds:
        from jigworks.home import Home
        from jigworks.remote.jobs import AgentJobs

        jobs = AgentJobs(
            Home(root / "agent-jigworks").ensure(),
            builds,
            lambda d: agent.artifact_path(d),
        )
    agent = Agent(
        inventory, root / "agent-home", root / "agent-locks", name=name, lost_s=lost_s, jobs=jobs
    )
    app = create_agent_app(agent)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="off")
    )
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "agent did not start"
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    agent.start_expiry()
    net = NetFault("127.0.0.1", port) if faults else None
    out = root / "coordinator-agents"
    write_agent_inventory(
        out,
        {
            "name": name,
            "url": net.url if net else url,
            "key": agent.key,
            "stations": [station_json(s) for s in inventory.stations],
        },
    )
    try:
        yield Loopback(agent, url, out, server, net)
    finally:
        if net is not None:
            net.close()
        agent.stop()
        server.should_exit = True
        t.join(timeout=10)
