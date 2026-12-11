"""``jigworks check``: every static rule over a plan (and, when given, an inventory)."""

from __future__ import annotations

import re
from collections import defaultdict
from typing import Any

from jigworks.plan.compile import CompileError, compile_plan, parse_selection, variant_targets
from jigworks.plan.loader import LoadedPlan
from jigworks.plan.models import BUILTIN_EVENTS, Build, ContainerRuntime, Plan, Test, Topology
from jigworks.plan.selectors import SelectorError, board_name, parse_requires, revision_scheme
from jigworks.records.gate_rules import RuleError, parse_rule
from jigworks.station.inventory import Inventory

# What this version can execute. Everything else in the v1 schema is accepted but reported.
SUPPORTED_PROVIDERS = {"lab", "qemu", "native_sim", "bsim"}
# Simulators that run the binary their build made: in the runtime it was built in. (What each
# needs from where it runs, Linux and an architecture, the providers declare: decision 0009.)
BUILT_BINARY_PROVIDERS = {"native_sim", "bsim"}


def _check_runtimes(lp: LoadedPlan, plan: Plan) -> None:
    """Runtime images are pinned by digest, and a Linux-only simulator runs in its builds'
    runtime: the binary runs where it was built (its OS and architecture)."""
    places: list[tuple[ContainerRuntime | str | None, tuple[str | int, ...]]] = [
        (plan.defaults.runtime, ("defaults", "runtime"))
    ]
    places += [(b.runtime, ("builds", i, "runtime")) for i, b in enumerate(plan.builds)]
    places += [
        (v.runtime, ("tests", i, "variants", name, "runtime"))
        for i, t in enumerate(plan.tests)
        for name, v in t.variants.items()
    ]
    for rt, loc in places:
        if isinstance(rt, ContainerRuntime) and not (rt.digest or "").startswith("sha256:"):
            lp.diag(
                "error",
                "runtime_unpinned",
                f"runtime image {rt.image!r} is not pinned: name it by digest "
                "(image:tag@sha256:...), so a run can be replayed",
                *loc,
            )
    for i, t in enumerate(plan.tests):
        for name, v in t.variants.items():
            if t.runner != "jigworks" or v.provider not in BUILT_BINARY_PROVIDERS:
                continue
            here = plan.variant_runtime(v)
            for bid in plan.test_builds(t):
                b = plan.build_by_id(bid)
                if b is not None and plan.build_runtime(b) != here:
                    lp.diag(
                        "error",
                        "runtime_mismatch",
                        f"{t.id}:{name}: build {bid!r} runs in "
                        f"{_runtime_name(plan.build_runtime(b))} but the test in "
                        f"{_runtime_name(here)}; a {v.provider} binary runs where it was built",
                        "tests",
                        i,
                        "variants",
                        name,
                    )


def _runtime_name(rt: ContainerRuntime | None) -> str:
    return f"the container {rt.image}" if rt else "the host"


SUPPORTED_RUNNERS = {"jigworks", "twister", "command", "pytest", "ptest", "oeqa"}


_NXP_LAYERS = re.compile(r"^\s*(meta-freescale|meta-imx)\s*:", re.M)


def _check_yocto(lp: LoadedPlan, b: Build, i: int) -> None:
    """The kas files a Yocto build names exist (decision 0011)."""
    for f in (b.kas or "").split(":"):
        if f and not (lp.root / f).is_file():
            lp.diag(
                "error",
                "missing_kas_file",
                f"build {b.id!r}: kas file {f} not found",
                "builds",
                i,
                "kas",
            )
        elif f and _NXP_LAYERS.search((lp.root / f).read_text(errors="replace")):
            # decision 0012: the plan can't accept NXP's EULA; each build machine's owner does
            lp.diag(
                "warning",
                "needs_license",
                f"build {b.id!r}: {f} uses NXP's layers, whose firmware is under NXP's EULA; "
                "a machine builds it only if its owner accepted it "
                "(config.yaml builds: {accept_licenses: [fsl-eula]})",
                "builds",
                i,
                "kas",
            )


