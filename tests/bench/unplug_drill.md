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

It interrupts the `hold` test (3 min of pings). When the test is running it beeps and says
"pull now" aloud (macOS), and you have `--pull-window` seconds (150) to get to the hub and pull,
so the terminal can be in another room. 3 pulls per board type by default (`--repeat`,
`--target` to change). The first time, it offers to map the labels printed on the hub to the
logical ports (they usually differ): it switches each board off in turn and asks which one went
dark. `--map-labels` redoes the mapping.

Per pull, expect:

1. `PULL NOW: the <board> on hub label N`: unplug that cable within the window. Pulling a
   different board gets a warning.
2. Leave it out ~30 s (Jigworks records the interrupted attempt and starts the retry on the
   other board within seconds), plug it back in, go back and press Enter.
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

## Through a remote agent (M5, success criteria 4 and 5)

Run the drills on the coordinator, with `jigworks daemon` running there and the bench hosts'
agents registered. Leave out `--inventory`: the stations come from the agents, and every run
goes through the daemon.

* **Power cut** (automated): `power_drill.py` cuts the port with `uhubctl` on the agent's host
  over SSH (the test holds the agent's lease). `--ssh <host>` if the agent's URL isn't a host
  you can `ssh` to. No one needs to be at the bench, so it keeps the short `stability` test.

  ```sh
  python tests/bench/power_drill.py --plan examples/zephyr-hil-demo \
      --target nrf52840dk/nrf52840 --repeat 10 -- --test stability
  ```

* **Cable pull** (guided): `unplug_guided.py` as above, without `--inventory`. It notices the
  pull from the attempt's driver log (the ports aren't on the coordinator). Hub labels come
  from `label:` in the agent's own inventory (`--map-labels` only works on a local lab).

* **Network pull** (guided): `net_drill_guided.py` runs a long test on a station behind an
  agent, tells you to unplug that host's network cable, and checks the attempt ends `broken`
  with `agent_unreachable`, the station goes `suspect`, and, once the cable is back, the agent
  answers again and the station returns to `ready` without a requalify. Same 150 s window and
  spoken cue; leave the cable out at least a minute, plug it back in and come back (the script
  notices the agent answering again by itself). The host must have no other link (switch
  Wi-Fi off first).

  ```sh
  python tests/bench/net_drill_guided.py --plan examples/mcx-ticker --target frdm_mcxa153
  ```
