"""Helpers for runners that report a results tree (groups -> cases)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from jigworks.records.models import CaseRecord


def rollup(cases: list[CaseRecord]) -> str:
    """Status of a set of cases: failed > broken > passed > skipped."""
    statuses = {s for _, c in [leaf for cr in cases for leaf in cr.leaves()] if (s := c.status)}
    for s in ("failed", "broken", "passed"):
        if s in statuses:
            return s
    return "skipped"


def parse_junit(path: Path) -> list[CaseRecord]:
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    out = []
    for suite in suites:
        group = CaseRecord(name=suite.get("name") or path.stem)
        for tc in suite.iter("testcase"):
            name = tc.get("name") or "case"
            cls = tc.get("classname")
            if cls and cls != group.name:
                name = f"{cls}.{name}"
            status = "passed"
            message = None
            for tag, st in (("failure", "failed"), ("error", "failed"), ("skipped", "skipped")):
                el = tc.find(tag)
                if el is not None:
                    status = st
                    message = (el.get("message") or el.text or tag).strip()[:2000]
                    break
            group.children.append(
                CaseRecord(
                    name=name,
                    status=status,  # type: ignore[arg-type]
                    duration_ms=int(float(tc.get("time") or 0) * 1000),
                    message=message,
                )
            )
        out.append(group)
    return out
