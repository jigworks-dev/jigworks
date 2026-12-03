"""Station state machine (pure).

| State         | Schedulable | Leaves when                                                    |
|---------------|-------------|----------------------------------------------------------------|
| ready         | yes         | leased, canary fails (suspect), drained                        |
| leased        | no          | the job ends or the lease is revoked (resetting)               |
| resetting     | no          | verified reset (ready) or failure (suspect)                    |
| suspect       | no          | canary passes (ready) or fails (quarantined)                   |
| quarantined   | no          | ``jigworks lab requalify`` passes                              |
| drained       | no          | the maintainer returns it                                      |
"""

from __future__ import annotations

from typing import Literal

StationState = Literal["ready", "leased", "resetting", "suspect", "quarantined", "drained"]
STATES: tuple[StationState, ...] = (
    "ready",
    "leased",
    "resetting",
    "suspect",
    "quarantined",
    "drained",
)

_T: dict[tuple[str, str], StationState] = {
    ("ready", "lease"): "leased",
    ("ready", "canary_pass"): "ready",
    ("ready", "canary_fail"): "suspect",
    ("ready", "canary_fail_twice"): "quarantined",
    ("ready", "drain"): "drained",
    ("ready", "station_diagnosis"): "suspect",
    ("ready", "health_threshold"): "quarantined",
    ("leased", "end_lease"): "resetting",
    ("leased", "revoke"): "resetting",
    ("leased", "reset_failed"): "suspect",
    ("leased", "canary_fail"): "suspect",  # canary before the job, on a station just leased
    ("leased", "canary_fail_twice"): "quarantined",
    ("resetting", "reset_ok"): "ready",
    ("resetting", "reset_failed"): "suspect",
    ("resetting", "station_diagnosis"): "suspect",
    ("resetting", "health_threshold"): "quarantined",
    ("suspect", "canary_pass"): "ready",
    ("suspect", "canary_fail"): "quarantined",
    ("suspect", "canary_fail_twice"): "quarantined",
    ("suspect", "health_threshold"): "quarantined",
    ("suspect", "drain"): "drained",
    ("quarantined", "requalify_pass"): "ready",
    ("quarantined", "drain"): "drained",
    ("drained", "undrain"): "ready",
    ("drained", "requalify_pass"): "ready",
    ("suspect", "requalify_pass"): "ready",
    ("leased", "requalify_pass"): "ready",  # recovers a station left leased by a crashed process
}


def transition(state: str, event: str) -> StationState:
    """The next state; events that don't apply leave the state unchanged."""
    return _T.get((state, event), state)  # type: ignore[return-value]


def schedulable(state: str) -> bool:
    return state == "ready"
