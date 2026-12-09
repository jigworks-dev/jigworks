# BLE heart rate: one topology, simulated and on the bench

A two-node topology over a `ble` medium: Zephyr's heart-rate central and peripheral samples
(`central/`, `peripheral/`, Apache-2.0, unchanged). The same test runs on

* **`sim`**: BabbleSim (`nrf52_bsim`), both nodes on one simulated radio. Ten simulated seconds
  take about 0.1 s; the radio's seed is the record's `seed`, and `jigworks repro` replays the
  run console for console. The host needs BabbleSim
  ([operating.md](../../docs/operating.md#babblesim)).
* **`hw`**: two nRF52840 DKs, one station each, leased together; the medium is the air between
  them.

The test (`tests/hr.py`) flashes both nodes, waits for the connection and the subscription, and
measures the notification rate: from BabbleSim's simulated-time stamps on `sim`, from when the
lines arrived on `hw`. On the boards, notifications can reach the console in pairs (3 ms apart,
every 2 s), so the rate is taken over eight intervals.

```sh
jigworks check
jigworks run --test hr-link
```

Measured (Dec 2026, Zephyr 4.2.0): `sim` 1.000 s in ~0.1 s of wall time; `hw` 0.99 s in ~40 s,
flashing included.
