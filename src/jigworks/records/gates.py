"""Gate evaluation and the run outcome.

* A ``tests`` gate considers only the jobs this run selected for the listed tests (or
  ``test:variant``). ``failed`` if any job in scope failed; ``unknown`` if none failed but any is
  ``broken`` or never ran; otherwise ``passed``. A job skipped because a dependency failed counts
  as failed; skipped because a dependency was broken (or the run was cancelled) counts as unknown.
* A ``measurement`` gate (``build.rom_bytes``) applies per target, limited to ``targets`` when set,
  comparing this run's value with the baseline's. With no baseline, a delta rule passes with a
  ``no_baseline`` note so a new project isn't blocked.
* Baseline: ``push`` -> last completed run on the same branch; ``pr`` -> last completed run on the
  merge-base commit; ``gate.baseline`` overrides (a ref, a commit or a run id).
* Run outcome: ``failed`` if any gate failed, ``incomplete`` if any is ``unknown``, else ``passed``.
  A plan without gates gets one implicit gate over every job.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from jigworks.records.gate_rules import Rule, parse_rule
from jigworks.records.models import GateRecord, GateResult, RunRecord, TestRecord
from jigworks.records.writer import ResultsTree

if TYPE_CHECKING:  # pragma: no cover
    from jigworks.plan.models import Gate, Plan
    from jigworks.records.index import Index
    from jigworks.sched.engine import Engine, JobState, PreparedRun


def find_baseline(index: Index | None, run: RunRecord, override: str | None = None) -> str | None:
    """The run to compare against, or None."""
    if index is None:
        return None
    if override:
        if override.startswith("r_"):
            return override
        by_ref = index.find_runs(project=run.project, ref=override, before=run.run_id)
        if by_ref:
            return by_ref[0]["id"]
        by_commit = index.find_runs(project=run.project, commit=override, before=run.run_id)
        return by_commit[0]["id"] if by_commit else None
    if run.event == "push" and run.ref:
        rows = [
            r
            for r in index.find_runs(project=run.project, ref=run.ref, before=run.run_id)
            if r["commit"] != run.commit and r["trigger"] != "repro"  # a rerun of an old commit
        ]
        return rows[0]["id"] if rows else None
    if run.event == "pr" and run.baseline_run:
        return run.baseline_run
    return None


# Jobs an untrusted run didn't run: they wait for approval, or never run for untrusted code.
HELD_REASONS = ("pending_approval", "trusted_only")


def _effective(js: JobState, jobs: dict[str, JobState]) -> str:
    """A job's status for gates: skipped jobs take the blame of what blocked them."""
    if js.status != "skipped":
        return js.status
    reason = js.summary.reason or ""
    if reason in ("build_failed", "needs_not_met", "dependency_failed"):
        dep_statuses = {jobs[d].status for d in js.job.depends_on if d in jobs}
        if "failed" in dep_statuses:
            return "failed"
        return "unknown"
    if reason in ("cancelled", *HELD_REASONS):
        return "unknown"
    return "passed"  # skipped by the test itself


def _in_scope(js: JobState, selectors: list[str]) -> bool:
    if js.job.kind != "test":
        return False
    for sel in selectors:
        test, _, variant = sel.partition(":")
        if js.job.test_id == test and (not variant or js.job.variant == variant):
            return True
    return False


def evaluate_tests_gate(
    gate_id: str, selectors: list[str], jobs: dict[str, JobState]
) -> GateRecord:
    scoped = [js for js in jobs.values() if _in_scope(js, selectors)]
    results = {js.job.key: _effective(js, jobs) for js in scoped}
    failed = [k for k, v in results.items() if v == "failed"]
    unknown = [k for k, v in results.items() if v in ("broken", "unknown")]
    if failed:
        return GateRecord(
            id=gate_id,
            result="failed",
            details=[f"failed: {', '.join(failed)}"]
            + ([f"broken: {', '.join(unknown)}"] if unknown else []),
        )
    if unknown:
        return GateRecord(
            id=gate_id, result="unknown", details=[f"broken or not run: {', '.join(unknown)}"]
        )
    if not scoped:
        return GateRecord(id=gate_id, result="passed", notes=["no jobs in scope"])
    return GateRecord(id=gate_id, result="passed", details=[f"{len(scoped)} jobs passed"])


def _build_value(
    tree: ResultsTree, run: RunRecord, build_id: str | None, target: str, phase: str, name: str
) -> tuple[float | None, str | None]:
    """(value, job status) of a build measurement in a run."""
    for j in run.jobs:
        if j.kind != "build" or j.target != target or (build_id and j.build_id != build_id):
            continue
        recs = sorted(tree.records(run.run_id))
        for rp in reversed(recs):
            if f"/jobs/{j.job_id}/" in str(rp):
                rec: TestRecord = tree.read_record(rp)
                m = rec.measurement(phase, name)
                return (m.value if m and isinstance(m.value, int | float) else None), j.status
        return None, j.status
    return None, None


