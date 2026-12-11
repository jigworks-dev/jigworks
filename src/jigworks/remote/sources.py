"""A plan's source as a build agent gets it (decision 0011, section 4): the coordinator packs the
plan's directory into a tarball, named by its hash, and sends it once; the agent unpacks it.

In a git checkout the tarball holds the files git knows or would add (tracked, and untracked
but not ignored), so local edits go too and build output doesn't; elsewhere every file but
``.git``. It is deterministic (sorted, no times or owners), so the same source has the same hash
and an agent that has it isn't sent it again.
"""

from __future__ import annotations

import hashlib
import io
import subprocess
import tarfile
from pathlib import Path

MAX_BYTES = 200 * 1024 * 1024  # a plan dir, not a workspace: Yocto's layers come through kas
SKIP = {".git", "__pycache__", ".venv", "node_modules"}


class SourceTooLarge(Exception):
    pass


def _files(root: Path) -> list[Path]:
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-co", "--exclude-standard", "-z", "."],
            capture_output=True,
            check=True,
            timeout=60,
        ).stdout
        rels = [r for r in out.decode().split("\0") if r]
        return sorted(root / r for r in rels if (root / r).is_file())
    except (OSError, subprocess.SubprocessError):
        pass
    return sorted(
        p
        for p in root.rglob("*")
        if p.is_file() and not any(part in SKIP for part in p.relative_to(root).parts)
    )


def pack(root: Path) -> tuple[bytes, str]:
    """(tar.gz bytes, sha256 hex) of the plan directory ``root``."""
    buf = io.BytesIO()
    total = 0
    # gzip without a timestamp, so the bytes depend on the files only
    import gzip

    with (
        gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
        tarfile.open(fileobj=gz, mode="w") as tar,
    ):
        for p in _files(root):
            rel = p.relative_to(root).as_posix()
            data = p.read_bytes()
            total += len(data)
            if total > MAX_BYTES:
                raise SourceTooLarge(
                    f"{root} holds more than {MAX_BYTES // 2**20} MB: too much to send a build agent"
                )
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            info.mode = 0o755 if p.stat().st_mode & 0o111 else 0o644
            tar.addfile(info, io.BytesIO(data))
    blob = buf.getvalue()
    return blob, hashlib.sha256(blob).hexdigest()


def unpack(tarball: Path, dest: Path) -> Path:
    """Unpack a source tarball into ``dest`` (once: kept by its hash) and return it."""
    if (dest / ".complete").exists():
        return dest
    import shutil

    tmp = dest.with_name(dest.name + ".tmp")
    for stale in (tmp, dest):  # an unpack cut short
        if stale.exists():
            shutil.rmtree(stale)
    tmp.mkdir(parents=True)
    with tarfile.open(tarball, "r:gz") as tar:
        tar.extractall(tmp, filter="data")  # no absolute paths, links out or devices
    (tmp / ".complete").touch()
    tmp.rename(dest)
    return dest
