"""Driver registry: inventory ``{driver: name, ...}`` -> driver instance."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from jigworks.station.drivers.base import ActionLog, Console, DriverError, Exec, default_exec
from jigworks.station.inventory import Device, DriverConfig, Instrument, Station


def _settings(cfg: DriverConfig, device: Device) -> dict[str, Any]:
    s = dict(cfg.settings)
    if device.serial and "serial" not in s:
        s["serial"] = device.serial
    return s


def make_power(
    cfg: DriverConfig | None, device: Device, actions: ActionLog, exec_: Exec = default_exec
) -> Any:
    from jigworks.station.drivers.none import NonePower

    if cfg is None or cfg.driver == "none":
        return NonePower(actions=actions)
    s = _settings(cfg, device)
    s.pop("serial", None)
    if cfg.driver == "uhubctl":
        from jigworks.station.drivers.uhubctl import UhubctlPower

        return UhubctlPower(actions=actions, exec_=exec_, **s)
    if cfg.driver == "fake":
        from jigworks.station.drivers.fake import FakePower

        return FakePower(actions=actions, **s)
    raise DriverError(f"unknown power driver {cfg.driver!r}", code="unknown_driver")


def make_flash(
    cfg: DriverConfig | None, device: Device, actions: ActionLog, exec_: Exec = default_exec
) -> Any:
    from jigworks.station.drivers.none import NoneFlash

    if cfg is None or cfg.driver == "none":
        return NoneFlash(actions=actions)
    s = _settings(cfg, device)
    if cfg.driver == "west":
        from jigworks.station.drivers.west import WestFlash

        return WestFlash(actions=actions, exec_=exec_, **s)
    if cfg.driver == "esptool":
        from jigworks.station.drivers.esptool import EsptoolFlash

        s.pop("serial", None)
        return EsptoolFlash(actions=actions, exec_=exec_, **s)
    if cfg.driver == "fastboot":
        from jigworks.station.drivers.fastboot import FastbootFlash

        s.pop("serial", None)
        return FastbootFlash(actions=actions, exec_=exec_, **s)
    if cfg.driver == "recovery":
        from jigworks.station.drivers.recovery import RecoveryFlash

        s.pop("serial", None)
        return RecoveryFlash(actions=actions, exec_=exec_, **s)
    if cfg.driver == "pyocd":
        from jigworks.station.drivers.pyocd import PyocdFlash

        return PyocdFlash(actions=actions, exec_=exec_, **s)
    if cfg.driver == "fake":
        from jigworks.station.drivers.fake import FakeFlash

        s.pop("serial", None)
        return FakeFlash(actions=actions, **s)
    raise DriverError(f"unknown flash driver {cfg.driver!r}", code="unknown_driver")


def flash_files(driver: str | None, files: dict[str, Any]) -> dict[str, Any]:
    """The image files a flash driver reads: what a remote station's agent needs uploaded.
    Linux boards' artifacts carry kernels, device trees and FIT images their driver never
    reads (the FRDM's: ~115 MB, of which the disk image and its .bmap are ~29 MB). Other
    drivers get every file."""
    if driver == "recovery":
        from jigworks.station.drivers.recovery import DISK_SUFFIXES as disks

        wanted = (*disks, ".wic.bmap")
        return {k: v for k, v in files.items() if str(k).endswith(wanted)}
    if driver == "fastboot":
        from jigworks.station.drivers.fastboot import BOOTLOADER_NAMES, DISK_SUFFIXES

        return {
            k: v
            for k, v in files.items()
            if str(k).endswith(DISK_SUFFIXES) or Path(str(k)).name.startswith(BOOTLOADER_NAMES)
        }
    return files


def make_gpio(cfg: DriverConfig | None, device: Device, actions: ActionLog) -> Any:
    if cfg is None or cfg.driver == "none":
        return None
    s = _settings(cfg, device)
    s.pop("serial", None)
    if cfg.driver == "gpiod":
        from jigworks.station.drivers.gpio import GpiodGpio

        return GpiodGpio(actions=actions, **s)
    if cfg.driver == "fake":
        from jigworks.station.drivers.gpio import FakeGpio

        return FakeGpio(actions=actions, **s)
    raise DriverError(f"unknown gpio driver {cfg.driver!r}", code="unknown_driver")


def make_meter(inst: Instrument, actions: ActionLog) -> Any:
    s = dict(inst.model_extra or {})
    if inst.driver == "ppk2":
        from jigworks.station.drivers.meter import Ppk2Meter

        return Ppk2Meter(actions=actions, **s)
    if inst.driver == "ina219":
        from jigworks.station.drivers.meter import Ina219Meter

        return Ina219Meter(actions=actions, **s)
    if inst.driver == "fake":
        from jigworks.station.drivers.meter import FakeMeter

        return FakeMeter(actions=actions, **s)
    raise DriverError(f"unknown meter driver {inst.driver!r}", code="unknown_driver")


def meter_role(station: Station, inst: Instrument) -> str:
    """The role of the device a meter measures: ``wired_to``, else the dut (or only device)."""
    return inst.wired_to or station.device().role


def make_console(
    cfg: DriverConfig | None, device: Device, actions: ActionLog, log_path: Path | None
) -> Console | None:
    if cfg is None or cfg.driver == "none":
        return None
    s = _settings(cfg, device)
    s.pop("serial", None)
    if cfg.driver == "serial":
        from jigworks.station.drivers.serial import SerialConsole

        if "port" not in s:
            raise DriverError("serial console needs 'port'", code="bad_config")
        return SerialConsole(log_path=log_path, actions=actions, **s)
    if cfg.driver == "fake":
        from jigworks.station.drivers.fake import FakeConsole

        return FakeConsole(log_path=log_path, actions=actions, **s)
    raise DriverError(f"unknown console driver {cfg.driver!r}", code="unknown_driver")


# driver name -> (module, class) of the drivers that declare requirements (decision 0009)
_REQUIRES = {
    ("flash", "west"): ("west", "WestFlash"),
    ("flash", "esptool"): ("esptool", "EsptoolFlash"),
    ("flash", "pyocd"): ("pyocd", "PyocdFlash"),
    ("flash", "fastboot"): ("fastboot", "FastbootFlash"),
    ("flash", "recovery"): ("recovery", "RecoveryFlash"),
    ("console", "serial"): ("serial", "SerialConsole"),
    ("power", "uhubctl"): ("uhubctl", "UhubctlPower"),
    ("gpio", "gpiod"): ("gpio", "GpiodGpio"),
    ("meter", "ppk2"): ("meter", "Ppk2Meter"),
    ("meter", "ina219"): ("meter", "Ina219Meter"),
}


def station_requirements(station: Station) -> list[Any]:
    """What the station's drivers need from its host, from its configuration alone: nothing is
    opened (decision 0009)."""
    import importlib

    def of(kind: str, driver: str | None, settings: dict[str, Any]) -> list[Any]:
        where = _REQUIRES.get((kind, driver or ""))
        if where is None:
            return []
        cls = getattr(importlib.import_module(f"jigworks.station.drivers.{where[0]}"), where[1])
        return cls.requires(settings)

    out: list[Any] = []
    for d in station.devices:
        for kind in ("flash", "console", "power", "gpio"):
            cfg = getattr(d, kind)
            if cfg is not None:
                out += of(kind, cfg.driver, dict(cfg.settings))
    for inst in station.instruments:
        out += of("meter", inst.driver, dict(inst.model_extra or {}))
    return list(dict.fromkeys(out))  # Requirement is frozen: duplicates go