def _job_record(tree: ResultsTree, run: RunRecord, job_id: str) -> TestRecord | None:
    """The job's last attempt's record."""
    recs = [rp for rp in tree.records(run.run_id) if f"/jobs/{job_id}/" in str(rp)]
    if not recs:
        return None
    return tree.read_record(max(recs, key=lambda rp: int(rp.parent.name or 0)))


def _compare(
    rule: Rule,
    value: float,
    base_value: float | None,
    label: str,
    notes: list[str],
    fmt: Callable[[float], str] = lambda v: f"{v:g}",
) -> tuple[bool, list[str]]:
    ok = True
    parts = []
    for c in rule.comparisons:
        if c.operand == "value":
            x = value
        elif base_value is None:
            notes.append(f"{label}: no_baseline")
            continue
        elif c.operand == "delta":
            x = value - base_value
        else:
            x = 100.0 * (value - base_value) / base_value if base_value else 0.0
        parts.append(
            f"delta_pct={x:+.2f}%"
            if c.operand == "delta_pct"
            else (
                f"delta={'+' if x >= 0 else '-'}{fmt(abs(x))}"
                if c.operand == "delta"
                else f"value={fmt(value)}"
            )
        )
        ok &= c.holds(x)
    return ok, parts


def evaluate_test_measurement_gate(
    gate: Gate, rule: Rule, run: RunRecord, baseline: RunRecord | None, tree: ResultsTree
) -> GateRecord:
    """A test's measurement, per job (target and variant), against the baseline run's job for
    the same test, variant and target. A value decides even if the test failed (a limit it
    broke is still a value); a job with no value is ``unknown``, or ``failed`` if it failed."""
    assert gate.measurement is not None and gate.test is not None
    phase, name = gate.measurement.split(".", 1)
    test, _, variant = gate.test.partition(":")

    def jobs(r: RunRecord) -> list[Any]:
        return [
            j
            for j in r.jobs
            if j.kind == "test"
            and j.test_id == test
            and (not variant or j.variant == variant)
            and (not gate.targets or j.target in gate.targets)
        ]

    unit = ""

    def value_of(r: RunRecord, j: Any) -> float | None:
        nonlocal unit
        rec = _job_record(tree, r, j.job_id)
        m = rec.measurement(phase, name) if rec else None
        if m is None or not isinstance(m.value, int | float):
            return None
        unit = unit or m.display_unit or m.unit
        return m.value

    def fmt(v: float) -> str:
        """In the measurement's unit, as its diagnoses show it: ``6.5uA``."""
        if not unit:
            return f"{v:g}"
        from jigworks.testkit.measurement import shown
        from jigworks.testkit.units import parse

        return shown(v, parse(unit))

    scoped = jobs(run)
    if not scoped:
        return GateRecord(id=gate.id, result="passed", notes=["no jobs in scope"])
    result: GateResult = "passed"
    details: list[str] = []
    notes: list[str] = []
    base_jobs = {(j.variant, j.target): j for j in jobs(baseline)} if baseline else {}
    for j in scoped:
        label = f"{j.variant}@{j.target}"
        value = value_of(run, j) if j.status in ("passed", "failed") else None
        if value is None:
            if j.status == "failed":
                result = "failed"
            elif result != "failed":
                result = "unknown"
            details.append(f"{label}: no {name} ({j.status})")
            continue
        bj = base_jobs.get((j.variant, j.target))
        base_value = value_of(baseline, bj) if baseline is not None and bj is not None else None
        ok, parts = _compare(rule, value, base_value, label, notes, fmt)
        base_txt = f" (baseline {fmt(base_value)})" if base_value is not None else ""
        details.append(
            f"{label}: {name}={fmt(value)}{base_txt} {' '.join(parts)} -> {'ok' if ok else 'FAIL'}"
        )
        if bj is not None and base_value is not None and bj.station_id != j.station_id:
            notes.append(f"{label}: baseline ran on {bj.station_id}, this run on {j.station_id}")
        if not ok:
            result = "failed"
    return GateRecord(id=gate.id, result=result, details=details, notes=sorted(set(notes)))