def _check_yocto_test(lp: LoadedPlan, plan: Plan, t: Test, i: int) -> None:
    """ptest and oeqa boot a Yocto image: in QEMU, and ptest on a lab station too (a Linux
    board, decision 0012). oeqa on a board waits for testexport (0012 step 4)."""
    build = plan.build_by_id(t.build) if t.build else None
    if build is None or build.system != "yocto":
        lp.diag(
            "error",
            "needs_yocto_build",
            f"test {t.id!r}: runner {t.runner!r} needs a Yocto build ('build:' naming one)",
            "tests",
            i,
            "build",
        )
    for vname, v in t.variants.items():
        if v.provider != "qemu" and not (t.runner == "ptest" and v.provider == "lab"):
            where = (
                "in QEMU or on a lab station" if t.runner == "ptest" else "in QEMU only, for now"
            )
            lp.diag(
                "error",
                "unsupported",
                f"{t.id}:{vname}: runner {t.runner!r} runs {where}",
                "tests",
                i,
                "variants",
            )


def check_plan(
    lp: LoadedPlan,
    inventory: Inventory | None = None,
    *,
    profiles: dict[str, Any] | None = None,
) -> None:
    """Append diagnostics to ``lp.diagnostics``."""
    plan = lp.plan
    if plan is None:
        return
    _check_references(lp, plan)
    _check_supported(lp, plan)
    _check_runtimes(lp, plan)
    _check_topologies(lp, plan)
    _check_selectors(lp, plan)
    _check_events(lp, plan)
    _check_gates(lp, plan)
    if inventory is not None:
        _check_inventory_revisions(lp, plan, inventory)
        _check_lab_expansion(lp, plan, inventory)
    else:
        if any(v.provider == "lab" for t in plan.tests for v in t.variants.values()):
            lp.diag(
                "warning",
                "no_inventory",
                "no inventory given: lab variants are not expanded per target "
                "(pass --inventory or set 'inventory' in config.yaml)",
            )
    check_limits(lp)
    if not any(d.severity == "error" for d in lp.diagnostics):
        jobs: dict[str, Any] = {}
        for name in _event_names(plan):
            try:
                graph = compile_plan(plan, name, inventory)
            except (CompileError, ValueError) as e:
                lp.diag("error", "compile", f"event {name!r}: {e}", "events", name)
                continue
            for j in graph.jobs:
                jobs.setdefault(j.key, j)
        _check_placement(lp, plan, list(jobs.values()), inventory, profiles or {})


def _check_placement(
    lp: LoadedPlan,
    plan: Plan,
    jobs: list[Any],
    inventory: Inventory | None = None,
    profiles: dict[str, Any] | None = None,
) -> None:
    """Where each job runs, against what its tools need (decision 0009): a warning, since the
    plan may run on another coordinator; the engine refuses a test that can't run."""
    from jigworks import placement

    emulated: dict[str, list[str]] = {}  # place -> jobs
    for j in jobs:
        f = placement.job_fit(j, plan)
        if f is None:
            # a lab job: no station whose host has what its drivers need
            if inventory is not None and j.kind == "test":
                fits = placement.lab_fits(j, plan, inventory, profiles or {})
                # only against hosts agents described: a station this machine is said to serve
                # is often checked elsewhere (CI, a laptop), where its tools mean nothing
                if fits and all(x.place.agent for x in fits) and not any(x.ok for x in fits):
                    i = next(i for i, t in enumerate(plan.tests) if t.id == j.test_id)
                    lp.diag(
                        "warning",
                        "placement",
                        f"{j.test_id}:{j.variant} @ {j.target}: {placement.explain_lab(fits)}",
                        "tests",
                        i,
                        "variants",
                        j.variant,
                    )
            continue
        if j.kind == "build":
            i = next(i for i, b in enumerate(plan.builds) if b.id == j.build_id)
            subject, loc = f"build {j.build_id} @ {j.target}", ("builds", i)
        else:
            i = next(i for i, t in enumerate(plan.tests) if t.id == j.test_id)
            subject, loc = f"{j.test_id}:{j.variant}", ("tests", i, "variants", j.variant)
        if j.kind == "build":
            # its OS: the test that runs it says so; a missing tool: the build reports it (and
            # check's preflight). What's left is what only placement knows: the architecture.
            if any(r.axis == "os" for r in f.unmet):
                continue
            f.unmet = [r for r in f.unmet if r.axis != "tool"]
        if f.unmet:
            code = "linux_only" if any(r.axis == "os" for r in f.unmet) else "placement"
            lp.diag("warning", code, f"{subject}: {f.explain()}", *loc)
        elif f.runs_emulated:
            emulated.setdefault(f.place.describe(), []).append(subject)
    for where, subjects in emulated.items():
        n = len(subjects)
        lp.diag(
            "warning",
            "emulated",
            f"{n} job{'s' if n != 1 else ''} run in {where} ({', '.join(subjects[:3])}"
            f"{', ...' if n > 3 else ''}): slower under emulation, and their timing less steady",
        )


