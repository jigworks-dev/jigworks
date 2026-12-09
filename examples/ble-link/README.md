# BLE link: two topologies, simulated and on the bench

Two two-node topologies over a `ble` medium, from Zephyr's Bluetooth samples (Apache-2.0):

* `hr`: the heart-rate central and peripheral (`hr-central/`, `hr-peripheral/`, unchanged).
* `write`: the GATT write central and peripheral (`write-central/`, `write-peripheral/`). Two
  changes: the peripheral's build finds the shared `gatt_write_common.c` in `write-central/`,
  and the central connects to devices heard at -70 dBm or louder instead of -50 dBm, since
  BabbleSim's default channel puts two devices at -59 dBm (on the bench, the DKs side by side
  heard each other at -50 dBm, right at the original cutoff). It connects to the first such
  device: keep other BLE peripherals away from the bench, or it may pick one of them.

Each test runs on

* **`sim`**: BabbleSim (`nrf52_bsim`), both nodes on one simulated radio. Ten simulated seconds
  take about 0.1 s; the radio's seed is the record's `seed`, and `jigworks repro` replays the
  run console for console. The host needs BabbleSim
  ([operating.md](../../docs/operating.md#babblesim)).
* **`hw`**: two nRF52840 DKs, one station each, leased together; the medium is the air between
  them.

`hr-link` (`tests/hr.py`) flashes both nodes, waits for the connection and the subscription,
and measures the notification rate: from BabbleSim's simulated-time stamps on `sim`, from when
the lines arrived on `hw`. On the boards, console lines can reach the host in pairs (3 ms
apart, every 2 s: the serial path, not the radio, since the throughput test's once-a-second
rates arrive the same way), so the rate is taken over eight intervals.

`throughput` (`tests/throughput.py`) has both sides write without response as fast as they can
and takes the median of five one-second rates on each side, after the first.

```sh
jigworks check
jigworks run
```

Measured (Dec 2026, Zephyr 4.2.0): `hr-link` 1.000 s per notification on `sim` (~0.1 s of wall
time), 0.99 s on `hw` (~40 s, flashing included); `throughput` 312 kbit/s each way on `sim`, 289 and 282 kbit/s (central, peripheral) on `hw`.
