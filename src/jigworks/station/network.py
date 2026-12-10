"""The ``ip``/``ethernet`` medium for native_sim topologies (Phase 2b M3, D30).

Each attempt gets its own network, inside a user and network namespace held by the
``jigworks-netns`` helper:

* a bridge ``jw0`` with the host side's address, ``192.0.2.254/24``;
* a TAP per node (``jw-0``, ``jw-1``, ...) on the bridge; each node's ``zephyr.exe`` attaches to
  its TAP (``-eth-if``) with a MAC and an IPv4 address Jigworks assigns (``192.0.2.1``, ``.2``...,
  in the topology's role order);
* impairments as ``tc netem`` on the TAPs: every frame a node sends is marked on its TAP's
  ingress with the node's number; a frame to node X leaves X's TAP, where the conditions of link
  X-Y apply to frames marked as Y's. That holds whatever MAC or address the firmware picks.
  Each direction gets them once: a ``delay`` of 80ms is 160ms round trip.

Nothing touches the host's interfaces, and the namespace goes away with its last process. The
node processes run in the namespace through ``nsenter``; tests run commands there too
(``t.network.run(["ping", "-c1", t.network.address("server")])``).
"""

from __future__ import annotations

import contextlib
import os
import select
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jigworks.placement import Requirement
from jigworks.station.drivers.base import ActionLog, DriverError

INSTALLED_HELPER = Path("/usr/local/libexec/jigworks/jigworks-netns")
APPARMOR_PROFILE = Path("/etc/apparmor.d/jigworks-netns")
SUBNET = "192.0.2"
PREFIX = 24
HOST_ADDRESS = f"{SUBNET}.254"
HOST_ADDRESS6 = "2001:db8::254"  # the prefix Zephyr's samples configure (2001:db8::1, ::2...)
BRIDGE = "jw0"
READY_TIMEOUT_S = 10.0

INSTALL_HINT = (
    "this host doesn't let Jigworks create a user namespace for the simulated network. On "
    "Ubuntu, install the helper and its AppArmor profile once: sudo $(which jigworks) netns "
    "install (see docs/operating.md, 'Simulated networks')"
)


class NetworkError(DriverError):
    def __init__(self, message: str, code: str = "network_setup_failed"):
        super().__init__(message, code=code)


def helper_command() -> list[str]:
    """The installed helper (which the AppArmor profile covers), else the packaged copy."""
    if INSTALLED_HELPER.exists() and os.access(INSTALLED_HELPER, os.X_OK):
        return [str(INSTALLED_HELPER)]
    return [sys.executable, "-I", str(Path(__file__).with_name("netns_helper.py"))]


@dataclass
class NetNode:
    role: str
    tap: str
    mac: str
    address: str
    mark: int  # the fwmark its frames carry across the bridge

    def node_args(self, options: frozenset[str]) -> list[str]:
        """native_sim options that attach the node to its TAP with its MAC and address."""
        if "-eth-if" not in options:
            raise DriverError(
                f"node {self.role!r}'s build has no native_sim Ethernet (CONFIG_ETH_NATIVE_TAP); "
                "a topology with an ip medium needs it",
                code="sim_setup_failed",
            )
        args = [f"-eth-if={self.tap}"]
        if "-mac-addr" in options:
            args.append(f"-mac-addr={self.mac}")
        if "-ipv4-addr" in options:
            args.append(f"-ipv4-addr={self.address}")
            if "-ipv4-nm" in options:
                args.append("-ipv4-nm=255.255.255.0")
        return args


def requirements(in_container: bool) -> list[Requirement]:
    """The ip medium's (decision 0009): network namespaces and TUN devices. A container
    runtime's attempt is granted NET_ADMIN and /dev/net/tun; on the host, Linux with
    util-linux and iproute2."""
    reqs = [
        Requirement("access", "net_admin", "the ip medium"),
        Requirement("access", "tun", "the ip medium"),
    ]
    if in_container:
        return reqs
    return [
        Requirement(
            "os",
            "linux",
            "the ip medium",
            hint="a container runtime (runtime: { image: ... }) or a Linux coordinator runs it",
        ),
        *reqs,
        Requirement("tool", "nsenter", "the ip medium", hint="install util-linux"),
        Requirement("tool", "ip", "the ip medium", hint="install iproute2"),
        Requirement("tool", "tc", "the ip medium", hint="install iproute2"),
    ]


