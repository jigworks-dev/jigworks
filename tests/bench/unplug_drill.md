# Unplug drill (success criterion 3)

## Automated: power cut mid-test

For stations with `uhubctl` power, `tests/bench/power_drill.py` cuts the power of whichever
station a hardware job landed on, once the test is past boot, and checks every point below
automatically (10 repetitions per board type):

```sh
python tests/bench/power_drill.py --plan examples/zephyr-hil-demo --inventory ~/bench/lab \
    --target nrf52840dk/nrf52840 --repeat 10 -- --test stability
python tests/bench/power_drill.py --plan examples/zephyr-hil-demo --inventory ~/bench/lab \
    --target esp32c3_devkitc/esp32c3 --repeat 10 -- --test stability
```

## Manual: real cable pulls

A power cut that the lab can undo isn't quite a pulled cable, so also do a few by hand:

Repeat 10 times per board family:

1. `jigworks run examples/zephyr-hil-demo --only hardware --test stability --station <station>` and, while the
   `stability` test is in `sustained_ping`, pull the board's USB cable (or `uhubctl -a off` the port from
   another shell).
2. Expect, for that attempt: status `broken`, a station diagnosis (`device_gone`,
   `console_silent` or `flash_failed`), a retry on a sibling station (or the job left `broken`
   when there is none), and `jigworks lab show <station>` reporting `suspect` or `quarantined`.
3. `uhubctl -l <hub> -p <port>` shows the port **off**.
4. Plug back in; `jigworks lab requalify <station>` returns it to `ready`.

Record each repetition's run id in the gate review under `docs/decisions/`.
