# 0002 · A firmware that never boots is a code failure

Status: accepted for the POC, to confirm with the maintainer (Dec 2026).

## Context

The spec lists *boot banner missing* and *console silent* among the built-in **station**
diagnoses, so they make a job `broken`. A firmware change that stops the image booting produces
exactly the same symptoms. Read literally, such a change would only ever be `broken`: gates treat
it as `unknown`, the run is `incomplete`, and — because the diagnosis is station-kind — an override
would be allowed. A real regression could be merged as "lab failure".

## Decision

Keep the station diagnosis for a single occurrence (the station *might* be at fault, and the job
is retried as the spec says). When the same job has failed to boot **twice** (on any stations) and
**every station involved passes its canary afterwards**, the job becomes `failed` with a `code`
diagnosis `boot_failure_confirmed`. If any involved station fails its canary instead (and is
quarantined), the job stays `broken`.

The engine parks the job after the second boot failure until the involved stations' background
canaries finish (bounded by the job timeout).

## Consequences

* "A lab failure never turns a PR red on its own" still holds: the canary proves the station is
  healthy before the code is blamed.
* Needs canaries: stations without a `canary` in the inventory never confirm, and such jobs stay
  `broken`.
* One extra canary per involved station on this path (10–30 s each).
