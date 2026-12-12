"""The ``oeqa`` runner: Yocto's own runtime tests, ``testimage`` (decision 0011, section 6).

testimage boots the image in QEMU itself and runs its test suites against it over SSH, so the
test runs bitbake again in the build's work dir, the same way the build ran kas
(``jigworks-build.json``, written by the build), and in the same runtime. Jigworks adds a kas
file of its own that enables testimage, boots QEMU headless with user-mode networking (no TAP,
no root), and sets ``TEST_SUITES`` from the test's ``args`` (none: the kas file's, or Yocto's
defaults for the image).

testimage tests whatever is in the deploy dir, so the runner checks that it holds the test's
image before and after (a later build may have replaced it; testimage must not rebuild it).
Results come from ``tmp/log/oeqa/testresults.json``, which keeps every run: those this run added
become cases ``oeqa:<module>`` / ``<Class>.<method>``.

On a board (a lab station, decision 0012 section 6) the image's build exported its tests
(``testexport.tar.gz`` in the artifact): the board is written and booted as for ``ptest``, then
the station's host runs ``oe-test`` against it over its network link (``station/oetest.py``).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import time
from pathlib import Path
from typing import Any

from jigworks.build import yocto
from jigworks.plan.models import Test
from jigworks.records.models import CaseRecord, DiagnosisRecord, PhaseRecord, TestRecord
from jigworks.runners.caseutil import rollup
from jigworks.runners.spec import AttemptSpec
from jigworks.util.fs import sha256_file
from jigworks.util.timefmt import iso

OVERLAY = "jigworks-oeqa.yml"
RESULTS = Path("build") / "tmp" / "log" / "oeqa" / "testresults.json"
STATUS = {
    "PASSED": "passed",
    "EXPECTEDFAIL": "passed",
    "FAILED": "failed",
    "ERROR": "failed",
    "UNEXPECTEDSUCCESS": "failed",
    "SKIPPED": "skipped",
}
# testimage's own words when QEMU didn't come up: the station's fault, not the image's tests
_BOOT_FAILED_RX = re.compile(
    r"(Failed to start QEMU|QEMU (?:failed|didn't start|exited)|"
    r"didn't reach login|boot (?:timed out|timeout)|Couldn't start qemu)",
    re.I,
)


def overlay(suites: list[str]) -> str:
    """Jigworks's kas file. Its section sorts after a plan's own, so the test's suites win."""
    lines = [
        'IMAGE_CLASSES += "testimage"',
        'TEST_RUNQEMUPARAMS = "slirp nographic"',
    ]
    if suites:
        lines.append(f'TEST_SUITES = "{" ".join(suites)}"')
    body = "".join(f"    {line}\n" for line in lines)
    return f"header:\n  version: 14\nlocal_conf_header:\n  zz-jigworks-oeqa: |\n{body}"


def parse(results: dict[str, Any], keys: list[str]) -> list[CaseRecord]:
    """testresults.json's runs ``keys`` -> a group ``oeqa:<module>`` of cases per module."""
    groups: dict[str, CaseRecord] = {}
    for key in keys:
        for name, r in (results.get(key) or {}).get("result", {}).items():
            module, _, rest = name.partition(".")
            group = groups.setdefault(module, CaseRecord(name=f"oeqa:{module}"))
            status = STATUS.get(str(r.get("status", "")).upper(), "failed")
            log = r.get("log")
            group.children.append(
                CaseRecord(
                    name=rest or name,
                    status=status,  # type: ignore[arg-type]
                    duration_ms=int(float(r.get("duration") or 0) * 1000),
                    message=str(log)[-2000:] if log and status != "passed" else None,
                )
            )
    return list(groups.values())


def _changed(files: dict[str, str], deploy: Path) -> list[str]:
    """The image's files the deploy dir no longer holds as they were built."""
    out = []
    for name, stored in files.items():
        p = deploy / Path(name).name
        # the test's files are laid out under their names (or are the store's): compare contents
        if not p.exists() or sha256_file(p) != sha256_file(Path(stored)):
            out.append(Path(name).name)
    return out


def _broken(record: TestRecord, phase: PhaseRecord, code: str, kind: str, msg: str) -> TestRecord:
    record.status = "broken"
    record.message = phase.message = msg
    record.diagnoses.append(DiagnosisRecord(code=code, kind=kind, message=msg, phase=phase.name))  # type: ignore[arg-type]
    phase.result = "error"
    return record


