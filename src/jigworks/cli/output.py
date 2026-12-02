"""Versioned ``--json`` output envelopes and human printing helpers."""

from __future__ import annotations

import json
import sys
from typing import Any

from pydantic import BaseModel


def to_jsonable(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json", by_alias=True)
    if isinstance(obj, list | tuple):
        return [to_jsonable(o) for o in obj]
    if isinstance(obj, dict):
        return {k: to_jsonable(v) for k, v in obj.items()}
    return obj


def emit_json(command: str, data: Any, ok: bool = True, version: int = 1) -> None:
    envelope = {"schema": f"jigworks.cli.{command}/{version}", "ok": ok, "data": to_jsonable(data)}
    json.dump(envelope, sys.stdout, indent=2, default=str)
    sys.stdout.write("\n")


def err(msg: str) -> None:
    print(msg, file=sys.stderr)
