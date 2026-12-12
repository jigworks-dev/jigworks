"""Compile a plan plus an event into a job graph.

Rules (spec: Run lifecycle step 2, Selectors, Variants and ordering):

* Every build is built for each of its targets, narrowed by ``events.<e>.targets``.
  Builds are cheap next to hardware time, and measurement gates need them on every event.
* The event selects tests and variants (``test`` or ``test:variant``; omitted = everything).
* A ``qemu``/``native_sim`` variant runs on ``variant.target``, or else on the build targets that
  provider can realize.
* A ``lab`` variant expands to one job per build target for which at least one inventory device
  has a matching ``target`` and satisfies the selector. Without an inventory it stays one job
  whose target is resolved when it is scheduled.
* Edges come only from the build a test uses and from ``needs``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, Field

from jigworks.plan.models import PROVIDER_KIND, ContainerRuntime, Plan, Test, Variant, VariantKind
from jigworks.plan.selectors import parse_requires, target_matches
from jigworks.station.inventory import Inventory
from jigworks.util.timefmt import parse_duration


class Job(BaseModel):
    key: str
    kind: Literal["build", "test"]
    build_id: str | None = None
    test_id: str | None = None
    variant: str | None = None
    variant_kind: VariantKind | None = None
    provider: str | None = None
    runner: str | None = None
    target: str | None = None
    requires: Any = None
    depends_on: list[str] = Field(default_factory=list)
    needs: list[str] = Field(default_factory=list)  # subset of depends_on that came from `needs`
    timeout_s: float
    retries: int = 0
    runtime: ContainerRuntime | None = None  # None: the host (decision 0008)


class JobGraph(BaseModel):
    schema_version: Literal["1"] = "1"
    plan: str
    plan_hash: str = ""
    event: str
    inventory: bool
    jobs: list[Job]
    notes: list[str] = Field(default_factory=list)

    def job(self, key: str) -> Job:
        return next(j for j in self.jobs if j.key == key)

    def topo_order(self) -> list[Job]:
        done: set[str] = set()
        out: list[Job] = []
        pending = list(self.jobs)
        while pending:
            progressed = False
            for j in list(pending):
                if all(d in done for d in j.depends_on):
                    out.append(j)
                    done.add(j.key)
                    pending.remove(j)
                    progressed = True
            if not progressed:
                raise ValueError(f"dependency cycle among {[j.key for j in pending]}")
        return out


class CompileError(Exception):
    pass


@dataclass
class Filters:
    """Narrowing from the ``jigworks run`` command line."""

    tests: list[str] | None = None
    variants: list[str] | None = None
    kinds: list[str] | None = None
    targets: list[str] | None = None
    builds_only: bool = False


def parse_selection(plan: Plan, run: list[str] | None) -> dict[str, list[str]]:
    """Map each selected test id to its selected variant names, in plan order."""
    if run is None:
        return {t.id: list(t.variants) for t in plan.tests}
    chosen: dict[str, list[str]] = {}
    for entry in run:
        test_id, _, variant = entry.partition(":")
        test = plan.test_by_id(test_id)
        if test is None:
            raise CompileError(f"run entry {entry!r}: no test {test_id!r}")
        if variant:
            if variant not in test.variants:
                raise CompileError(
                    f"run entry {entry!r}: test {test_id!r} has no variant {variant!r} "
                    f"(variants: {', '.join(test.variants)}); case-path selection is not supported yet"
                )
            names = [variant]
        else:
            names = list(test.variants)
        for n in names:
            chosen.setdefault(test_id, [])
            if n not in chosen[test_id]:
                chosen[test_id].append(n)
    return {t.id: chosen[t.id] for t in plan.tests if t.id in chosen}


def _narrow(targets: list[str], allowed: list[str] | None) -> list[str]:
    if not allowed:
        return targets
    return [
        t for t in targets if any(target_matches(a, t) or target_matches(t, a) for a in allowed)
    ]


def provider_can_realize(provider: str, target: str) -> bool:
    if provider == "qemu":
        return target.startswith("qemu_") or target.startswith("qemu")
    if provider == "native_sim":
        return target.split("/")[0] in ("native_sim", "native_posix", "native_sim_64")
    if provider == "bsim":
        return target.split("/")[0].endswith("_bsim")
    return True


def lab_targets(candidates: list[str], variant: Variant, inventory: Inventory) -> list[str]:
    selectors = parse_requires(variant.requires)
    out = []
    for target in candidates:
        for sel in selectors:
            if not any(
                st.runs(d, target) and sel.matches(st.device_labels(d))
                for st in inventory.stations
                for d in st.devices
            ):
                break
        else:
            out.append(target)
    return out


def variant_targets(
    plan: Plan,
    test: Test,
    variant: Variant,
    inventory: Inventory | None,
    event_targets: list[str] | None,
) -> list[str | None]:
    builds = [b for bid in plan.test_builds(test) if (b := plan.build_by_id(bid)) is not None]
    if variant.target:
        candidates = [variant.target]
    elif builds:
        # every node's build must build the target (multi-node: the targets they share)
        candidates = [t for t in builds[0].targets if all(t in b.targets for b in builds[1:])]
        if variant.provider != "lab":
            candidates = [t for t in candidates if provider_can_realize(variant.provider, t)]
        else:
            candidates = [
                t
                for t in candidates
                if not any(provider_can_realize(p, t) for p in ("qemu", "native_sim", "bsim"))
            ]
    else:
        return [None]
    candidates = _narrow(candidates, test.targets or None)
    candidates = _narrow(candidates, event_targets)
    if variant.provider == "lab":
        if inventory is None:
            return [None] if candidates else []
        return list(lab_targets(candidates, variant, inventory))
    return list(candidates)


def job_key(kind: str, *parts: str | None) -> str:
    return ":".join([kind, *[p for p in parts if p]])


def _test_runtime(plan: Plan, test: Test, variant: Variant) -> ContainerRuntime | None:
    """Where a test's job runs: its variant's runtime; an oeqa test in QEMU, the runtime its
    Yocto build ran in (it runs bitbake again in the build's work dir; decision 0011). On a
    board it runs the build's exported tests from the station's host (decision 0012)."""
    if test.runner == "oeqa" and variant.runtime is None and variant.provider == "qemu":
        build = plan.build_by_id(test.build) if test.build else None
        if build is not None and build.system == "yocto":
            return plan.build_runtime(build)
    return plan.variant_runtime(variant)


def compile_plan(
    plan: Plan,
    event: str,
    inventory: Inventory | None = None,
    filters: Filters | None = None,
    plan_hash: str = "",
) -> JobGraph:
    filters = filters or Filters()
    try:
        ev = plan.event(event)
    except KeyError as e:
        raise CompileError(f"plan has no event {event!r}") from e
    default_timeout = parse_duration(plan.defaults.timeout)
    event_targets = list(ev.targets or []) + list(filters.targets or []) or None
    notes: list[str] = []

    jobs: dict[str, Job] = {}
    for b in plan.builds:
        for target in _narrow(b.targets, event_targets):
            key = job_key("build", b.id, target)
            jobs[key] = Job(
                key=key,
                kind="build",
                build_id=b.id,
                target=target,
                timeout_s=parse_duration(plan.build_timeout(b)),
                runtime=plan.build_runtime(b),
            )

    selection = {} if filters.builds_only else parse_selection(plan, ev.run)
    if filters.tests:
        unknown = [t for t in filters.tests if plan.test_by_id(t) is None]
        if unknown:
            raise CompileError(f"no test(s) {', '.join(unknown)} in the plan")
        selection = {t: v for t, v in selection.items() if t in filters.tests}
    tests_jobs: dict[str, list[str]] = {}
    for test_id, variant_names in selection.items():
        test = plan.test_by_id(test_id)
        assert test is not None
        for vname in variant_names:
            if filters.variants and vname not in filters.variants:
                continue
            variant = test.variants[vname]
            if filters.kinds and variant.kind not in filters.kinds:
                continue
            targets = variant_targets(plan, test, variant, inventory, event_targets)
            if not targets:
                notes.append(f"{test_id}:{vname}: no matching target, no job")
            for target in targets:
                key = job_key("test", test_id, vname, target)
                deps: list[str] = []
                for build_id in plan.test_builds(test):
                    if target is None:
                        deps += [
                            k
                            for k, j in jobs.items()
                            if j.kind == "build" and j.build_id == build_id
                        ]
                    else:
                        bkey = job_key("build", build_id, target)
                        if bkey not in jobs:
                            raise CompileError(
                                f"{test_id}:{vname} runs on {target!r} but build {build_id!r} "
                                "does not build that target"
                            )
                        deps.append(bkey)
                timeout = parse_duration(test.timeout) if test.timeout else default_timeout
                jobs[key] = Job(
                    key=key,
                    kind="test",
                    build_id=(plan.test_builds(test) or [None])[0],
                    test_id=test_id,
                    variant=vname,
                    variant_kind=PROVIDER_KIND[variant.provider],
                    provider=variant.provider,
                    runner=test.runner,
                    target=target,
                    requires=variant.requires,
                    depends_on=deps,
                    timeout_s=timeout,
                    retries=test.retries,
                    runtime=_test_runtime(plan, test, variant),
                )
                tests_jobs.setdefault(test_id, []).append(key)

    for test_id, keys in tests_jobs.items():
        test = plan.test_by_id(test_id)
        assert test is not None
        for need in test.needs:
            if need not in selection:
                raise CompileError(
                    f"event {event!r} selects {test_id!r} but not {need!r}, which it needs"
                )
            for key in keys:
                for dep in tests_jobs.get(need, []):
                    jobs[key].depends_on.append(dep)
                    jobs[key].needs.append(dep)

    narrowed = any((filters.tests, filters.variants, filters.kinds, filters.targets))
    if narrowed and not filters.builds_only:
        # e.g. --only hardware: don't build targets that no selected test runs on.
        used = {d for j in jobs.values() for d in j.depends_on}
        jobs = {k: j for k, j in jobs.items() if j.kind != "build" or k in used}

    graph = JobGraph(
        plan=plan.name,
        plan_hash=plan_hash,
        event=event,
        inventory=inventory is not None,
        jobs=list(jobs.values()),
        notes=notes,
    )
    graph.topo_order()  # raises on cycles
    return graph