def run(spec: AttemptSpec, record: TestRecord) -> TestRecord:
    from jigworks.build.runner import _run_logged

    test = Test.model_validate(spec.test)
    attempt_dir = Path(spec.attempt_dir)
    attachments = attempt_dir / "attachments"
    attachments.mkdir(parents=True, exist_ok=True)
    phase = PhaseRecord(name="testimage", started_at=iso())
    record.phases.append(phase)
    t0 = time.monotonic()
    node = next(iter(spec.nodes.values()), None)
    build_dir = node.build_dir if node is not None else spec.build_dir
    files = node.files if node is not None else spec.artifact_files
    info_path = Path(build_dir) / yocto.BUILD_INFO if build_dir else None
    if info_path is None or not info_path.exists():
        msg = "the Yocto build's work dir isn't here: oeqa tests run where the image was built"
        return _broken(record, phase, "sim_setup_failed", "station", msg)
    work = Path(str(build_dir))
    info = json.loads(info_path.read_text())
    deploy = yocto.deploy_dir(work, spec.target or info["env"].get("KAS_MACHINE", ""))
    log_path = attachments / "oeqa.log"
    record.attachments.append("attachments/oeqa.log")
    with yocto.locked(work):  # one bitbake at a time in a work dir
        changed = _changed(files, deploy)
        if changed:
            msg = (
                f"the build's deploy dir no longer holds this image ({', '.join(changed[:3])} "
                "changed): rebuild it"
            )
            return _broken(record, phase, "image_changed", "test", msg)
        (work / OVERLAY).write_text(overlay(list(test.args)))
        results_path = work / RESULTS
        before = set(json.loads(results_path.read_text())) if results_path.exists() else set()
        kas_args = ["build", "--task", "testimage", f"{info['kas']}:{work / OVERLAY}"]
        env = {**info["env"], **spec.env}
        engine = None
        name = f"jw-oeqa-{spec.job_id}-{spec.attempt}".lower()
        if spec.runtime_image:
            from jigworks.plan.models import ContainerRuntime
            from jigworks.station.container import (
                ContainerEngine,
                RuntimeUnavailable,
                owner_labels,
            )

            try:
                engine = ContainerEngine(
                    ContainerRuntime(image=spec.runtime_image, engine=spec.runtime_engine)  # type: ignore[arg-type]
                )
            except RuntimeUnavailable as e:
                return _broken(record, phase, "runtime_unavailable", "station", str(e))
            cmd = engine.run_argv(
                kas_args,
                cwd=Path(info["plan_root"]),
                env=env,
                mounts={Path(m) for m in info["mounts"]} | {work},
                labels={**owner_labels(), "job": spec.job_id},
                name=name,
                entry_user=True,
                cpus=info.get("cpus"),
                memory=info.get("memory"),
            )
        else:
            cmd = ["kas", *kas_args]
        with log_path.open("w") as log:
            log.write(f"$ {shlex.join(cmd)}\n")
            log.flush()
            rc = _run_logged(
                cmd,
                Path(info["plan_root"]),
                {**os.environ, **env},
                log,
                t0 + max(60.0, spec.timeout_s - 15),
                engine,
                name,
            )
        changed = _changed(files, deploy)
    log_text = log_path.read_text(errors="replace")
    results = json.loads(results_path.read_text()) if results_path.exists() else {}
    new = sorted(set(results) - before)
    if new:
        (attachments / "testresults.json").write_text(
            json.dumps({k: results[k] for k in new}, indent=1)
        )
        record.attachments.append("attachments/testresults.json")
    record.cases = parse(results, new)
    phase.duration_ms = int((time.monotonic() - t0) * 1000)
    if changed:
        msg = f"testimage rebuilt the image ({', '.join(changed[:3])}): it tested another one"
        return _broken(record, phase, "image_changed", "test", msg)
    if rc is None:
        msg = f"testimage didn't finish within {spec.timeout_s:.0f}s"
        record.diagnoses.append(
            DiagnosisRecord(code="timeout", kind="code", message=msg, phase=phase.name)
        )
        record.status, record.message, phase.result = "failed", msg, "fail"
        return record
    if not record.cases:
        m = _BOOT_FAILED_RX.search(log_text)
        if m:
            return _broken(record, phase, "boot_failed", "station", f"QEMU: {m.group(0)}")
        if rc == 127:
            return _broken(record, phase, "tool_missing", "station", "kas not found")
        from jigworks.build.runner import _bitbake_error

        reason = _bitbake_error(log_text)
        msg = f"testimage exited {rc} with no results" + (f": {reason}" if reason else "")
        return _broken(record, phase, "no_results", "test", msg)
    status = rollup(record.cases)
    if rc != 0 and status != "failed":
        status = "failed"
        record.message = f"testimage exited {rc}"
    record.status = status  # type: ignore[assignment]
    phase.result = "fail" if status == "failed" else "continue"
    failed = [p for c in record.cases for p, leaf in c.leaves() if leaf.status == "failed"]
    if failed:
        more = "..." if len(failed) > 3 else ""
        record.message = f"{len(failed)} failed: {', '.join(failed[:3])}{more}"
    return record