def evaluate_measurement_gate(
    gate: Gate,
    rule: Rule,
    run: RunRecord,
    baseline: RunRecord | None,
    tree: ResultsTree,
    plan: Plan,
) -> GateRecord:
    assert gate.measurement is not None
    if gate.test is not None:
        return evaluate_test_measurement_gate(gate, rule, run, baseline, tree)
    phase, name = gate.measurement.split(".", 1)
    targets = gate.targets or sorted({j.target for j in run.jobs if j.kind == "build" and j.target})
    builds = [b.id for b in plan.builds] or [None]
    result: GateResult = "passed"
    details: list[str] = []
    notes: list[str] = []
    for target in targets:
        for build_id in builds:
            value, status = _build_value(tree, run, build_id, target, phase, name)
            label = f"{build_id}@{target}" if len(builds) > 1 else target
            if status is None:
                continue
            if status == "failed":
                result = "failed"
                details.append(f"{label}: build failed")
                continue
            if status != "passed" or value is None:
                if result != "failed":
                    result = "unknown"
                details.append(f"{label}: no {name} ({status})")
                continue
            base_value = None
            if baseline is not None:
                base_value, _ = _build_value(tree, baseline, build_id, target, phase, name)
            ok, parts = _compare(rule, value, base_value, label, notes)
            base_txt = f" (baseline {base_value:g})" if base_value is not None else ""
            details.append(
                f"{label}: {name}={value:g}{base_txt} {' '.join(parts)} -> {'ok' if ok else 'FAIL'}"
            )
            if not ok:
                result = "failed"
    return GateRecord(id=gate.id, result=result, details=details, notes=sorted(set(notes)))


def run_outcome(gates: list[GateRecord]) -> str:
    results = {g.result for g in gates}
    if "failed" in results:
        return "failed"
    if "unknown" in results:
        return "incomplete"
    return "passed"


def evaluate_gates(engine: Engine, p: PreparedRun) -> None:
    run = p.run
    tree = engine.results
    baseline_id = find_baseline(engine.index, run)
    run.baseline_run = baseline_id
    baseline = None
    if baseline_id:
        try:
            baseline = tree.read_run(baseline_id)
        except FileNotFoundError:
            baseline = None
    gates: list[GateRecord] = []
    if not p.plan.gates:
        selectors = sorted({js.job.test_id for js in p.jobs.values() if js.job.test_id})
        g = evaluate_tests_gate("all-jobs", selectors, p.jobs)
        builds_failed = [
            js.job.key for js in p.jobs.values() if js.job.kind == "build" and js.status == "failed"
        ]
        builds_broken = [
            js.job.key for js in p.jobs.values() if js.job.kind == "build" and js.status == "broken"
        ]
        if builds_failed:
            g = GateRecord(
                id="all-jobs",
                result="failed",
                details=[*g.details, f"builds failed: {', '.join(builds_failed)}"],
            )
        elif builds_broken and g.result == "passed":
            g = GateRecord(
                id="all-jobs",
                result="unknown",
                details=[*g.details, f"builds broken: {', '.join(builds_broken)}"],
            )
        g.notes.append("implicit gate: the plan declares no gates")
        g.kind = "tests"
        gates.append(g)
    for gate in p.plan.gates:
        rule = parse_rule(gate.rule)
        if gate.tests is not None:
            g = evaluate_tests_gate(gate.id, gate.tests, p.jobs)
            g.kind = "tests"
        else:
            gb = baseline
            if gate.baseline:
                bid = find_baseline(engine.index, run, gate.baseline)
                gb = tree.read_run(bid) if bid else None
            g = evaluate_measurement_gate(gate, rule, run, gb, tree, p.plan)
            g.kind = "measurement"
            g.baseline_run = gb.run_id if gb is not None else None
        gates.append(g)
        engine.listener(
            "gate", {"id": g.id, "result": g.result, "details": "; ".join(g.details + g.notes)}
        )
    run.gates = gates
    run.outcome = run_outcome(gates)  # type: ignore[assignment]
    if run.outcome != "failed" and any(
        js.summary.reason == "pending_approval" for js in p.jobs.values()
    ):
        run.outcome = "awaiting_approval"
    _annotate_novelty(engine, p, baseline)


def _annotate_novelty(engine: Engine, p: PreparedRun, baseline: RunRecord | None) -> None:
    """Mark each failure as new, persistent or new (no baseline)."""
    base: dict[tuple[Any, ...], str] = {}
    if baseline is not None:
        for j in baseline.jobs:
            base[(j.test_id or j.build_id, j.variant, j.target)] = j.status
    for js in p.jobs.values():
        s = js.summary
        if s.status != "failed":
            continue
        prev = base.get((s.test_id or s.build_id, s.variant, s.target))
        if prev is None or prev == "broken":
            s.novelty = "new (no baseline)"
        elif prev == "passed":
            s.novelty = "new"
        else:
            s.novelty = "persistent"
