"""The coordinator's record of registered agents: one inventory file per agent and lab.

When an agent registers, its stations are written to ``<home>/agents/<agent>--<lab>.yaml`` (mode
0600: it holds the agent's key) with an ``agent:`` block. Those files are ordinary inventory
sources, so a job's child process opens the station through the agent without knowing it.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jigworks.remote import protocol

NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")


@dataclass
class AgentState:
    name: str
    url: str
    key: str = ""
    version: str = ""
    stations: list[str] = field(default_factory=list)
    busy: list[str] = field(default_factory=list)  # locked by something else on the agent's host
    files: list[Path] = field(default_factory=list)
    digest: str = ""  # of the station definitions last written; "" = from disk, not checked
    registered_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.monotonic)
    lost: bool = False
    profile: dict[str, Any] = field(default_factory=dict)  # its host (decision 0009)
    builds: list[str] = field(default_factory=list)  # the systems it builds (decision 0011)
    holds: list[str] = field(default_factory=list)  # its Yocto work dirs

    def link(self, now: float | None = None) -> str:
        age = (now or time.monotonic()) - self.last_seen
        return "lost" if self.lost or age > protocol.LOST_S else "ok"

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "url": self.url,
            "version": self.version,
            "stations": self.stations,
            "busy": self.busy,
            "link": self.link(),
            "last_seen_s": round(time.monotonic() - self.last_seen, 1),
            "profile": self.profile,
            **({"builds": self.builds} if self.builds else {}),
        }


def stations_digest(body: dict[str, Any]) -> str:
    """What the agent says about its stations (labels, devices, settings), as a short hash."""
    blob = json.dumps(body.get("stations") or [], sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]


def write_agent_inventory(directory: Path, body: dict[str, Any]) -> tuple[list[Path], list[str]]:
    """Write the registering agent's stations; returns (files, qualified station ids)."""
    name = body["name"]
    if not NAME.match(name):
        raise ValueError(f"bad agent name {name!r}")
    by_lab: dict[str, list[dict[str, Any]]] = {}
    for st in body.get("stations") or []:
        st = dict(st)
        by_lab.setdefault(st.pop("lab", "") or "", []).append(st)
    directory.mkdir(parents=True, exist_ok=True)
    files, ids = [], []
    for lab, stations in sorted(by_lab.items()):
        if not lab or not NAME.match(lab):
            raise ValueError(f"agent {name}: stations need a valid lab name (got {lab!r})")
        doc = {
            "schema_version": "1",
            "lab": lab,
            "agent": {"name": name, "url": body["url"], "key": body["key"]},
            "stations": stations,
        }
        path = directory / f"{name}--{lab}.yaml"
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f, indent=2)  # JSON is YAML 1.2
        tmp.replace(path)
        files.append(path)
        ids += [f"{lab}/{s['id']}" for s in stations]
    for stale in directory.glob(f"{name}--*.yaml"):
        if stale not in files:
            stale.unlink()
    return files, ids


def write_profile(directory: Path, name: str, profile: dict[str, Any]) -> None:
    """Keep an agent's host profile next to its stations, for ``jigworks check``."""
    if not NAME.match(name):
        raise ValueError(f"bad agent name {name!r}")
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.profile.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(profile, indent=1, sort_keys=True))
    tmp.replace(path)


def read_profiles(directory: Path) -> dict[str, dict[str, Any]]:
    """Every registered agent's last profile, by agent name."""
    out = {}
    for f in sorted(directory.glob("*.profile.json")) if directory.is_dir() else []:
        try:
            out[f.name.removesuffix(".profile.json")] = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
    return out