def _event_names(plan: Plan) -> list[str]:
    return list(plan.events) or ["manual"]


def _check_references(lp: LoadedPlan, plan: Plan) -> None:
    test_ids = {t.id for t in plan.tests}
    for i, t in enumerate(plan.tests):
        if t.build and plan.build_by_id(t.build) is None:
            lp.diag(
                "error",
                "unknown_build",
                f"test {t.id!r}: no build {t.build!r}",
                "tests",
                i,
                "build",
            )
        for n in t.needs:
            if n not in test_ids:
                lp.diag(
                    "error",
                    "unknown_need",
                    f"test {t.id!r} needs unknown test {n!r}",
                    "tests",
                    i,
                    "needs",
                )
            if n == t.id:
                lp.diag("error", "needs_cycle", f"test {t.id!r} needs itself", "tests", i, "needs")
    # cycles
    graph = {t.id: [n for n in t.needs if n in test_ids] for t in plan.tests}
    state: dict[str, int] = {}

    def visit(node: str, stack: list[str]) -> None:
        state[node] = 1
        for nxt in graph[node]:
            if state.get(nxt) == 1:
                cycle = [*stack[stack.index(nxt) :], nxt] if nxt in stack else [node, nxt]
                lp.diag("error", "needs_cycle", f"needs cycle: {' -> '.join(cycle)}", "tests")
            elif nxt not in state:
                visit(nxt, [*stack, nxt])
        state[node] = 2

    for tid in graph:
        if tid not in state:
            visit(tid, [tid])
    if not plan.defaults.toolchain and any(b.system != "yocto" for b in plan.builds):
        # (a Yocto build builds its own toolchain, pinned by its layers)
        lp.diag(
            "warning",
            "no_toolchain",
            "defaults.toolchain is not set: builds are not pinned",
            "defaults",
        )


# ESP-IDF's targets (``idf.py --list-targets``, v6.1, plus preview targets); a newer chip only
# warns, so a new ESP-IDF isn't blocked by this list.
ESP_IDF_TARGETS = frozenset(
    [
        "esp32",
        "esp32s2",
        "esp32s3",
        "esp32c2",
        "esp32c3",
        "esp32c5",
        "esp32c6",
        "esp32c61",
        "esp32h2",
        "esp32h21",
        "esp32h4",
        "esp32p4",
    ]
)


def _check_esp_idf(lp: LoadedPlan, b: Build, i: int) -> None:
    if b.snippets:
        lp.diag(
            "error",
            "esp_idf_snippets",
            f"build {b.id!r}: snippets are a Zephyr feature; for ESP-IDF use extra_args "
            "(e.g. -DSDKCONFIG_DEFAULTS=...)",
            "builds",
            i,
            "snippets",
        )
    for target in b.targets:
        if target not in ESP_IDF_TARGETS:
            lp.diag(
                "warning",
                "esp_idf_target",
                f"build {b.id!r}: {target!r} isn't an ESP-IDF target this Jigworks knows "
                f"({', '.join(sorted(ESP_IDF_TARGETS))}); ESP-IDF targets are chips, not boards",
                "builds",
                i,
                "targets",
            )


