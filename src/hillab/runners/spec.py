"""``AttemptSpec``: everything a test attempt needs, passed from the scheduler to the test process."""

from __future__ import annotations

from typing import Any, TypeVar

from pydantic import BaseModel, Field

M = TypeVar("M", bound=BaseModel)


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
    # The first node's ``qemu_command`` (``nodes`` has it). Still written for workers older
    # than the providers' registry (decision 0031), which read it here; read it from the node.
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
    params: dict[str, Any] = Field(default_factory=dict)  # the test's, the variant's over them
    # The runner's settings, the test's ``with:`` (decision 0030): checked against the runner's
    # Settings model where the run was planned, defaults filled in, as JSON values. A runner
    # reads them with ``settings_as(self.Settings)``.
    settings: dict[str, Any] = Field(default_factory=dict)
    # The provider's settings, the variant's ``with:`` (decision 0031), checked against its
    # Settings model where the run was planned, defaults filled in, as JSON values. The
    # provider gets them as its model in ``Opening.settings``.
    provider_settings: dict[str, Any] = Field(default_factory=dict)
    # bsim's ``sim_length`` in seconds, now in ``provider_settings``. Still written for workers
    # older than the providers' registry, and read when a spec without provider settings comes
    # from a coordinator older than it.
    sim_length_s: float | None = None
    # A container runtime (decision 0008): the simulated nodes run in one container of this
    # image, through this engine (None: the host).
    runtime_image: str | None = None
    # the system of the build the test runs (zephyr, yocto, ...): a sandboxed worker's image
    # for a test with no runtime of its own is its sandbox.images entry for it
    build_system: str | None = None
    runtime_engine: str | None = None
    work_dir: str | None = None
    # lease reuse (D33, decision 0012 section 7): the board already holds this image, written
    # for the run's previous job on this lease, which passed; boot it without writing
    reuse_image: bool = False
    # The station proxy (decision 0015, section 3): the attempt reaches its stations through
    # the daemon at this URL with its attempt token (HILLAB_ATTEMPT_TOKEN), never an agent's
    # key. station id -> {"station": the Station, dumped; "agent": its agent's name;
    # "lab_labels": the config's labels for its lab}.
    station_proxy: str | None = None
    station_defs: dict[str, dict[str, Any]] = Field(default_factory=dict)

    def settings_as(self, model: type[M]) -> M:
        """The runner's settings as its ``Settings`` model."""
        from hillab.plan.extension_settings import load

        return load(model, self.settings)


def node_images(spec: AttemptSpec, station: Any) -> Any:
    """Set ``node.image`` on each of ``station``'s nodes from ``spec.nodes`` and return the
    first role's image (``t.artifact``), or None without a build."""
    from pathlib import Path

    from hillab.station.drivers.base import FlashImage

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
