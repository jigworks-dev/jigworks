"""What a run comes down to, shared by the HTML report, PR comments and chat messages.

* **Categories:** non-passing jobs grouped by diagnosis code (a job with two codes is in both),
  so "12 failures" reads as "9 console_silent on one bench, 3 assertion".
* **Sizes:** ROM/RAM per build against the baseline run.
* **Known issues:** ``jigworks triage link`` ties a diagnosis code or a test to an issue URL;
  categories and jobs carry the link.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jigworks.records.models import JobSummary, RunRecord, TestRecord
from jigworks.records.writer import ResultsTree
from jigworks.util.timefmt import iso

NOT_PASSING = ("failed", "broken")


# ------------------------------------------------------------------ known issues
class TriageStore:
    """``<home>/triage.json``: diagnosis code or test id -> issue link."""

    def __init__(self, path: Path):
        self.path = path

    def load(self) -> dict[str, dict[str, str]]:
        try:
            data = json.loads(self.path.read_text())
        except FileNotFoundError:
            return {}
        return data.get("links", {})

    def _save(self, links: dict[str, dict[str, str]]) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"schema_version": "1", "links": links}, indent=2) + "\n")
        os.replace(tmp, self.path)

    def link(self, key: str, url: str, note: str = "", by: str = "") -> None:
        links = self.load()
        links[key] = {"url": url, "note": note, "by": by, "at": iso()}
        self._save(links)

    def unlink(self, key: str) -> bool:
        links = self.load()
        if links.pop(key, None) is None:
            return False
        self._save(links)
        return True

    def lookup(self, links: dict[str, dict[str, str]], job: JobSummary, code: str | None) -> Any:
        """The link for a job (by test id, then by code), or None."""
        for key in (job.test_id, f"{job.test_id}:{job.variant}", code):
            if key and key in links:
                return {"key": key, **links[key]}
        return None


# ------------------------------------------------------------------ categories
@dataclass
class Category:
    code: str  # a diagnosis code, or "failed: no diagnosis" / "broken: no diagnosis"
    jobs: list[str] = field(default_factory=list)
    known: dict[str, str] | None = None  # triage link for the code


def job_label(j: JobSummary) -> str:
    base = f"{j.test_id}:{j.variant}" if j.kind == "test" else f"build {j.build_id}"
    return base + (f" @ {j.target}" if j.target else "")


def categories(run: RunRecord, links: dict[str, dict[str, str]] | None = None) -> list[Category]:
    links = links or {}
    cats: dict[str, Category] = {}
    for j in run.jobs:
        if j.status not in NOT_PASSING:
            continue
        codes = j.diagnoses or [f"{j.status}: no diagnosis"]
        for code in codes:
            c = cats.setdefault(code, Category(code, known=links.get(code)))
            c.jobs.append(job_label(j))
    return sorted(cats.values(), key=lambda c: (-len(c.jobs), c.code))


# ------------------------------------------------------------------ sizes
@dataclass
class Size:
    label: str
    rom: float | None
    ram: float | None
    base_rom: float | None = None
    base_ram: float | None = None


def latest_record(tree: ResultsTree, run_id: str, job_id: str) -> TestRecord | None:
    attempts = sorted(
        (tree.job_dir(run_id, job_id) / "attempts").glob("*/record.json"),
        key=lambda p: int(p.parent.name),
    )
    return tree.read_record(attempts[-1]) if attempts else None


def _rom_ram(rec: TestRecord | None) -> tuple[float | None, float | None]:
    if rec is None:
        return None, None
    rom, ram = rec.measurement("build", "rom_bytes"), rec.measurement("build", "ram_bytes")
    return (rom.value if rom else None), (ram.value if ram else None)


def sizes(tree: ResultsTree, run: RunRecord, baseline: RunRecord | None) -> list[Size]:
    out: list[Size] = []
    for j in run.jobs:
        if j.kind != "build" or j.status != "passed":
            continue
        rec = latest_record(tree, run.run_id, j.job_id)
        if rec is None:
            continue
        rom, ram = _rom_ram(rec)
        s = Size(f"{j.build_id} @ {j.target}", rom, ram)
        if baseline is not None:
            bj = next(
                (
                    b
                    for b in baseline.jobs
                    if b.kind == "build" and b.build_id == j.build_id and b.target == j.target
                ),
                None,
            )
            if bj is not None:
                s.base_rom, s.base_ram = _rom_ram(latest_record(tree, baseline.run_id, bj.job_id))
        out.append(s)
    return out


def read_baseline(tree: ResultsTree, run: RunRecord) -> RunRecord | None:
    """The run sizes are compared with: the first size gate's baseline (``gate.baseline: main``
    makes a PR branch compare with main), else the run's own baseline."""
    gate_bases = [g.baseline_run for g in run.gates if g.kind == "measurement" and g.baseline_run]
    rid = gate_bases[0] if gate_bases else run.baseline_run
    if not rid:
        return None
    try:
        return tree.read_run(rid)
    except FileNotFoundError:
        return None


def fmt_bytes(n: float | None) -> str:
    if n is None:
        return "\u2013"
    return f"{int(n):,} B"


def fmt_delta(new: float | None, old: float | None) -> str:
    if new is None or old is None:
        return "\u2013"
    d = new - old
    pct = 100.0 * d / old if old else 0.0
    return f"{int(d):+,} B ({pct:+.2f}%)"
