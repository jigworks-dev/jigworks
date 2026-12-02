"""Content-addressed artifact store: ``artifacts/sha256/<ab>/<hash>``.

A build's *artifact* is the hash of its manifest (relative path -> file hash), so one id covers
every file the build produced. The manifest and any metadata are stored as JSON blobs too.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from jigworks.util.fs import atomic_write_bytes, sha256_file


class ArtifactStore:
    def __init__(self, root: Path):
        self.root = root

    def path(self, digest: str) -> Path:
        h = digest.removeprefix("sha256:")
        return self.root / "sha256" / h[:2] / h

    def put_file(self, src: Path) -> str:
        h = sha256_file(src)
        dst = self.path(h)
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_suffix(".tmp")
            shutil.copyfile(src, tmp)
            tmp.replace(dst)
            dst.chmod(0o444)
        return f"sha256:{h}"

    def put_json(self, obj: Any) -> str:
        import hashlib

        data = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
        h = hashlib.sha256(data).hexdigest()
        dst = self.path(h)
        if not dst.exists():
            atomic_write_bytes(dst, data)
        return f"sha256:{h}"

    def get_json(self, digest: str) -> Any:
        return json.loads(self.path(digest).read_text())

    def put_build(
        self, files: dict[str, Path], meta: dict[str, Any] | None = None
    ) -> tuple[str, dict[str, str]]:
        """Store every file; return (artifact id, manifest)."""
        manifest = {rel: self.put_file(p) for rel, p in sorted(files.items())}
        artifact = self.put_json(
            {"kind": "jigworks.artifact/1", "files": manifest, "meta": meta or {}}
        )
        return artifact, manifest

    def manifest(self, artifact: str) -> dict[str, Any]:
        return self.get_json(artifact)

    def file(self, artifact: str, relpath: str) -> Path:
        files = self.manifest(artifact)["files"]
        if relpath in files:
            return self.path(files[relpath])
        for rel, h in files.items():
            if rel.endswith("/" + relpath) or Path(rel).name == relpath:
                return self.path(h)
        raise KeyError(f"artifact {artifact[:19]} has no file {relpath!r}")

    def find_suffix(self, artifact: str, *suffixes: str) -> Path | None:
        files = self.manifest(artifact)["files"]
        for suffix in suffixes:
            for rel, h in files.items():
                if rel.endswith(suffix):
                    return self.path(h)
        return None

    def materialize(self, artifact: str, dest: Path) -> dict[str, Path]:
        """Lay the artifact's files out under ``dest`` with their original names.

        Stored blobs are named by hash, without extensions, and tools such as nrfutil pick the
        file format from the extension. Hard links (or copies across filesystems) keep the store
        untouched: tools that write scratch files next to an image write them in ``dest``.
        """
        import os

        out: dict[str, Path] = {}
        for rel, digest in self.manifest(artifact)["files"].items():
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                try:
                    os.link(self.path(digest), target)
                except OSError:
                    shutil.copyfile(self.path(digest), target)
            out[rel] = target
        return out
