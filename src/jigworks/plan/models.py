"""Plan v1 models: the public contract in ``jigworks.yaml``.

The models accept the whole v1 field reference so plans stay forward compatible; fields that this
version of Jigworks can't execute yet are reported by ``jigworks check`` (see ``check.py``), not
rejected by the schema.
"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from jigworks.util.quantity import parse_quantity
from jigworks.util.timefmt import parse_duration

SCHEMA_VERSION = "1"

Ident = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", max_length=64)]


def _check_duration(v: str | int) -> str | int:
    parse_duration(v)
    return v


def _check_quantity(v: str | int | float) -> str | int | float:
    parse_quantity(v)
    return v


Duration = Annotated[str | int, AfterValidator(_check_duration)]
QuantityValue = Annotated[str | int | float, AfterValidator(_check_quantity)]

Provider = Literal["lab", "qemu", "native_sim", "bsim", "renode"]
Runner = Literal["jigworks", "twister", "pytest", "command", "ptest", "oeqa"]
VariantKind = Literal["host", "emulated", "hardware"]

PROVIDER_KIND: dict[str, VariantKind] = {
    "native_sim": "host",
    "bsim": "host",
    "qemu": "emulated",
    "renode": "emulated",
    "lab": "hardware",
}

BUILTIN_EVENTS = ("push", "pr", "tag", "manual")


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=False)


class ContainerRuntime(StrictModel):
    """A container runtime (decision 0008): the job's processes run in this image, pinned by
    digest, through Docker or Podman (the first on PATH when ``engine`` isn't set)."""

    image: str
    engine: Literal["docker", "podman"] | None = None

    @property
    def digest(self) -> str | None:
        """``sha256:...``: a registry digest (``name@sha256:...``), or a local image's id
        (``sha256:...``, an image built here and never pushed), both content-addressed."""
        if self.image.startswith("sha256:"):
            return self.image
        return self.image.partition("@")[2] or None


# The kas image Yocto builds run in by default (decision 0011): kas 5.5, by digest.
KAS_IMAGE = (
    "ghcr.io/siemens/kas/kas:5.5"
    "@sha256:4b210b0be3c887875973c4f4c35470b4ecf3edd2346c9de1bdd33feae5b86e94"
)

# Where a job's processes run: on the host (the default) or in a container.
RuntimeSpec = Literal["host"] | ContainerRuntime


class ZephyrEnv(StrictModel):
    """Which Zephyr a build uses (decision 0010): the project's own west manifest, or a ref of
    Zephyr's repo (a tag, branch or commit), optionally narrowed to some of its projects."""

    manifest: str | None = None
    version: str | None = None
    projects: list[str] | None = None

    @model_validator(mode="after")
    def _one_source(self) -> ZephyrEnv:
        if (self.manifest is None) == (self.version is None):
            raise ValueError("zephyr: give either manifest (a path) or version (a ref)")
        if self.projects is not None and self.version is None:
            raise ValueError("zephyr.projects narrows a version; a manifest lists its own")
        return self

    def describe(self) -> str:
        if self.manifest is not None:
            return f"manifest {self.manifest}"
        extra = f" ({len(self.projects)} projects)" if self.projects else ""
        return f"{self.version}{extra}"


# ``zephyr: v4.5.0`` is short for ``zephyr: { version: v4.5.0 }``.
ZephyrSpec = str | ZephyrEnv


def zephyr_env(spec: ZephyrSpec | None) -> ZephyrEnv | None:
    if spec is None or isinstance(spec, ZephyrEnv):
        return spec
    return ZephyrEnv(version=spec)


class Defaults(StrictModel):
    toolchain: str | None = None
    manifest: str | None = None  # short for zephyr: { manifest: ... }
    zephyr: ZephyrSpec | None = None
    esp_idf: str | None = Field(default=None, alias="esp-idf")
    timeout: Duration = "10m"
    env: dict[str, str] = Field(default_factory=dict)
    runtime: RuntimeSpec = "host"

    @model_validator(mode="after")
    def _manifest_alias(self) -> Defaults:
        if self.manifest is not None:
            if self.zephyr is not None:
                raise ValueError("set defaults.zephyr or defaults.manifest, not both")
            self.zephyr = ZephyrEnv(manifest=self.manifest)
        return self


class Build(StrictModel):
    id: Ident
    system: Literal["zephyr", "esp-idf", "yocto"] = "zephyr"
    source: str = "."
    targets: list[str] = Field(default_factory=list)
    extra_args: list[str] = Field(default_factory=list)
    snippets: list[str] = Field(default_factory=list)
    # globs in the build dir; unset: the system's own (zephyr: zephyr.elf, .hex and .bin)
    artifacts: list[str] | None = None
    command: str | list[str] | None = None
    # yocto (decision 0011): the kas file (``a.yml:b.yml`` to combine), the machine (short for
    # ``targets: [machine]``; unset: the kas file's) and the image recipe (unset: the kas file's)
    kas: str | None = None
    machine: str | None = None
    image: str | None = None
    timeout: Duration | None = None  # default: defaults.timeout (yocto: 6h)
    runtime: RuntimeSpec | None = None  # default: defaults.runtime (yocto: the kas image)
    # the framework it builds against (decision 0010); default: defaults.zephyr / esp-idf
    zephyr: ZephyrSpec | None = None
    esp_idf: str | None = Field(default=None, alias="esp-idf")

    @model_validator(mode="after")
    def _targets_required(self) -> Build:
        if self.system == "yocto":
            if self.kas is None and self.command is None:
                raise ValueError("a yocto build needs a kas file (kas: kas/image.yml)")
            if not self.targets:
                if self.machine is None:
                    raise ValueError("a yocto build needs targets (machines) or a machine")
                self.targets = [self.machine]
            elif self.machine is not None and self.targets != [self.machine]:
                raise ValueError("set a yocto build's targets or its machine, not both")
        elif not self.targets:
            raise ValueError(f"a {self.system} build needs at least one target")
        return self


# A selector constraint: exact value, set of values, revision comparison (">=B"), or presence.
SelectorValue = str | int | bool | list[str | int]


class NodeRequirement(StrictModel):
    """One entry of a multi-node ``requires`` list."""

    model_config = ConfigDict(extra="allow", strict=True)
    role: Ident


def _check_percent(v: str | int | float) -> str | int | float:
    text = str(v).strip()
    num = text[:-1] if text.endswith("%") else text
    try:
        f = float(num)
    except ValueError:
        raise ValueError(f"{v!r} is not a percentage (e.g. '2%')") from None
    if not 0 <= f <= 100:
        raise ValueError(f"{v!r} is not between 0% and 100%")
    return v


Percent = Annotated[str | int | float, AfterValidator(_check_percent)]

MediumKind = Literal["ble", "ieee802154", "ethernet", "ip", "uart", "wifi", "cellular"]


class Impairment(StrictModel):
    """Network conditions on one link (``a-b`` between two roles) or every link (``*``)."""

    link: str = "*"
    delay: Duration | None = None
    jitter: Duration | None = None
    loss: Percent | None = None
    duplicate: Percent | None = None
    reorder: Percent | None = None
    rate: str | None = None  # e.g. 1mbit


class Medium(StrictModel):
    kind: MediumKind
    services: list[str] = Field(default_factory=list)
    impairments: list[Impairment] = Field(default_factory=list)


class TopologyNode(StrictModel):
    role: Ident
    build: Ident | None = None
    # Reserved for mixed topologies (Phase 3): `jigworks check` rejects it until then.
    provider: Provider | None = None


class Topology(StrictModel):
    """The nodes a test needs, by role, and the medium connecting them."""

    nodes: list[TopologyNode] = Field(min_length=1)
    medium: Medium | None = None

    @model_validator(mode="after")
    def _unique_roles(self) -> Topology:
        seen: set[str] = set()
        for n in self.nodes:
            if n.role in seen:
                raise ValueError(f"duplicate role {n.role!r}")
            seen.add(n.role)
        return self

    @property
    def roles(self) -> list[str]:
        return [n.role for n in self.nodes]

    def node(self, role: str) -> TopologyNode:
        return next(n for n in self.nodes if n.role == role)

    def link_roles(self, link: str) -> tuple[str, str] | None:
        """``a-b`` as two roles of this topology (roles may contain '-'), or None."""
        roles = set(self.roles)
        for i, ch in enumerate(link):
            if ch == "-" and link[:i] in roles and link[i + 1 :] in roles:
                return link[:i], link[i + 1 :]
        return None


IMPLICIT_TOPOLOGY = "dut"


class Variant(StrictModel):
    provider: Provider
    target: str | None = None
    requires: dict[str, SelectorValue] | list[dict[str, SelectorValue]] | None = None
    seed: int | None = None
    sim_length: Duration | None = None
    machine: str | None = None
    # Overrides the topology medium's impairments (e.g. a lossy nightly variant).
    impairments: list[Impairment] | None = None
    runtime: RuntimeSpec | None = None  # default: defaults.runtime

    @property
    def kind(self) -> VariantKind:
        return PROVIDER_KIND[self.provider]


class Limit(StrictModel):
    min: QuantityValue | None = None
    max: QuantityValue | None = None
    marginal_min: QuantityValue | None = None
    marginal_max: QuantityValue | None = None
    equals: str | int | float | bool | None = None
    regex: str | None = None

    @field_validator("regex")
    @classmethod
    def _regex_compiles(cls, v: str | None) -> str | None:
        if v is not None:
            re.compile(v)
        return v


class Test(StrictModel):
    id: Ident
    build: Ident | None = None
    runner: Runner = "jigworks"
    entry: str | None = None
    args: list[str] = Field(default_factory=list)
    packages: list[str] = Field(default_factory=list)
    topology: str | None = None
    variants: dict[Ident, Variant]
    needs: list[Ident] = Field(default_factory=list)
    targets: list[str] = Field(default_factory=list)
    timeout: Duration | None = None
    retries: int = Field(default=0, ge=0, le=10)
    owner: str | None = None
    severity: Literal["blocker", "critical", "normal", "minor", "trivial"] | None = None
    limits: dict[str, Limit] = Field(default_factory=dict)
    share_lease: bool = False

    @model_validator(mode="after")
    def _shape(self) -> Test:
        if not self.variants:
            raise ValueError("a test needs at least one variant")
        if self.runner == "jigworks" and not self.entry:
            raise ValueError("runner 'jigworks' needs 'entry' (path.py:name)")
        if self.runner == "jigworks" and self.entry and ":" not in self.entry:
            raise ValueError("entry must look like 'path/to/file.py:name'")
        if self.runner == "pytest" and not self.entry:
            raise ValueError("runner 'pytest' needs 'entry' (a file, directory or node id)")
        if self.runner == "command" and not self.args:
            raise ValueError("runner 'command' needs 'args' (the command to run)")
        return self


class Gate(StrictModel):
    id: Ident
    measurement: str | None = None
    # With a measurement: the test (or test:variant) whose phase measures it; without, a build's
    test: str | None = None
    tests: list[str] | None = None
    targets: list[str] = Field(default_factory=list)
    rule: str
    baseline: str | None = None

    @model_validator(mode="after")
    def _one_scope(self) -> Gate:
        if (self.measurement is None) == (self.tests is None):
            raise ValueError("a gate needs exactly one of 'measurement' or 'tests'")
        if self.measurement is not None and "." not in self.measurement:
            raise ValueError(
                "'measurement' must be 'phase.name', e.g. build.rom_bytes or idle.idle_current"
            )
        if self.test is not None and self.measurement is None:
            raise ValueError("'test' goes with 'measurement' (a 'tests' gate lists its tests)")
        return self


class Event(StrictModel):
    branches: list[str] | None = None
    tags: list[str] | None = None
    cron: str | None = None
    run: list[str] | None = None
    targets: list[str] | None = None
    fail_fast: bool = False


class Plan(StrictModel):
    schema_version: Literal["1"]
    name: Ident
    include: list[str] = Field(default_factory=list)
    defaults: Defaults = Field(default_factory=Defaults)
    builds: list[Build] = Field(default_factory=list)
    topologies: dict[Ident, Topology] = Field(default_factory=dict)
    tests: list[Test] = Field(default_factory=list)
    gates: list[Gate] = Field(default_factory=list)
    events: dict[Ident, Event] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _unique_ids(self) -> Plan:
        for kind, items in (("build", self.builds), ("test", self.tests), ("gate", self.gates)):
            seen: set[str] = set()
            for item in items:
                if item.id in seen:
                    raise ValueError(f"duplicate {kind} id {item.id!r}")
                seen.add(item.id)
        return self

    def build_runtime(self, build: Build) -> ContainerRuntime | None:
        """The build's container runtime, or None for the host. A Yocto build runs in the kas
        image unless it names its own runtime (``host``: kas installed here), whatever the
        plan's default (an image for Zephyr builds isn't one for bitbake; decision 0011)."""
        if build.system == "yocto" and build.command is None:
            rt = build.runtime if build.runtime is not None else ContainerRuntime(image=KAS_IMAGE)
        else:
            rt = build.runtime if build.runtime is not None else self.defaults.runtime
        return rt if isinstance(rt, ContainerRuntime) else None

    def build_timeout(self, build: Build) -> str | int:
        if build.timeout is not None:
            return build.timeout
        if build.system == "yocto" and "timeout" not in self.defaults.model_fields_set:
            return "6h"  # a first build takes hours; later ones minutes (decision 0011)
        return self.defaults.timeout

    def variant_runtime(self, variant: Variant) -> ContainerRuntime | None:
        """The variant's container runtime, or None for the host."""
        rt = variant.runtime if variant.runtime is not None else self.defaults.runtime
        return rt if isinstance(rt, ContainerRuntime) else None

    def build_by_id(self, build_id: str) -> Build | None:
        return next((b for b in self.builds if b.id == build_id), None)

    def test_by_id(self, test_id: str) -> Test | None:
        return next((t for t in self.tests if t.id == test_id), None)

    def topology_for(self, test: Test) -> tuple[str, Topology]:
        """The test's topology by name, or the implicit one-node ``dut`` topology with the
        test's ``build``. Raises KeyError for an unknown name (``jigworks check`` reports it)."""
        if test.topology:
            return test.topology, self.topologies[test.topology]
        return IMPLICIT_TOPOLOGY, Topology(nodes=[TopologyNode(role="dut", build=test.build)])

    def test_builds(self, test: Test) -> list[str]:
        """The builds a test's nodes run, in role order, without repeats."""
        if not test.topology or test.topology not in self.topologies:
            return [test.build] if test.build else []
        out: list[str] = []
        for n in self.topologies[test.topology].nodes:
            if n.build and n.build not in out:
                out.append(n.build)
        return out

    def event(self, name: str) -> Event:
        """The named event, or an implicit one: ``manual`` with no config runs everything."""
        if name in self.events:
            return self.events[name]
        if name in BUILTIN_EVENTS:
            return Event()
        raise KeyError(name)