def _check_supported(lp: LoadedPlan, plan: Plan) -> None:
    for i, b in enumerate(plan.builds):
        if b.system == "esp-idf":
            _check_esp_idf(lp, b, i)
        elif b.system == "yocto":
            _check_yocto(lp, b, i)
        elif b.system != "zephyr":
            lp.diag(
                "error",
                "unsupported",
                f"build {b.id!r}: system {b.system!r} is not supported yet",
                "builds",
                i,
            )
    for i, t in enumerate(plan.tests):
        if t.runner not in SUPPORTED_RUNNERS:
            lp.diag(
                "error",
                "unsupported",
                f"test {t.id!r}: runner {t.runner!r} is not supported yet",
                "tests",
                i,
                "runner",
            )
        if t.runner in ("ptest", "oeqa"):
            _check_yocto_test(lp, plan, t, i)
        if t.runner == "pytest" and t.entry:
            path = t.entry.partition("::")[0]
            if not (lp.root / path).exists():
                lp.diag(
                    "error",
                    "entry_missing",
                    f"test {t.id!r}: pytest entry {path} not found",
                    "tests",
                    i,
                    "entry",
                )
        if t.share_lease:
            lp.diag(
                "warning",
                "unsupported",
                f"test {t.id!r}: share_lease is ignored in this version",
                "tests",
                i,
            )
        if t.runner == "twister" and t.build:
            lp.diag(
                "warning",
                "twister_build",
                f"test {t.id!r}: twister builds for itself; 'build' is only used for ordering",
                "tests",
                i,
                "build",
            )
        if t.runner == "jigworks" and not plan.test_builds(t):
            lp.diag(
                "error",
                "no_build",
                f"test {t.id!r}: runner 'jigworks' needs 'build' (or a topology whose nodes "
                "have builds)",
                "tests",
                i,
            )
        for vname, v in t.variants.items():
            loc = ("tests", i, "variants", vname)
            if v.provider not in SUPPORTED_PROVIDERS:
                lp.diag(
                    "error",
                    "unsupported",
                    f"{t.id}:{vname}: provider {v.provider!r} is not supported yet",
                    *loc,
                )
            if t.runner == "twister" and v.provider != "native_sim":
                lp.diag(
                    "error",
                    "unsupported",
                    f"{t.id}:{vname}: twister runs only on native_sim for now",
                    *loc,
                )
            if v.provider in ("qemu", "native_sim") and not v.target and t.runner == "twister":
                lp.diag("error", "no_target", f"{t.id}:{vname}: set 'target' on this variant", *loc)


# What runs today: one-node topologies on any provider; several nodes on native_sim (each its
# own process), with an ip/ethernet medium (a bridged TAP per node, station/network.py); several
# nodes on the lab, a station each; several BabbleSim devices on one simulated 2.4 GHz PHY (bsim,
# whose implied medium is ble).
MULTI_NODE_PROVIDERS = {"native_sim", "lab", "bsim"}  # lab: one station per role, leased together
RUNNABLE_MEDIA: dict[str, set[str]] = {
    "ip": {"native_sim"},
    "ethernet": {"native_sim"},
    "ble": {"bsim", "lab"},  # on the lab, the air between the boards
}


