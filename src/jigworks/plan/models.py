"""Plan v1 models: the public contract in ``jigworks.yaml``.

The models accept the whole v1 field reference so plans stay forward compatible; fields that this
version of Jigworks can't execute yet are reported by ``jigworks check`` (see ``check.py``), not
rejected by the schema.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Literal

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


class Defaults(StrictModel):
    toolchain: str | None = None
    manifest: str | None = None
    timeout: Duration = "10m"
    env: dict[str, str] = Field(default_factory=dict)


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
    # yocto (Phase 2b)
    kas: str | None = None
    machine: str | None = None
    image: str | None = None

    @model_validator(mode="after")
    def _targets_required(self) -> Build:
        if self.system in ("zephyr", "esp-idf") and not self.targets:
            raise ValueError(f"a {self.system} build needs at least one target")
        return self


# A selector constraint: exact value, set of values, revision comparison (">=B"), or presence.
SelectorValue = str | int | bool | list[str | int]


class NodeRequirement(StrictModel):
    """One entry of a multi-node ``requires`` list."""

    model_config = ConfigDict(extra="allow", strict=True)
    role: Ident


class Variant(StrictModel):
    provider: Provider
    target: str | None = None
    requires: dict[str, SelectorValue] | list[dict[str, SelectorValue]] | None = None
    seed: int | None = None
    sim_length: Duration | None = None
    machine: str | None = None
    impairments: list[dict[str, Any]] | None = None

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
    topologies: dict[str, Any] | None = None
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

    def build_by_id(self, build_id: str) -> Build | None:
        return next((b for b in self.builds if b.id == build_id), None)

    def test_by_id(self, test_id: str) -> Test | None:
        return next((t for t in self.tests if t.id == test_id), None)

    def event(self, name: str) -> Event:
        """The named event, or an implicit one: ``manual`` with no config runs everything."""
        if name in self.events:
            return self.events[name]
        if name in BUILTIN_EVENTS:
            return Event()
        raise KeyError(name)
