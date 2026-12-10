"""``AttemptSpec``: everything a test attempt needs, passed from the scheduler to the test process."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class NodeImage(BaseModel):
    """What one topology node runs: its build's artifact, laid out for flashing."""

    build: str | None = None
    artifact: str | None = None
    files: dict[str, str] = Field(default_factory=dict)
    build_dir: str | None = None
    qemu_command: list[str] | None = None


class AttemptSpec(BaseModel):
    run_id: str
    job_id: str
    job_key: str
    attempt: int
    attempt_dir: str
    results_root: str
    plan_root: str
    plan_name: str
    test: dict[str, Any]  # the plan's Test model, dumped
    variant: str
    provider: str
    target: str | None = None
    # The first node's image (the only one for a single-node test); `nodes` has every role's.
    artifact: str | None = None
    artifact_files: dict[str, str] = Field(default_factory=dict)
    build_dir: str | None = None
    qemu_command: list[str] | None = None
    topology: str = "dut"
    nodes: dict[str, NodeImage] = Field(default_factory=dict)  # role -> image, in plan order
    medium: dict[str, Any] | None = None  # the topology's medium, impairments as the variant sets
    station_id: str | None = None
    # A multi-node topology on the lab: role -> (station, the device's inventory role).
    stations: dict[str, tuple[str, str]] = Field(default_factory=dict)
    inventory: list[str] = Field(default_factory=list)  # inventory sources
    timeout_s: float = 600
    env: dict[str, str] = Field(default_factory=dict)
    environment: dict[str, Any] = Field(default_factory=dict)
    seed: int | None = None
    sim_length_s: float | None = None  # bsim: simulated time
    # A container runtime (decision 0008): the simulated nodes run in one container of this
    # image, through this engine (None: the host).
    runtime_image: str | None = None
    runtime_engine: str | None = None
    work_dir: str | None = None


def node_images(spec: AttemptSpec, station: Any) -> Any:
    """Set ``node.image`` on each of ``station``'s nodes from ``spec.nodes`` and return the
    first role's image (``t.artifact``), or None without a build."""
    from pathlib import Path

    from jigworks.station.drivers.base import FlashImage

    first = None
    for role, ni in spec.nodes.items():
        image = (
            FlashImage(
                ni.artifact,
                {k: Path(v) for k, v in ni.files.items()},
                Path(ni.build_dir) if ni.build_dir else None,
            )
            if ni.files
            else None
        )
        if first is None:
            first = image
        if role in station.nodes:
            station.nodes[role].image = image
    if not spec.nodes and spec.artifact_files:  # a spec written before topologies
        first = FlashImage(
            spec.artifact,
            {k: Path(v) for k, v in spec.artifact_files.items()},
            Path(spec.build_dir) if spec.build_dir else None,
        )
    return first