def _check_topologies(lp: LoadedPlan, plan: Plan) -> None:
    for name, topo in plan.topologies.items():
        loc = ("topologies", name)
        for j, n in enumerate(topo.nodes):
            if n.build and plan.build_by_id(n.build) is None:
                lp.diag(
                    "error",
                    "unknown_build",
                    f"topology {name!r}: node {n.role!r} has no build {n.build!r}",
                    *loc,
                    "nodes",
                    j,
                    "build",
                )
            if n.provider is not None:
                lp.diag(
                    "error",
                    "unsupported",
                    f"topology {name!r}: node {n.role!r}: a per-node provider is reserved for "
                    "mixed topologies (Phase 3)",
                    *loc,
                    "nodes",
                    j,
                    "provider",
                )
        if topo.medium is not None:
            for k, imp in enumerate(topo.medium.impairments):
                _check_link(lp, name, topo, imp.link, *loc, "medium", "impairments", k)
        if not any(t.topology == name for t in plan.tests):
            lp.diag(
                "warning", "unused_topology", f"topology {name!r} is not used by any test", *loc
            )
    for i, t in enumerate(plan.tests):
        if t.topology is None:
            continue
        if t.topology not in plan.topologies:
            lp.diag(
                "error",
                "unknown_topology",
                f"test {t.id!r}: no topology {t.topology!r}"
                + (f" (topologies: {', '.join(plan.topologies)})" if plan.topologies else ""),
                "tests",
                i,
                "topology",
            )
            continue
        topo = plan.topologies[t.topology]
        if t.build:
            lp.diag(
                "error",
                "topology_build",
                f"test {t.id!r}: with a topology, builds go on its nodes (topology "
                f"{t.topology!r}), not on the test",
                "tests",
                i,
                "build",
            )
        if t.runner == "twister":
            lp.diag(
                "error",
                "unsupported",
                f"test {t.id!r}: twister tests can't use a topology",
                "tests",
                i,
                "topology",
            )
        if len(topo.nodes) > 1:
            targets = [
                set(b.targets) for n in topo.nodes if n.build and (b := plan.build_by_id(n.build))
            ]
            if (
                targets
                and not set.intersection(*targets)
                and not any(v.target for v in t.variants.values())
            ):
                lp.diag(
                    "error",
                    "topology_targets",
                    f"test {t.id!r}: the builds of topology {t.topology!r} share no target",
                    "tests",
                    i,
                    "topology",
                )
    for i, t in enumerate(plan.tests):
        if t.topology and t.topology not in plan.topologies:
            continue
        tname, topo = plan.topology_for(t)
        for vname, v in t.variants.items():
            loc = ("tests", i, "variants", vname)
            medium = topo.medium.kind if topo.medium else None
            if len(topo.nodes) > 1 and v.provider not in MULTI_NODE_PROVIDERS:
                lp.diag(
                    "error",
                    "unsupported",
                    f"{t.id}:{vname}: topology {tname!r} has {len(topo.nodes)} nodes; multi-node "
                    f"topologies don't run on {v.provider!r} yet "
                    f"({', '.join(sorted(MULTI_NODE_PROVIDERS))} only)",
                    *loc,
                )
            if len(topo.nodes) > 1 and t.runner not in ("jigworks", "pytest"):
                lp.diag(
                    "error",
                    "topology_runner",
                    f"{t.id}:{vname}: only the jigworks and pytest runners address a topology's "
                    "nodes",
                    *loc,
                )
            if topo.medium is not None and topo.medium.services:
                lp.diag(
                    "error",
                    "unsupported",
                    f"{t.id}:{vname}: topology {tname!r} has medium services, which don't run "
                    "yet (run a helper with t.network.run, or as a node)",
                    *loc,
                )
            if medium and v.provider not in RUNNABLE_MEDIA.get(medium, set()):
                lp.diag(
                    "error",
                    "unsupported",
                    f"{t.id}:{vname}: topology {tname!r} has medium {medium!r}, which doesn't run "
                    f"on {v.provider!r} yet",
                    *loc,
                )
            if v.impairments is not None:
                if medium not in ("ip", "ethernet"):
                    lp.diag(
                        "error",
                        "impairments_medium",
                        f"{t.id}:{vname}: impairments need an 'ip' or 'ethernet' medium "
                        f"(topology {tname!r} has {medium or 'none'})",
                        *loc,
                        "impairments",
                    )
                for k, imp in enumerate(v.impairments):
                    _check_link(lp, tname, topo, imp.link, *loc, "impairments", k)
            if v.provider == "lab" and isinstance(v.requires, list):
                roles = []
                for entry in v.requires:
                    role = entry.get("role")
                    if not isinstance(role, str):
                        lp.diag(
                            "error",
                            "requires_role",
                            f"{t.id}:{vname}: each 'requires' entry of a list names its node's "
                            "'role'",
                            *loc,
                            "requires",
                        )
                        continue
                    roles.append(role)
                if roles and sorted(roles) != sorted(topo.roles):
                    lp.diag(
                        "error",
                        "requires_role",
                        f"{t.id}:{vname}: 'requires' names roles {', '.join(roles)}; topology "
                        f"{tname!r} has {', '.join(topo.roles)} (one entry per role)",
                        *loc,
                        "requires",
                    )


def _check_link(lp: LoadedPlan, name: str, topo: Topology, link: str, *loc: str | int) -> None:
    if link == "*" or topo.link_roles(link) is not None:
        return
    lp.diag(
        "error",
        "impairment_link",
        f"impairment link {link!r} isn't two roles of topology {name!r} joined by '-' "
        f"({', '.join(topo.roles)}), or '*' for every link",
        *loc,
        "link",
    )


