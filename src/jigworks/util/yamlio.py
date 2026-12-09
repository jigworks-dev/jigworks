"""Strict YAML 1.2 loading for plans and inventory.

* Parsed with ruamel.yaml's safe loader in YAML 1.2 mode (never a 1.1 loader).
* Anchors and aliases are rejected.
* Unquoted ``yes``/``no``/``on``/``off`` (and ``y``/``n``) are rejected: YAML 1.2 reads them as
  strings while many tools still read them as booleans.
* Every node's source position is recorded so validation errors can point at a line.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ruamel.yaml import YAML
from ruamel.yaml.error import MarkedYAMLError
from ruamel.yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

AMBIGUOUS_SCALARS = {"yes", "no", "on", "off", "y", "n"}

Loc = tuple[str | int, ...]


class YamlError(Exception):
    """A YAML problem with a source position."""

    def __init__(self, message: str, file: str | None = None, line: int | None = None):
        self.message = message
        self.file = file
        self.line = line
        where = f"{file}:{line}: " if file and line else (f"{file}: " if file else "")
        super().__init__(f"{where}{message}")


@dataclass
class LoadedYaml:
    """Parsed data plus a map from data path to 1-based source line."""

    data: Any
    file: str
    lines: dict[Loc, int] = field(default_factory=dict)
    lint: list[YamlError] = field(default_factory=list)

    def line_for(self, loc: Loc) -> int | None:
        """Best line for ``loc``: the deepest prefix of ``loc`` that has a position."""
        for n in range(len(loc), -1, -1):
            if loc[:n] in self.lines:
                return self.lines[loc[:n]]
        return None


class _KeyNotScalar(Exception):
    def __init__(self, node: Node):
        self.node = node


def _walk(node: Node, loc: Loc, seen: set[int]) -> Iterator[tuple[Loc, Node]]:
    yield loc, node
    if id(node) in seen:
        return
    seen.add(id(node))
    if isinstance(node, MappingNode):
        for key, value in node.value:
            if not isinstance(key, ScalarNode):
                # e.g. `hw: {{ provider: lab }}`: valid YAML (a mapping as a key), never meant
                raise _KeyNotScalar(key)
            yield from _walk(value, (*loc, key.value), seen)
    elif isinstance(node, SequenceNode):
        for i, item in enumerate(node.value):
            yield from _walk(item, (*loc, i), seen)


def _anchor_name(node: Node) -> str | None:
    anchor = getattr(node, "anchor", None)
    if anchor is None:
        return None
    return getattr(anchor, "value", anchor) or None


def load_yaml(source: str | Path, *, name: str | None = None) -> LoadedYaml:
    """Load YAML from a path or text, with lint findings in ``.lint`` (not raised)."""
    if isinstance(source, Path):
        text = source.read_text()
        file = name or str(source)
    else:
        text = source
        file = name or "<string>"

    yaml = YAML(typ="safe", pure=True)
    yaml.version = (1, 2)
    try:
        root = yaml.compose(text)
    except MarkedYAMLError as e:
        line = e.problem_mark.line + 1 if e.problem_mark else None
        raise YamlError(str(e.problem or e), file, line) from e

    loaded = LoadedYaml(data=None, file=file)
    if root is None:
        loaded.data = {}
        return loaded

    seen: set[int] = set()
    anchors_reported: set[int] = set()
    try:
        walked = list(_walk(root, (), seen))
    except _KeyNotScalar as e:
        raise YamlError(
            "a key must be a plain value, not a mapping or a list (doubled braces, `{{ }}`?)",
            file,
            e.node.start_mark.line + 1,
        ) from None
    for loc, node in walked:
        loaded.lines.setdefault(loc, node.start_mark.line + 1)
        if _anchor_name(node) and id(node) not in anchors_reported:
            anchors_reported.add(id(node))
            loaded.lint.append(
                YamlError(
                    "anchors and aliases are not allowed; repeat the value instead",
                    file,
                    node.start_mark.line + 1,
                )
            )
        if (
            isinstance(node, ScalarNode)
            and node.style is None
            and isinstance(node.value, str)
            and node.value.lower() in AMBIGUOUS_SCALARS
        ):
            loaded.lint.append(
                YamlError(
                    f'ambiguous scalar {node.value!r}: quote it ("{node.value}") or use true/false',
                    file,
                    node.start_mark.line + 1,
                )
            )

    yaml2 = YAML(typ="safe", pure=True)
    yaml2.version = (1, 2)
    loaded.data = yaml2.load(text)
    if loaded.data is None:
        loaded.data = {}
    return loaded
