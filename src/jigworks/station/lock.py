"""One owner per station: an OS file lock per station (``flock``)."""

from __future__ import annotations

import fcntl
import os
from pathlib import Path


class StationBusy(Exception):
    pass


class StationLock:
    def __init__(self, locks_dir: Path, station_id: str):
        self.path = locks_dir / f"{station_id.replace('/', '__')}.lock"
        self._fd: int | None = None

    def acquire(self) -> StationLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = os.read(fd, 64).decode(errors="replace").strip() or "another process"
            os.close(fd)
            raise StationBusy(f"station lock {self.path.name} is held by {holder}") from None
        os.ftruncate(fd, 0)
        os.write(fd, f"pid {os.getpid()}".encode())
        self._fd = fd
        return self

    def release(self) -> None:
        if self._fd is not None:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
            os.close(self._fd)
            self._fd = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def __enter__(self) -> StationLock:
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()