def _check_selectors(lp: LoadedPlan, plan: Plan) -> None:
    for i, t in enumerate(plan.tests):
        for vname, v in t.variants.items():
            if v.provider != "lab":
                if v.requires:
                    lp.diag(
                        "warning",
                        "requires_ignored",
                        f"{t.id}:{vname}: 'requires' only applies to lab variants",
                        "tests",
                        i,
                        "variants",
                        vname,
                    )
                continue
            try:
                parse_requires(v.requires)
            except SelectorError as e:
                lp.diag(
                    "error",
                    "selector",
                    f"{t.id}:{vname}: {e}",
                    "tests",
                    i,
                    "variants",
                    vname,
                    "requires",
                )


def _check_events(lp: LoadedPlan, plan: Plan) -> None:
    for name, ev in plan.events.items():
        loc = ("events", name)
        if name not in BUILTIN_EVENTS and not ev.cron:
            lp.diag(
                "error",
                "event_cron",
                f"event {name!r} is not built in ({', '.join(BUILTIN_EVENTS)}) and needs 'cron'",
                *loc,
            )
        if name in BUILTIN_EVENTS and ev.cron:
            lp.diag("error", "event_cron", f"built-in event {name!r} can't have 'cron'", *loc)
        if ev.cron:
            from croniter import croniter

            if not croniter.is_valid(ev.cron):
                lp.diag("error", "event_cron", f"event {name!r}: invalid cron {ev.cron!r}", *loc)
        if ev.fail_fast:
            lp.diag(
                "warning",
                "unsupported",
                f"event {name!r}: fail_fast is not implemented yet and is ignored",
                *loc,
            )
        try:
            selection = parse_selection(plan, ev.run)
        except CompileError as e:
            lp.diag("error", "event_run", f"event {name!r}: {e}", *loc, "run")
            continue
        for test_id in selection:
            test = plan.test_by_id(test_id)
            assert test is not None
            for need in test.needs:
                if need not in selection:
                    lp.diag(
                        "error",
                        "needs_not_selected",
                        f"event {name!r} selects {test_id!r} but not {need!r}, which it needs; add it to 'run'",
                        *loc,
                        "run",
                    )


def _check_gates(lp: LoadedPlan, plan: Plan) -> None:
    all_targets = {t for b in plan.builds for t in b.targets}
    for i, g in enumerate(plan.gates):
        loc = ("gates", i)
        try:
            rule = parse_rule(g.rule)
        except RuleError as e:
            lp.diag("error", "gate_rule", f"gate {g.id!r}: {e}", *loc, "rule")
            continue
        if g.tests is not None:
            if not rule.passed:
                lp.diag(
                    "error",
                    "gate_rule",
                    f"gate {g.id!r}: a 'tests' gate supports only rule 'passed'",
                    *loc,
                    "rule",
                )
            for t in g.tests:
                if plan.test_by_id(t.split(":")[0]) is None:
                    lp.diag("error", "gate_tests", f"gate {g.id!r}: no test {t!r}", *loc, "tests")
            for name, ev in plan.events.items():
                try:
                    selection = parse_selection(plan, ev.run)
                except CompileError:
                    continue
                for t in g.tests:
                    if t.split(":")[0] not in selection:
                        lp.diag(
                            "error",
                            "gate_scope",
                            f"gate {g.id!r} lists {t!r} but event {name!r} selects none of its variants",
                            *loc,
                            "tests",
                        )
        else:
            assert g.measurement is not None
            if rule.passed:
                lp.diag(
                    "error",
                    "gate_rule",
                    f"gate {g.id!r}: a measurement gate needs a comparison rule",
                    *loc,
                    "rule",
                )
            phase = g.measurement.split(".", 1)[0]
            if g.test is None and phase != "build":
                lp.diag(
                    "error",
                    "gate_test",
                    f"gate {g.id!r}: {g.measurement} is a test's measurement: name the test "
                    "('test: <id>')",
                    *loc,
                    "measurement",
                )
            if g.test is not None:
                tid = g.test.split(":")[0]
                if plan.test_by_id(tid) is None:
                    lp.diag(
                        "error", "gate_tests", f"gate {g.id!r}: no test {g.test!r}", *loc, "test"
                    )
                else:
                    for name, ev in plan.events.items():
                        try:
                            selection = parse_selection(plan, ev.run)
                        except CompileError:
                            continue
                        if tid not in selection:
                            lp.diag(
                                "warning",
                                "gate_scope",
                                f"gate {g.id!r}: event {name!r} doesn't run {tid!r}, so the "
                                "gate has nothing to compare there",
                                *loc,
                                "test",
                            )
            for t in g.targets:
                if t not in all_targets:
                    lp.diag(
                        "error",
                        "gate_targets",
                        f"gate {g.id!r}: no build has target {t!r}",
                        *loc,
                        "targets",
                    )


