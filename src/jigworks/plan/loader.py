"""Load ``jigworks.yaml``: YAML lint, local includes, model validation, located diagnostics."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from jigworks.plan.models import Plan
from jigworks.util.yamlio import LoadedYaml, YamlError, load_yaml

PLAN_FILENAME = "jigworks.yaml"
_LIST_SECTIONS = ("builds", "tests", "gates")
_MAP_SECTIONS = ("events", "topologies")


class Diagnostic(BaseModel):
    severity: Literal["error", "warning"]
    code: str
    message: str
    file: str | None = None
    line: int | None = None
    subject: str | None = None  # e.g. "test:variant" when the problem is about one variant

    def __str__(self) -> str:
        where = ""
        if self.file:
            where = f"{self.file}:{self.line}: " if self.line else f"{self.file}: "
        return f"{where}{self.severity}: {self.message} [{self.code}]"


@dataclass
class LoadedPlan:
    path: Path
    plan: Plan | None
    raw: dict[str, Any]
    sources: list[LoadedYaml]
    plan_hash: str
    diagnostics: list[Diagnostic] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.plan is not None and not any(d.severity == "error" for d in self.diagnostics)

    @property
    def root(self) -> Path:
        return self.path.parent

    def line_of(self, *loc: str | int) -> int | None:
        return self.sources[0].line_for(tuple(loc)) if self.sources else None

    def diag(self, severity: str, code: str, message: str, *loc: str | int) -> Diagnostic:
        d = Diagnostic(
            severity=severity,  # type: ignore[arg-type]
            code=code,
            message=message,
            file=str(self.path),
            line=self.line_of(*loc) if loc else None,
        )
        self.diagnostics.append(d)
        return d


def find_plan(start: Path) -> Path:
    """``start`` itself if it is a file, else ``start/jigworks.yaml``."""
    return start if start.is_file() else start / PLAN_FILENAME


def _merge_include(raw: dict[str, Any], frag: dict[str, Any]) -> None:
    for key, value in frag.items():
        if key in _LIST_SECTIONS:
            raw.setdefault(key, [])
            raw[key] = list(value or []) + list(raw[key] or [])
        elif key in _MAP_SECTIONS:
            merged = dict(value or {})
            merged.update(raw.get(key) or {})
            raw[key] = merged
        elif key == "defaults":
            merged = dict(value or {})
            merged.update(raw.get("defaults") or {})
            raw["defaults"] = merged
        else:
            raise ValueError(f"key {key!r} is not allowed in an included fragment")


def load_plan(path: Path) -> LoadedPlan:
    path = find_plan(path)
    if not path.exists():
        lp = LoadedPlan(path, None, {}, [], "")
        lp.diag("error", "plan_missing", f"no plan at {path}; run 'jigworks init' to create one")
        return lp

    digest = hashlib.sha256(path.read_bytes())
    lp = LoadedPlan(path, None, {}, [], "")
    try:
        main = load_yaml(path)
    except YamlError as e:
        lp.diagnostics.append(
            Diagnostic(severity="error", code="yaml", message=e.message, file=e.file, line=e.line)
        )
        return lp
    lp.sources.append(main)
    for e in main.lint:
        lp.diagnostics.append(
            Diagnostic(
                severity="error", code="yaml_lint", message=e.message, file=e.file, line=e.line
            )
        )
    if not isinstance(main.data, dict):
        lp.diag("error", "plan_shape", "the plan must be a mapping at the top level")
        return lp
    raw: dict[str, Any] = dict(main.data)

    for i, inc in enumerate(raw.get("include") or []):
        if not isinstance(inc, str):
            lp.diag("error", "include", "include entries must be paths", "include", i)
            continue
        if inc.startswith(("git+", "http://", "https://")) or "@" in inc:
            lp.diag(
                "error",
                "unsupported",
                f"include {inc!r}: git refs are not supported yet; use a local path",
                "include",
                i,
            )
            continue
        inc_path = (path.parent / inc).resolve()
        try:
            frag = load_yaml(inc_path)
        except (YamlError, OSError) as e:
            lp.diag("error", "include", f"include {inc!r}: {e}", "include", i)
            continue
        lp.sources.append(frag)
        digest.update(inc_path.read_bytes())
        for e in frag.lint:
            lp.diagnostics.append(
                Diagnostic(
                    severity="error", code="yaml_lint", message=e.message, file=e.file, line=e.line
                )
            )
        try:
            _merge_include(raw, frag.data or {})
        except ValueError as e:
            lp.diag("error", "include", f"include {inc!r}: {e}", "include", i)

    lp.raw = raw
    lp.plan_hash = "sha256:" + digest.hexdigest()
    try:
        lp.plan = Plan.model_validate(raw)
    except ValidationError as err:
        for e in err.errors():
            loc = tuple(p for p in e["loc"] if isinstance(p, int) or "[" not in str(p))
            lp.diagnostics.append(
                Diagnostic(
                    severity="error",
                    code="schema",
                    message=f"{'.'.join(str(p) for p in loc) or '(top level)'}: {_msg(e)}",
                    file=str(path),
                    line=main.line_for(loc),
                )
            )
    return lp


def _msg(e: Any) -> str:
    msg = str(e["msg"])
    if e["type"] == "string_type" and isinstance(e.get("input"), int | float):
        return f'{msg}; quote numeric-looking values, e.g. "{e["input"]}"'
    if e["type"] == "literal_error" and e["loc"] == ("schema_version",):
        return f'{msg}; use schema_version: "1" (quoted)'
    return msg.removeprefix("Value error, ")
