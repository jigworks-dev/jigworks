"""``none`` drivers: for stations without power control or with a fixed image."""

from __future__ import annotations

from jigworks.station.drivers.base import ActionLog, FlashImage, NotSupported


class NonePower:
    name = "none"

    def __init__(self, actions: ActionLog | None = None, **_: object):
        self.actions = actions or ActionLog()

    def on(self) -> None:
        with self.actions.track(self.name, "on", "no power control"):
            pass

    def off(self) -> None:
        with self.actions.track(self.name, "off", "no power control"):
            pass

    def cycle(self) -> None:
        with self.actions.track(self.name, "cycle", "no power control"):
            pass

    def self_check(self) -> list[tuple[bool, str]]:
        return [(True, "no power control (power: none)")]


class NoneFlash:
    name = "none"

    def __init__(self, actions: ActionLog | None = None, **_: object):
        self.actions = actions or ActionLog()

    def flash(self, image: FlashImage) -> None:
        raise NotSupported("this station has no flash driver")

    def erase(self) -> None:
        raise NotSupported("this station has no flash driver")

    def reset(self) -> None:
        raise NotSupported("this station has no flash driver")

    def device_id(self) -> str | None:
        return None

    def self_check(self) -> list[tuple[bool, str]]:
        return [(True, "no flash driver")]
