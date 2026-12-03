from __future__ import annotations

import subprocess
from pathlib import Path

from jigworks.home import Config, HealthConfig
from jigworks.plan.compile import Filters
from jigworks.records.index import Index
from jigworks.sched.engine import Engine, RunRequest
from jigworks.station.drivers.fake import FakeBoard

GATES = """\
gates:
  - id: rom-growth
    measurement: build.rom_bytes
    targets: [nrf52840dk/nrf52840]
    rule: "delta_pct <= 1.0"
  - id: must-pass
    tests: [unit, smoke]
    rule: passed
events:
  push:
    branches: [main]
"""


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def commit(project: Path, msg: str) -> None:
    (project / "change.txt").write_text(msg)
    git(project, "add", "-A")
    git(project, "commit", "-qm", msg)


def setup(project: Path) -> None:
    plan = project / "jigworks.yaml"
    plan.write_text(plan.read_text() + GATES)
    git(project, "init", "-q", "-b", "main")
    commit(project, "one")


def run(project, home, fake_lab, **kw):
    cfg = Config(health=HealthConfig(canary_idle=None))
    cfg.adapters.git_notes = True
    engine = Engine(home, cfg, inventory=fake_lab, index=Index(home.index_location))
    return engine.execute(engine.prepare(RunRequest(plan_root=project, event="push", **kw)))


def test_rom_growth_gate_and_report(project, home, fake_lab, monkeypatch):
    setup(project)
    first = run(project, home, fake_lab)
    assert first.outcome == "passed", [(g.id, g.result, g.details) for g in first.gates]
    rom = next(g for g in first.gates if g.id == "rom-growth")
    assert rom.result == "passed" and "nrf52840dk/nrf52840: no_baseline" in rom.notes

    commit(project, "two")
    monkeypatch.setenv("FAKE_ROM_EXTRA", "400")  # +2%
    second = run(project, home, fake_lab)
    assert second.baseline_run == first.run_id
    rom = next(g for g in second.gates if g.id == "rom-growth")
    assert rom.result == "failed" and "delta_pct=+2.01%" in rom.details[0], rom.details
    assert second.outcome == "failed"

    # git notes travel with the commit
    note = git(project, "notes", "--ref=jigworks", "show", "HEAD")
    assert "jigworks failed" in note and "gate rom-growth: failed" in note

    # the report shows why
    report = home.report_dir
    run_page = (report / "runs" / f"{second.run_id}.html").read_text()
    assert "rom-growth" in run_page and "delta_pct=+2.01%" in run_page and "(+2.01%)" in run_page
    assert (report / "trends.html").read_text().count("<svg") == 4
    assert "<polyline" in (report / "trends.html").read_text()
    tests_page = (report / "tests.html").read_text()
    assert "smoke:hw @ nrf52840dk/nrf52840" in tests_page
    test_pages = list((report / "tests").glob("smoke__hw__*.html"))
    assert test_pages and "boot_to_ready" in test_pages[0].read_text()
    assert (report / "stations.html").exists()


def test_broken_is_unknown_not_failed(project, home, fake_lab):
    setup(project)
    for b in ("nrf-a", "nrf-b"):
        FakeBoard(b).update(plugged=False)
    record = run(project, home, fake_lab)
    must = next(g for g in record.gates if g.id == "must-pass")
    assert must.result == "unknown"
    assert record.outcome == "incomplete"


def test_new_vs_persistent_failure(project, home, fake_lab, monkeypatch):
    setup(project)
    run(project, home, fake_lab, filters=Filters(tests=["unit"]))
    commit(project, "two")
    monkeypatch.setenv("FAKE_UNIT_FAIL", "1")
    second = run(project, home, fake_lab, filters=Filters(tests=["unit"]))
    assert next(j for j in second.jobs if j.key.startswith("test:unit")).novelty == "new"
    commit(project, "three")
    third = run(project, home, fake_lab, filters=Filters(tests=["unit"]))
    assert next(j for j in third.jobs if j.key.startswith("test:unit")).novelty == "persistent"


def test_report_cli_rebuilds_index(project, home, fake_lab, tmp_path):
    from typer.testing import CliRunner

    from jigworks.cli import app

    setup(project)
    run(project, home, fake_lab, filters=Filters(tests=["unit"]))
    out = tmp_path / "site"
    r = CliRunner().invoke(
        app, ["report", "--rebuild-index", "--out", str(out), "--home", str(home.root)]
    )
    assert r.exit_code == 0, r.output
    assert (out / "index.html").read_text().count("runs/r_") == 1
