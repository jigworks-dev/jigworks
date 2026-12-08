"""The pytest runner: tests written in pytest, on the fake lab and on (fake) QEMU, their results
as test records with the test kit's rules for measurements, limits and diagnoses."""

from __future__ import annotations

from pathlib import Path

import pytest

from jigworks.plan.compile import Filters
from jigworks.records.writer import ResultsTree
from jigworks.sched.engine import Engine, RunRequest
from jigworks.station.inventory import Inventory
from tests.integration.test_remote import no_idle_canary

FIXTURES = Path(__file__).parents[1] / "fixtures"

BOARD_TESTS = """\
import pytest


@pytest.fixture(scope="module")
def booted(dut, jigworks):
    dut.power.cycle()
    dut.flash(jigworks.artifact)
    dut.console.expect("app ready", timeout="5s")
    yield dut
    dut.power.off()


def test_ping(booted):
    booted.console.send("ping\\n")
    booted.console.expect("pong", timeout="5s")


def test_loop(booted, jigworks):
    jigworks.measure("loop_time", "3ms", "ms", max="10ms")
    jigworks.attach("note.txt", "hello")


@pytest.mark.skip(reason="no radio on this board")
def test_radio(dut):
    pass


def test_wrong(booted):
    reply = "pnog"
    assert reply == "pong"


@pytest.fixture
def helper():
    raise RuntimeError("helper misconfigured")


def test_uses_helper(helper):
    pass
"""


def entry(tid: str, k: str, provider: str = "hw", limits: str = "") -> str:
    variant = (
        "emu: { provider: qemu }"
        if provider == "emu"
        else "hw: { provider: lab, requires: { board: nrf52840dk } }"
    )
    return (
        f"  - id: {tid}\n"
        "    build: app\n"
        "    runner: pytest\n"
        "    entry: tests/pt/test_board.py\n"
        f'    args: ["-k", "{k}"]\n'
        "    retries: 0\n"
        f"    variants:\n      {variant}\n" + limits
    )


TESTS = {
    "pt-ok": entry("pt-ok", "ping or loop or radio"),
    "pt-limit": entry("pt-limit", "loop", limits="    limits:\n      loop_time: { max: 1ms }\n"),
    "pt-wrong": entry("pt-wrong", "wrong"),
    "pt-helper": entry("pt-helper", "helper"),
    "pt-none": entry("pt-none", "nothing_matches"),
    "pt-emu": entry("pt-emu", "ping", provider="emu"),
}


@pytest.fixture
def local_lab(fake_lab):
    return Inventory.load(FIXTURES / "fake_lab")


@pytest.fixture
def records(project, home, local_lab):
    (project / "tests" / "pt").mkdir()
    (project / "tests" / "pt" / "test_board.py").write_text(BOARD_TESTS)
    plan = project / "jigworks.yaml"
    plan.write_text(plan.read_text().replace("tests:\n", "tests:\n" + "".join(TESTS.values()), 1))
    engine = Engine(home, no_idle_canary(), inventory=local_lab)
    run = engine.execute(
        engine.prepare(RunRequest(plan_root=project, filters=Filters(tests=list(TESTS))))
    )
    tree = ResultsTree(home.results)
    recs = [tree.read_record(p) for p in tree.records(run.run_id)]
    return {r.test_id.split("/")[-1]: r for r in recs if r.kind == "test"}


def check_pytest_tests_become_records(records):
    ok = records["pt-ok"]
    assert ok.status == "passed", (ok.status, ok.diagnoses, ok.message)
    assert ok.dut_id
    phases = {p.name: p for p in ok.phases}
    assert set(phases) == {
        "test_board.py::test_ping",
        "test_board.py::test_loop",
        "test_board.py::test_radio",
    }
    assert phases["test_board.py::test_radio"].result == "skip"
    assert "no radio" in (phases["test_board.py::test_radio"].message or "")
    m = ok.measurement("test_board.py::test_loop", "loop_time")
    assert m is not None and m.value == pytest.approx(0.003) and m.outcome == "pass"
    assert m.limit_source == "test"
    loop = phases["test_board.py::test_loop"]
    assert any(a.endswith("attachments/test_board.py_test_loop/note.txt") for a in loop.attachments)
    [group] = ok.cases
    assert group.name == "test_board.py"
    assert {c.name: c.status for c in group.children} == {
        "test_ping": "passed",
        "test_loop": "passed",
        "test_radio": "skipped",
    }
    assert "attachments/pytest.log" in ok.attachments


def check_plan_limits_apply(records):
    rec = records["pt-limit"]
    assert rec.status == "failed"
    assert [(d.code, d.kind) for d in rec.diagnoses] == [("limit_exceeded", "code")]
    m = rec.measurement("test_board.py::test_loop", "loop_time")
    assert m is not None and m.limit_source == "plan" and m.outcome == "fail"


def check_an_assert_is_the_codes_fault(records):
    rec = records["pt-wrong"]
    assert rec.status == "failed"
    [d] = rec.diagnoses
    assert (d.code, d.kind) == ("assertion_failed", "code")
    assert "'pnog' == 'pong'" in d.message, d.message


def check_a_fixture_error_is_the_tests_fault(records):
    rec = records["pt-helper"]
    assert rec.status == "broken"
    [d] = rec.diagnoses
    assert (d.code, d.kind) == ("test_error", "test")
    assert "helper misconfigured" in d.message


def check_nothing_selected_is_broken(records):
    rec = records["pt-none"]
    assert rec.status == "broken"
    assert [d.code for d in rec.diagnoses] == ["no_tests"]


def check_pytest_on_qemu(records):
    rec = records["pt-emu"]
    assert rec.status == "passed", (rec.status, rec.diagnoses, rec.message)
    assert [p.name for p in rec.phases] == ["test_board.py::test_ping"]


def test_pytest_runner(records):
    """One run of all six (each needs a build and a lease); a check per behaviour."""
    check_pytest_tests_become_records(records)
    check_plan_limits_apply(records)
    check_an_assert_is_the_codes_fault(records)
    check_a_fixture_error_is_the_tests_fault(records)
    check_nothing_selected_is_broken(records)
    check_pytest_on_qemu(records)