EXPORT = "testexport.tar.gz"


def run_on_board(spec: AttemptSpec, station: Any, record: TestRecord) -> TestRecord:
    """oeqa on a lab station: write and boot the image, then the exported tests over SSH."""
    from jigworks.runners.ptest import _seconds, boot_to_shell
    from jigworks.runners.spec import node_images
    from jigworks.station.drivers.base import DriverError
    from jigworks.station.linux import BootFailed
    from jigworks.testkit.diagnosers import diagnose_exception

    test = Test.model_validate(spec.test)
    attachments = Path(spec.attempt_dir) / "attachments"
    attachments.mkdir(parents=True, exist_ok=True)
    role = next(iter(spec.nodes), "dut")
    node = station.nodes[role]
    image = node_images(spec, station)
    boot = PhaseRecord(name="boot", kind="setup", started_at=iso())
    record.phases.append(boot)
    t0 = time.monotonic()
    export = image.files.get(EXPORT) if image is not None else None
    if export is None:
        msg = (
            f"the image's build has no {EXPORT}: oeqa on a board runs the tests the build "
            'exported (IMAGE_CLASSES += "testexport" and <image>:do_testexport, '
            "TEST_EXPORT_DIR in the deploy dir)"
        )
        return _broken(record, boot, "bad_config", "station", msg)
    try:
        node.flash(image)
        boot_s = boot_to_shell(station, role)
    except BootFailed as e:
        return _broken(record, boot, e.code, "station", str(e))
    except DriverError as e:
        diag = diagnose_exception(e, "boot", "setup", node.console.received_any)
        record.status = "broken"
        record.message = boot.message = str(e)
        record.diagnoses.append(diag)
        boot.result = "error"
        return record
    finally:
        boot.duration_ms = int((time.monotonic() - t0) * 1000)
    boot.measurements.append(_seconds("boot_time", boot_s))
    phase = PhaseRecord(name="oe-test", started_at=iso())
    record.phases.append(phase)
    t1 = time.monotonic()
    timeout = max(60.0, spec.timeout_s - (time.monotonic() - t0) - 30)
    try:
        got = node.oeqa(Path(export), list(test.args), timeout)
    except DriverError as e:
        phase.duration_ms = int((time.monotonic() - t1) * 1000)
        if e.code == "test_timeout":
            record.status = "failed"
            record.message = phase.message = str(e)
            phase.result = "fail"
            record.diagnoses.append(
                DiagnosisRecord(code="timeout", kind="code", message=str(e), phase=phase.name)
            )
            return record
        diag = diagnose_exception(e, phase.name, "main", True)
        record.status = "broken"
        record.message = phase.message = str(e)
        record.diagnoses.append(diag)
        phase.result = "error"
        return record
    phase.duration_ms = int((time.monotonic() - t1) * 1000)
    (attachments / "oeqa.log").write_text(got.get("log") or "")
    record.attachments.append("attachments/oeqa.log")
    results = got.get("results") or {}
    record.cases = parse(results, list(results))
    if not record.cases:
        msg = f"oe-test ran no tests (exit {got.get('rc')}): see oeqa.log"
        return _broken(record, phase, "no_results", "station", msg)
    status = rollup(record.cases)
    record.status = status  # type: ignore[assignment]
    phase.result = "fail" if status == "failed" else "continue"
    failed = [p for c in record.cases for p, leaf in c.leaves() if leaf.status == "failed"]
    if failed:
        more = "..." if len(failed) > 3 else ""
        record.message = f"{len(failed)} failed: {', '.join(failed[:3])}{more}"
    return record
