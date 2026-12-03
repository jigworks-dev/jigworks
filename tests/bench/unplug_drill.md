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

## Manual: real cable pulls (guided)

A power cut that the lab can undo isn't quite a pulled cable, so also do a few by hand. The
guided script tells you which cable to pull and when, notices the pull, tells you when to plug
back in, checks the same points as the automated drill and requalifies the board:

```sh
python tests/bench/unplug_guided.py --plan examples/zephyr-hil-demo --inventory ~/bench/lab
```

Run it in a terminal you can see from the hub (3 pulls per board type by default; `--repeat`,
`--target` to change). The first time, it offers to map the labels printed on the hub to the
logical ports (they usually differ): it switches each board off in turn and asks which one went
dark. `--map-labels` redoes the mapping.

Per pull, expect:

1. `PULL NOW: the <board> on hub label N`: unplug that cable within ~20 s (the `stability`
   test is pinging the board). Pulling a different board gets a warning.
2. `Got it: unplugged`; leave it out until asked to plug it back in (after Jigworks has
   recorded the interrupted attempt and started the retry on the other board).
3. A checklist: `broken` not `failed`, a station diagnosis (`device_gone`), retried on the
   sibling, the board marked suspect/quarantined, the hub port switched off.
4. The board is requalified (3 canary cycles) and back to `ready`.

Results are saved to `unplug-guided-<time>.json` in the current directory.

### By hand, without the script

1. `jigworks run examples/zephyr-hil-demo --only hardware --test stability --station <station>`
   and, while the `stability` test is in `sustained_ping`, pull the board's USB cable.
2. Expect, for that attempt: status `broken`, a station diagnosis (`device_gone`,
   `console_silent` or `flash_failed`), a retry on a sibling station (or the job left `broken`
   when there is none), and `jigworks lab show <station>` reporting `suspect` or `quarantined`.
3. `uhubctl -l <hub> -p <port>` shows the port **off**.
4. Plug back in; `jigworks lab requalify <station>` returns it to `ready`.
