# mcx-ticker

A Zephyr app for the NXP FRDM-MCXA153 that prints `tick <n>` every 500 ms, with two hardware
tests:

* `tick` flashes the board and measures the tick period from when each line arrived
  (`console.matched_at`): 0.49-0.51 s.
* `listen` watches 360 ticks (3 min), long enough to walk to the bench and pull a cable
  (`tests/bench/net_drill_guided.py`, `tests/bench/unplug_guided.py`).

Bench host: `pip install 'jigworks[pyocd]'`, `pyocd pack install mcxa153`, and on Linux the
CMSIS-DAP udev rule in [docs/bench-guide.md](../../docs/bench-guide.md). A station:

```yaml
lab: opi-bench
stations:
  - id: frdm-mcxa153-a
    labels: { board: frdm_mcxa153 }
    devices:
      - role: dut
        target: frdm_mcxa153
        serial: "OA4TWXYSPZLUW"            # the MCU-Link's serial number
        flash: { driver: pyocd, target: mcxa153 }
        console: { driver: serial, port: "usb:OA4TWXYSPZLUW", baud: 115200 }
```

Builds need `hal_nxp` in the Zephyr workspace (add it to the manifest's `name-allowlist`, then
`west update`).
