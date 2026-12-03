# 0004 · A console that goes silent mid-test is a station problem until proven otherwise

Status: accepted for the POC, to confirm with the maintainer (Dec 2026). Extends 0002.

## Context

In the guided unplug drill, an nRF52840 DK target went silent in the middle of the `stability`
test while its on-board J-Link stayed connected over USB (the kernel logged no disconnect). The
console never reported the device as gone, the expect for `pong` timed out, and the built-in
diagnoser called that `expect_timeout`, a **code** diagnosis. The job was reported `failed`
with no retry: a lab failure reported as `failed`, which success criterion 2 forbids.

A target that loses power or browns out behind a probe that stays connected (separate probe
supply, a power switch, a half-seated cable, external target power) looks exactly like a
firmware that hangs: the console stops, and no byte arrives.

## Decision

* An expect that times out with **nothing received since the command it waits for was sent**
  (or since the expect began, if no command was sent) is `silent`.
* Silent in a main phase, after the console has spoken: the station-kind diagnosis
  `console_went_silent`, so the attempt is `broken` and the job is retried on a sibling.
* As in 0002: when the same job has gone silent or failed to boot **twice** and every station
  involved passes its canary afterwards, the job becomes `failed` with the code diagnosis
  `hang_confirmed`. Any involved station quarantined instead: the job stays `broken`.
* Output that arrives but doesn't match (a wrong reply, an error message) is still
  `expect_timeout`, a code failure at once.

## Consequences

* A genuine firmware hang costs one retry and the canaries of the involved stations before it is
  reported `failed` (as a hang that doesn't boot already did).
* A test that waits silently for slow output past its timeout is reported the same way: retried
  first, then `hang_confirmed`. The message says the console was silent while waiting.
* Fakes: a fake board with no response for a command reproduces it (`responses: {}`).
