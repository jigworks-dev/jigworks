"""Lab inventory: ``lab/stations.yaml`` (and any other ``*.yaml`` in the inventory directory)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationError,
    field_validator,
    model_validator,
)

from jigworks.plan.selectors import Selector
from jigworks.util.yamlio import LoadedYaml, YamlError, load_yaml

SCHEMA_VERSION = "1"


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _labels(v: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, val in (v or {}).items():
        if isinstance(val, bool):
            out[k] = "true" if val else "false"
        else:
            out[k] = str(val)
    return out


class DriverConfig(_Model):
    """A driver name plus its settings, e.g. ``{driver: west, runner: nrfutil}``."""

    model_config = ConfigDict(extra="allow")
    driver: str

    @property
    def settings(self) -> dict[str, Any]:
        return dict(self.model_extra or {})


class Canary(_Model):
    image: str
    expect: str
    timeout: str | int = "30s"


class Device(_Model):
    role: str = "dut"
    target: str
    serial: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    flash: DriverConfig | None = None
    console: DriverConfig | None = None
    power: DriverConfig | None = None
    gpio: DriverConfig | None = None
    # Let images write debug-lock / option-byte / eFuse settings (station/guard.py). Only for
    # boards the lab is willing to lose.
    allow_protection_writes: bool = False

    @field_validator("labels", mode="before")
    @classmethod
    def _norm_labels(cls, v: dict[str, Any]) -> dict[str, str]:
        return _labels(v)


def device_chip(device: Device) -> str | None:
    """The device's chip: its ``chip`` label, else the esptool flash driver's ``chip`` setting."""
    if "chip" in device.labels:
        return device.labels["chip"]
    if device.flash is not None and device.flash.driver == "esptool":
        chip = device.flash.settings.get("chip")
        if chip and chip != "auto":
            return str(chip)
    return None


class Instrument(_Model):
    model_config = ConfigDict(extra="allow")
    id: str
    kind: str
    driver: str
    wired_to: str | None = None


class AgentRef(_Model):
    """The ``jigworks agent`` that serves a file's stations (written by the coordinator when an
    agent registers, under ``<home>/agents/``)."""

    name: str
    url: str
    key: str  # the agent's key; ``env:NAME`` reads it from the environment

    def resolved_key(self) -> str:
        import os

        if self.key.startswith("env:"):
            return os.environ.get(self.key[4:], "")
        return self.key


class Station(_Model):
    id: str
    host: str | None = None
    labels: dict[str, str] = Field(default_factory=dict)
    canary: Canary | None = None
    devices: list[Device]
    instruments: list[Instrument] = Field(default_factory=list)
    lab: str = ""  # filled from the file's ``lab``
    _source: Path | None = PrivateAttr(default=None)
    _agent: AgentRef | None = PrivateAttr(default=None)

    @property
    def agent(self) -> AgentRef | None:
        """The remote agent serving this station, or None for a station on this host."""
        return self._agent

    @property
    def source_dir(self) -> Path:
        """Directory of the inventory file that declared this station (canary paths are relative)."""
        return self._source.parent if self._source else Path.cwd()

    @field_validator("labels", mode="before")
    @classmethod
    def _norm_labels(cls, v: dict[str, Any]) -> dict[str, str]:
        return _labels(v)

    @model_validator(mode="after")
    def _roles_unique(self) -> Station:
        roles = [d.role for d in self.devices]
        if len(set(roles)) != len(roles):
            raise ValueError(f"station {self.id}: duplicate device roles {roles}")
        if not self.devices:
            raise ValueError(f"station {self.id}: needs at least one device")
        return self

    @property
    def qualified_id(self) -> str:
        return f"{self.lab}/{self.id}" if self.lab else self.id

    def device(self, role: str = "dut") -> Device:
        for d in self.devices:
            if d.role == role:
                return d
        if role == "dut" and len(self.devices) == 1:
            return self.devices[0]
        raise KeyError(f"station {self.id} has no device with role {role!r}")

    def device_labels(self, device: Device) -> dict[str, str]:
        """Labels used for matching: the device's labels merged over the station's."""
        labels = {**self.labels, **device.labels}
        labels.setdefault("target", device.target)
        chip = device_chip(device)
        if chip:
            labels.setdefault("chip", chip)  # ESP-IDF builds target a chip (Phase 2b D25)
        if device.gpio is not None:
            labels.setdefault("gpio", "true")  # `requires: { gpio: true }`
        for inst in self.instruments:
            if inst.wired_to in (None, device.role):
                labels.setdefault(inst.kind, inst.id)
        return labels

    def runs(self, device: Device, target: str) -> bool:
        """Whether ``device`` can run a build for ``target``: a Zephyr board target that matches
        the device's, or a chip (an ESP-IDF build's target) equal to the device's ``chip``."""
        from jigworks.plan.selectors import target_matches

        return target_matches(target, device.target) or (
            "/" not in target and self.device_labels(device).get("chip") == target
        )

    def matching_device(self, selector: Selector) -> Device | None:
        for d in self.devices:
            if selector.matches(self.device_labels(d)):
                return d
        return None


class InventoryFile(_Model):
    schema_version: Literal["1"] = "1"
    lab: str
    agent: AgentRef | None = None
    stations: list[Station] = Field(default_factory=list)


class InventoryError(Exception):
    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("\n".join(errors))


class Inventory(BaseModel):
    stations: list[Station] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)

    def get(self, station_id: str) -> Station:
        for s in self.stations:
            if station_id in (s.id, s.qualified_id):
                return s
        raise KeyError(f"no station {station_id!r} in inventory")

    @classmethod
    def load_many(cls, paths: list[Path]) -> Inventory:
        inv = cls()
        for p in paths:
            part = cls.load(p)
            inv.stations += part.stations
            inv.sources += part.sources
        return inv

    @classmethod
    def load(cls, path: Path) -> Inventory:
        files = (
            sorted(path.glob("*.yaml")) + sorted(path.glob("*.yml")) if path.is_dir() else [path]
        )
        if not files:
            raise InventoryError([f"{path}: no inventory files (*.yaml)"])
        inv = cls()
        errors: list[str] = []
        for f in files:
            try:
                loaded = load_yaml(f)
            except YamlError as e:
                errors.append(str(e))
                continue
            errors.extend(str(e) for e in loaded.lint)
            try:
                parsed = InventoryFile.model_validate(loaded.data)
            except ValidationError as e:
                errors.extend(format_validation_error(e, loaded))
                continue
            for s in parsed.stations:
                s.lab = parsed.lab
                s._source = f
                s._agent = parsed.agent
                inv.stations.append(s)
            inv.sources.append(str(f))
        ids = [s.qualified_id for s in inv.stations]
        dupes = {i for i in ids if ids.count(i) > 1}
        errors.extend(f"duplicate station id {d!r}" for d in sorted(dupes))
        if errors:
            raise InventoryError(errors)
        return inv


def format_validation_error(err: ValidationError, loaded: LoadedYaml) -> list[str]:
    out = []
    for e in err.errors():
        loc = tuple(e["loc"])
        line = loaded.line_for(loc)
        path = ".".join(str(p) for p in loc) or "(top level)"
        where = f"{loaded.file}:{line}" if line else loaded.file
        out.append(f"{where}: {path}: {e['msg']}")
    return out
