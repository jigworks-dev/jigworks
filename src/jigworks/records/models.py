"""Record formats: test record, build record (same shape), run record, provenance.

Records are the source of truth; the SQLite index is rebuilt from them.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

RECORD_SCHEMA_VERSION = "1"

Status = Literal["passed", "failed", "broken", "skipped"]
PhaseResult = Literal["continue", "stop", "repeat", "skip", "fail", "error"]
Outcome = Literal["pass", "fail", "unset"]
DiagnosisKind = Literal["station", "code", "test", "info"]
# awaiting_approval: an untrusted run (a fork PR) whose jobs wait for a maintainer (D17)
RunOutcome = Literal[
    "passed", "failed", "incomplete", "awaiting_approval", "running", "queued", "error"
]
Trust = Literal["trusted", "untrusted", "approved"]
GateResult = Literal["passed", "failed", "unknown"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Bound(_Model):
    op: Literal["<=", ">=", "==", "matches", "within_pct"]
    value: Any
    of: float | None = None  # within_pct reference


class MeasurementRecord(_Model):
    name: str
    value: Any = None  # SI base for numbers; strings/bools as-is; None when unset
    unit: str = ""
    display_unit: str = ""
    validators: list[Bound] = Field(default_factory=list)
    marginal: list[Bound] = Field(default_factory=list)
    outcome: Outcome = "unset"
    is_marginal: bool = False
    limit_source: Literal["test", "plan", "none"] = "none"
    dimensions: list[str] = Field(default_factory=list)
    # monitors: limits apply to every sample; value stays None, the series is an attachment
    samples: int | None = None
    summary: dict[str, float] = Field(default_factory=dict)  # min, max, mean, p99 (SI)
    series: str | None = None  # attachment path of the CSV (t_s, value)


class DiagnosisRecord(_Model):
    code: str
    kind: DiagnosisKind
    message: str = ""
    phase: str | None = None


class PhaseRecord(_Model):
    name: str
    kind: Literal["setup", "main", "teardown"] = "main"
    subtest: str | None = None  # "wifi", or "radio/wifi" when nested
    result: PhaseResult = "continue"
    started_at: str | None = None
    duration_ms: int = 0
    message: str | None = None
    measurements: list[MeasurementRecord] = Field(default_factory=list)
    attachments: list[str] = Field(default_factory=list)


class CaseRecord(_Model):
    """A leaf (case) or a group in the runner's results tree."""

    name: str
    status: Status | None = None  # set on leaves; groups derive counts
    duration_ms: int = 0
    message: str | None = None
    attachments: list[str] = Field(default_factory=list)
    measurements: list[MeasurementRecord] = Field(default_factory=list)
    children: list[CaseRecord] = Field(default_factory=list)

    @property
    def is_leaf(self) -> bool:
        return not self.children

    def leaves(self, prefix: str = "") -> list[tuple[str, CaseRecord]]:
        path = f"{prefix}/{self.name}" if prefix else self.name
        if self.is_leaf:
            return [(path, self)]
        out: list[tuple[str, CaseRecord]] = []
        for c in self.children:
            out.extend(c.leaves(path))
        return out


class TestRecord(_Model):
    """One test (or build) execution attempt."""

    __test__ = False  # not a pytest class

    schema_version: Literal["1"] = "1"
    kind: Literal["test", "build"] = "test"
    test_id: str  # "<plan>/<test id>" or "<plan>/build:<build id>"
    job_id: str
    attempt: int = 1
    run_id: str
    variant: str | None = None
    provider: str | None = None
    runner: str | None = None
    seed: int | None = None
    dut_id: str | None = None
    station_id: str | None = None
    target: str | None = None
    artifact: str | None = None
    status: Status
    marginal: bool = False
    flaky: bool = False
    started_at: str
    duration_ms: int = 0
    message: str | None = None
    phases: list[PhaseRecord] = Field(default_factory=list)
    cases: list[CaseRecord] = Field(default_factory=list)
    diagnoses: list[DiagnosisRecord] = Field(default_factory=list)
    attachments: list[str] = Field(default_factory=list)
    labels: dict[str, str] = Field(default_factory=dict)
    environment: dict[str, Any] = Field(default_factory=dict)
    artifacts: dict[str, str] = Field(default_factory=dict)  # build records: relpath -> sha256:

    def measurement(self, phase: str, name: str) -> MeasurementRecord | None:
        for p in self.phases:
            if p.name == phase:
                for m in p.measurements:
                    if m.name == name:
                        return m
        return None


class EnvironmentRecord(_Model):
    """What a run's builds of one framework resolved to (decision 0010): its key (a hash of the
    lock), where it was found, what the plan asked for, and the lock itself."""

    kind: Literal["zephyr", "esp-idf", "yocto"]
    key: str
    source: Literal["ambient", "adopted", "built"] = "ambient"
    path: str | None = None
    wanted: str | None = None  # the plan's zephyr: / esp-idf:, None when it names nothing
    lock: dict[str, Any] = Field(default_factory=dict)


class Provenance(_Model):
    commit: str | None = None
    ref: str | None = None
    dirty: bool = False
    west_lock: str | None = None
    toolchain: str | None = None
    tools: dict[str, str] = Field(default_factory=dict)
    build_flags: dict[str, list[str]] = Field(default_factory=dict)
    builder: str | None = None
    python: str | None = None
    environments: dict[str, EnvironmentRecord] = Field(default_factory=dict)  # kind -> env


class GateRecord(_Model):
    id: str
    result: GateResult
    kind: Literal["tests", "measurement"] | None = None  # None in records before 0.2
    baseline_run: str | None = None  # measurement gates: the run compared against
    details: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class JobSummary(_Model):
    job_id: str
    key: str
    kind: Literal["build", "test"]
    test_id: str | None = None
    build_id: str | None = None
    variant: str | None = None
    variant_kind: str | None = None
    target: str | None = None
    station_id: str | None = None
    artifact: str | None = None
    status: Status | Literal["queued", "running"] = "queued"
    flaky: bool = False
    marginal: bool = False
    attempts: int = 0
    reason: str | None = None
    diagnoses: list[str] = Field(default_factory=list)
    novelty: str | None = None  # failures: new | persistent | new (no baseline)


class RunRecord(_Model):
    schema_version: Literal["1"] = "1"
    run_id: str
    project: str
    repo: str | None = None
    commit: str | None = None
    ref: str | None = None
    event: str
    trigger: Literal["manual", "poller", "hook", "api", "schedule", "approval", "repro"] = "manual"
    # trusted: the repo's own branches, or a PR by someone with write access; untrusted: a PR
    # from a fork; approved: an untrusted commit a maintainer approved (jigworks approve).
    trust: Trust = "trusted"
    pr: int | None = None
    author: str | None = None  # the PR's author, for PR runs
    approval: dict[str, str] | None = None  # {by, at} for approved runs
    # Only some of the event's jobs ran (filters, repro): such a run says nothing about the
    # commit as a whole, so it publishes no statuses, PR comment or chat message.
    partial: bool = False
    requested_by: str | None = None  # the API token's name for runs started over TCP
    priority: str = "interactive"
    plan_hash: str = ""
    outcome: RunOutcome = "queued"
    started_at: str | None = None
    finished_at: str | None = None
    baseline_run: str | None = None
    jobs: list[JobSummary] = Field(default_factory=list)
    gates: list[GateRecord] = Field(default_factory=list)
    override: dict[str, str] | None = None
    message: str | None = None
