# 0005 · Phase 2a's exit gate no longer waits on outside teams

Status: accepted by the maintainer (Dec 2026). Changes the spec's Phase 2a gate and the
[Phase 2a plan](../phase2a_plan.md)'s criteria G and 1.

## Context

The spec's Phase 2a gate was "two or more teams outside the author run it on their own labs for
a month", and criterion 1 (new user to a passing HIL run in under 60 minutes) was to be timed
with someone from an adopting team. Both depend on people the project doesn't have yet. The
maintainer deferred recruiting at Phase 1's review and again through M3–M8, so every milestone
shipped while the gate could not start. Holding the phase open on that leaves the project unable
to close any phase.

## Decision

Phase 2a's gate is met when, on the reference bench and in CI:

1. **Criteria 2–7** pass as the plan's "How it's checked" column says (unchanged).
2. **Criterion 1** is checked by a **clean-environment rehearsal**: a fresh user account (no
    Jigworks venv, home, config or shell history), the package from PyPI, following only the
    README and `docs/adopting.md`, timed, on a board family the rehearsal hasn't used before
    when one is available. Every step that needed knowledge not in the docs is fixed in the
    docs before the rehearsal counts.
3. **Criterion G** becomes a **soak across agents**: 100 consecutive hardware runs scheduled
    across both bench agents, with every non-passing job audited by hand ("was a lab failure
    reported as `failed`?"), as Phase 1's criterion 2 was for one host.

Outside teams stay welcome and their notes still drive the adopter guide, but no gate waits on
them. The spec's own success criterion "formats documented and versioned well enough for a
second project to adopt them without reading the code" is unchanged.

## Consequences

- The gate review can be written once the rehearsal and the soak are done.
- What outside use would have found (other hubs, probes and boards, docs that assume the
  author's context) is now found only by the rehearsal and by later adopters. The risk table
  keeps "adopters' labs differ from the bench" with that weaker mitigation.
- Later phases' gates in the spec that name outside parties (Phase 3: two or more labs on one
  coordinator) are not changed by this decision.
