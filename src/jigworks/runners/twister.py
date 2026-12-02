"""The ``twister`` runner (POC: ``native_sim`` only).

Runs ``west twister`` with the test's ``args`` on the variant's platform and converts
``twister.json`` into the results tree: suite -> test case. Twister builds for itself; its
binaries are hashed into the artifact store after the run.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
from pathlib import Path

from jigworks.build.artifacts import ArtifactStore
from jigworks.plan.models import Test
from jigworks.records.models import CaseRecord, DiagnosisRecord, PhaseRecord, TestRecord
from jigworks.runners.caseutil import rollup
from jigworks.runners.spec import AttemptSpec
from jigworks.util.timefmt import iso
from jigworks.util.tools import tool

STATUS = {
    "passed": "passed",
    "pass": "passed",
    "failed": "failed",
    "fail": "failed",
    "error": "failed",  # build or harness error in the project under test
    "timeout": "failed",
    "skipped": "skipped",
    "blocked": "skipped",
    "not run": "skipped",
    "started": "skipped",
    "filtered": None,
}


def command(test: Test, platform: str, outdir: Path, plan_root: Path | None = None) -> list[str]:
    """``west twister`` with the test's args; path arguments are made absolute so twister can
    run from the west workspace."""
    args = list(test.args)
    if plan_root is not None:
        for i, a in enumerate(args[:-1]):
            if (
                a in ("-T", "--testsuite-root", "--alt-config-root")
                and not Path(args[i + 1]).is_absolute()
            ):
                args[i + 1] = str((plan_root / args[i + 1]).resolve())
    argv = [tool("west"), "twister", *args]
    if "-p" not in test.args and "--platform" not in test.args:
        argv += ["-p", platform]
    return [*argv, "--outdir", str(outdir), "--inline-logs", "--no-clean"]


def parse_report(path: Path) -> tuple[list[CaseRecord], dict[str, str]]:
    data = json.loads(path.read_text())
    groups: list[CaseRecord] = []
    binaries: dict[str, str] = {}
    for suite in data.get("testsuites", []):
        suite_status = STATUS.get(str(suite.get("status", "")).lower(), "skipped")
        if suite_status is None:
            continue
        name = suite.get("name") or suite.get("path") or "suite"
        group = CaseRecord(name=name, message=suite.get("reason"))
        for case in suite.get("testcases", []):
            st = STATUS.get(str(case.get("status", "")).lower(), "skipped")
            if st is None:
                continue
            ident = case.get("identifier") or "case"
            if ident.startswith(name + "."):
                ident = ident[len(name) + 1 :]
            group.children.append(
                CaseRecord(
                    name=ident,
                    status=st,  # type: ignore[arg-type]
                    duration_ms=int(float(case.get("execution_time") or 0) * 1000),
                    message=case.get("reason") or (suite.get("reason") if st == "failed" else None),
                )
            )
        if not group.children:
            group.status = suite_status  # type: ignore[assignment]
        groups.append(group)
        if suite.get("build_dir"):
            binaries[name] = suite["build_dir"]
    return groups, binaries


def run(spec: AttemptSpec, record: TestRecord, store: ArtifactStore | None) -> TestRecord:
    test = Test.model_validate(spec.test)
    attempt_dir = Path(spec.attempt_dir)
    outdir = Path(spec.work_dir or attempt_dir) / "twister-out"
    log_path = attempt_dir / "attachments" / "twister.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    from jigworks.build.provenance import west_workspace

    plan_root = Path(spec.plan_root)
    argv = command(test, spec.target or "native_sim", outdir, plan_root)
    cwd = west_workspace(plan_root) or plan_root
    phase = PhaseRecord(name="run", started_at=iso())
    record.phases.append(phase)
    record.attachments.append("attachments/twister.log")
    with log_path.open("w") as log:
        log.write(f"$ {shlex.join(argv)}\n")
        log.flush()
        try:
            proc = subprocess.run(
                argv,
                cwd=cwd,
                env={**os.environ, **spec.env},
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=spec.timeout_s,
                check=False,
            )
            rc: int | None = proc.returncode
        except FileNotFoundError as e:
            record.status = "broken"
            record.diagnoses.append(
                DiagnosisRecord(
                    code="tool_missing",
                    kind="station",
                    message=f"{e} (is west installed?)",
                    phase="run",
                )
            )
            phase.result = "error"
            return record
        except subprocess.TimeoutExpired:
            rc = None
    report = outdir / "twister.json"
    if not report.exists():
        record.status = "broken" if rc is not None else "failed"
        code, kind = ("no_results", "test") if rc is not None else ("timeout", "code")
        record.diagnoses.append(
            DiagnosisRecord(
                code=code,
                kind=kind,
                message=f"twister exited {rc} without twister.json; see twister.log",
                phase="run",
            )
        )  # type: ignore[arg-type]
        phase.result = "error"
        return record
    record.cases, builds = parse_report(report)
    record.attachments.append("attachments/twister.json")
    (attempt_dir / "attachments" / "twister.json").write_bytes(report.read_bytes())
    if store is not None:
        files = {}
        for name, bdir in builds.items():
            for exe in ("zephyr/zephyr.exe", "zephyr/zephyr.elf"):
                p = Path(bdir) / exe
                if p.exists():
                    files[f"{name}/{exe}"] = p
        if files:
            record.artifact, record.artifacts = store.put_build(files, {"runner": "twister"})
    status = rollup(record.cases)
    if rc is None:
        record.diagnoses.append(
            DiagnosisRecord(code="timeout", kind="code", message="twister timed out", phase="run")
        )
        status = "failed"
    record.status = status  # type: ignore[assignment]
    phase.result = "continue" if status in ("passed", "skipped") else "fail"
    if status == "failed":
        failed = [p for c in record.cases for p, leaf in c.leaves() if leaf.status == "failed"]
        record.message = (
            f"{len(failed)} failed: {', '.join(failed[:3])}{'...' if len(failed) > 3 else ''}"
        )
    return record