@dataclass
class SimNetwork:
    workdir: Path
    actions: ActionLog
    nodes: dict[str, NetNode] = field(default_factory=dict)
    holder: subprocess.Popen[str] | None = None
    pid: int | None = None
    # A container runtime (decision 0008): (engine, container name). The container is the
    # namespace: commands run in it as root through exec, it goes away with the container.
    container: tuple[Any, str] | None = None

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self.container is not None:
            res = self.run(["ip", "link", "set", "lo", "up"], check=False)
            if res.returncode != 0:
                raise NetworkError(
                    f"the runtime's container can't set up a network: {res.stdout.strip()} "
                    "(it needs iproute2, NET_ADMIN and /dev/net/tun)"
                )
            return
        for tool in ("nsenter", "ip", "tc"):
            if shutil.which(tool) is None:
                raise NetworkError(f"{tool} not found on PATH (util-linux, iproute2)")
        argv = [*helper_command(), "hold"]
        with self.actions.track("network", "namespace"):
            self.holder = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
            from jigworks.station.children import register

            register(self.holder.pid, "netns")
            assert self.holder.stdout is not None
            ready, _, _ = select.select([self.holder.stdout], [], [], READY_TIMEOUT_S)
            line = self.holder.stdout.readline().strip() if ready else ""
            if not line.startswith("ready "):
                self.stop()
                raise NetworkError(f"{INSTALL_HINT} (helper said: {line or 'nothing'})")
            self.pid = int(line.split()[1])
            # The namespace exists; can we act in it? (The restriction lets the namespace be
            # created but strips its capabilities.)
            res = self.run(["ip", "link", "set", "lo", "up"], check=False)
            if res.returncode != 0:
                self.stop()
                raise NetworkError(f"{INSTALL_HINT} ({res.stdout.strip()})")

    def enter(self) -> list[str]:
        """Prefix that runs a command inside the namespace."""
        if self.container is not None:
            engine, name = self.container
            return engine.exec_argv(name, [], interactive=False, root=True)
        assert self.pid is not None, "network not started"
        return ["nsenter", f"--target={self.pid}", "--user", "--net", "--preserve-credentials"]

    def run(
        self, argv: list[str], check: bool = True, timeout: float = 30
    ) -> subprocess.CompletedProcess[str]:
        """Run a command in the simulated network (stdout and stderr together)."""
        with self.actions.track("network", "run", " ".join(argv)):
            res = subprocess.run(
                [*self.enter(), *argv],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=timeout,
                check=False,
            )
        if check and res.returncode != 0:
            raise NetworkError(f"{' '.join(argv)} failed: {res.stdout.strip()}")
        return res

    def stop(self) -> None:
        h = self.holder
        if h is None:
            return
        if h.stdin is not None:
            with contextlib.suppress(OSError):
                h.stdin.close()
        try:
            h.wait(timeout=5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(h.pid, signal.SIGKILL)
            h.wait(timeout=5)

    def verify_stopped(self) -> bool:
        return self.holder is None or self.holder.poll() is not None

    # ------------------------------------------------------------------ topology
    def build(self, roles: list[str], impairments: list[dict[str, Any]]) -> None:
        """The bridge, a TAP per role, and the impairments."""
        self.run(["ip", "link", "add", BRIDGE, "type", "bridge", "forward_delay", "0"])
        self.run(["ip", "addr", "add", f"{HOST_ADDRESS}/{PREFIX}", "dev", BRIDGE])
        self.run(["ip", "-6", "addr", "add", f"{HOST_ADDRESS6}/64", "dev", BRIDGE, "nodad"])
        self.run(["ip", "link", "set", BRIDGE, "up"])
        for i, role in enumerate(roles):
            n = NetNode(
                role, f"jw-{i}", f"02:4a:57:00:00:{i + 1:02x}", f"{SUBNET}.{i + 1}", mark=i + 1
            )
            owner = [] if self.container is None else ["user", str(self.container[0].uid)]
            # in a container the node may not be root (rootful Linux): it owns its TAP
            self.run(["ip", "tuntap", "add", "dev", n.tap, "mode", "tap", *owner])
            self.run(["ip", "link", "set", n.tap, "master", BRIDGE])
            self.run(["ip", "link", "set", n.tap, "up"])
            self.nodes[role] = n
        conditions = link_conditions(roles, impairments)
        if not any(conditions.values()):
            return
        for n in self.nodes.values():
            for cmd in mark_commands(n.tap, n.mark):
                self.run(["tc", *cmd])
        for dst, n in self.nodes.items():
            by_mark = {self.nodes[src].mark: c for src, c in conditions[dst].items()}
            for cmd in tc_commands(n.tap, by_mark):
                self.run(["tc", *cmd])

    # ------------------------------------------------------------------ for tests
    def address(self, role: str) -> str:
        return self.nodes[role].address

    @property
    def host_address(self) -> str:
        return HOST_ADDRESS


class TestNetwork:
    """``t.network``: the simulated network of a topology with an ip medium."""

    __test__ = False

    def __init__(self, net: SimNetwork):
        self._net = net

    def address(self, role: str) -> str:
        """The node's IPv4 address."""
        return self._net.address(role)

    @property
    def host_address(self) -> str:
        """The IPv4 address commands run with :meth:`run` have on the network."""
        return self._net.host_address

    @property
    def host_address6(self) -> str:
        """Their IPv6 address (``2001:db8::254``)."""
        return HOST_ADDRESS6

    def run(self, argv: list[str], timeout: float = 30) -> subprocess.CompletedProcess[str]:
        """Run a command on the network (``ping``, ``nc``...); returns its result, unchecked."""
        return self._net.run(list(argv), check=False, timeout=timeout)


# ---------------------------------------------------------------------- impairments
NETEM_FIELDS = ("delay", "jitter", "loss", "duplicate", "reorder", "rate")


def split_link(link: str, roles: list[str]) -> tuple[str, str]:
    """``a-b`` into its two roles (roles may contain ``-``)."""
    for i, ch in enumerate(link):
        if ch == "-" and link[:i] in roles and link[i + 1 :] in roles:
            return link[:i], link[i + 1 :]
    raise NetworkError(f"link {link!r} is not two of the roles {roles}")


def link_conditions(
    roles: list[str], impairments: list[dict[str, Any]]
) -> dict[str, dict[str, dict[str, Any]]]:
    """dst role -> src role -> merged conditions. ``*`` entries first, then specific links;
    later entries override earlier ones field by field."""
    out: dict[str, dict[str, dict[str, Any]]] = {r: {} for r in roles}
    ordered = [i for i in impairments if i.get("link", "*") == "*"] + [
        i for i in impairments if i.get("link", "*") != "*"
    ]
    for imp in ordered:
        fields = {k: imp[k] for k in NETEM_FIELDS if imp.get(k) is not None}
        if not fields:
            continue
        link = imp.get("link", "*")
        pairs = (
            [(a, b) for a in roles for b in roles if a != b]
            if link == "*"
            else [split_link(link, roles), tuple(reversed(split_link(link, roles)))]
        )
        for dst, src in pairs:
            out[dst].setdefault(src, {}).update(fields)
    return out


def _ms(v: Any) -> str:
    from jigworks.util.timefmt import parse_duration

    return f"{parse_duration(v) * 1000:g}ms"


def _pct(v: Any) -> str:
    text = str(v).strip()
    return text if text.endswith("%") else f"{float(text):g}%"


def netem_args(c: dict[str, Any]) -> list[str]:
    args: list[str] = []
    if c.get("delay") is not None or c.get("jitter") is not None:
        args += ["delay", _ms(c.get("delay") or 0)]
        if c.get("jitter") is not None:
            args.append(_ms(c["jitter"]))
    for k in ("loss", "duplicate", "reorder"):
        if c.get(k) is not None:
            args += [k, _pct(c[k])]
    if c.get("rate") is not None:
        args += ["rate", str(c["rate"])]
    return args


def mark_commands(dev: str, mark: int) -> list[list[str]]:
    """Mark every frame the node on ``dev`` sends (the TAP's ingress) with its number."""
    return [
        ["qdisc", "add", "dev", dev, "ingress"],
        ["filter", "add", "dev", dev, "parent", "ffff:", "protocol", "all", "prio", "1",
         "matchall", "action", "skbedit", "mark", str(mark)],
    ]  # fmt: skip


def tc_commands(dev: str, by_src_mark: dict[int, dict[str, Any]]) -> list[list[str]]:
    """tc commands for one TAP's egress: frames from each source node (by mark) get that link's
    conditions; the rest (other nodes, the host side) pass untouched."""
    if not by_src_mark:
        return []
    cmds = [
        ["qdisc", "add", "dev", dev, "root", "handle", "1:", "htb", "default", "1"],
        ["class", "add", "dev", dev, "parent", "1:", "classid", "1:1", "htb", "rate", "10gbit"],
    ]
    for k, (mark, c) in enumerate(sorted(by_src_mark.items()), start=10):
        cmds += [
            ["class", "add", "dev", dev, "parent", "1:", "classid", f"1:{k}", "htb", "rate", "10gbit"],
            ["qdisc", "add", "dev", dev, "parent", f"1:{k}", "handle", f"{k}:", "netem", *netem_args(c)],
            ["filter", "add", "dev", dev, "parent", "1:", "protocol", "all", "prio", "1",
             "handle", str(mark), "fw", "flowid", f"1:{k}"],
        ]  # fmt: skip
    return cmds