def _check_inventory_revisions(lp: LoadedPlan, plan: Plan, inventory: Inventory) -> None:
    schemes: dict[str, set[str]] = defaultdict(set)
    for st in inventory.stations:
        for d in st.devices:
            rev = st.device_labels(d).get("rev")
            if rev:
                schemes[board_name(d.target)].add(revision_scheme(rev))
    for board, s in schemes.items():
        if len(s) > 1:
            lp.diag(
                "error",
                "rev_scheme",
                f"inventory mixes revision schemes for board {board!r}: {sorted(s)}",
            )
    for i, t in enumerate(plan.tests):
        for vname, v in t.variants.items():
            if v.provider != "lab":
                continue
            try:
                selectors = parse_requires(v.requires)
            except SelectorError:
                continue
            for sel in selectors:
                c = sel.get("rev")
                board = sel.get("board")
                if c is None or c.kind != "compare" or board is None or board.kind != "exact":
                    continue
                inv_schemes = schemes.get(board.values[0], set())
                want = revision_scheme(c.values[0])
                if inv_schemes and want not in inv_schemes:
                    lp.diag(
                        "error",
                        "rev_scheme",
                        f"{t.id}:{vname}: rev {c.op}{c.values[0]} is {want} but {board.values[0]} revisions in inventory are {sorted(inv_schemes)}",
                        "tests",
                        i,
                        "variants",
                        vname,
                    )


def _check_lab_expansion(lp: LoadedPlan, plan: Plan, inventory: Inventory) -> None:
    for i, t in enumerate(plan.tests):
        for vname, v in t.variants.items():
            if v.provider != "lab":
                continue
            try:
                targets = variant_targets(plan, t, v, inventory, None)
            except SelectorError:
                continue
            if not targets:
                lp.diag(
                    "error",
                    "lab_no_target",
                    f"{t.id}:{vname}: no build target has a matching device in the inventory",
                    "tests",
                    i,
                    "variants",
                    vname,
                ).subject = f"{t.id}:{vname}"


def check_limits(lp: LoadedPlan) -> None:
    """Plan limits must name measurements the test declares, in matching units.

    Imports each test-kit entry (test code is trusted in this version).
    """
    from jigworks.runners.jigworks import load_entry
    from jigworks.testkit.measurement import limit_units

    plan = lp.plan
    if plan is None:
        return
    for i, t in enumerate(plan.tests):
        if not t.limits:
            continue
        if t.runner != "jigworks" or not t.entry:
            continue
        try:
            testdef = load_entry(lp.root, t.entry)
        except Exception as e:
            lp.diag(
                "warning",
                "entry_import",
                f"test {t.id!r}: can't import {t.entry} to check limits: {e}",
                "tests",
                i,
                "entry",
            )
            continue
        declared = testdef.measurement_decls()
        for name, limit in t.limits.items():
            loc = ("tests", i, "limits", name)
            if name not in declared:
                lp.diag(
                    "error",
                    "limit_undeclared",
                    f"test {t.id!r}: limit on {name!r}, which the test doesn't declare ({', '.join(sorted(declared)) or 'none'})",
                    *loc,
                )
                continue
            base = declared[name].unit.base
            for u in limit_units(limit):
                if u != base:
                    lp.diag(
                        "error",
                        "limit_unit",
                        f"test {t.id!r}: limit on {name!r} is in {u} but the measurement is in {base or 'no unit'}",
                        *loc,
                    )
