# Unplug drill (success criterion 3)

Repeat 10 times per board family:

1. `jigworks run examples/zephyr-hil-demo --only hardware --station <station>` and, while the
   `timing` test is in `ping_rtt`, pull the board's USB cable (or `uhubctl -a off` the port from
   another shell).
2. Expect, for that attempt: status `broken`, a station diagnosis (`device_gone`,
   `console_silent` or `flash_failed`), a retry on a sibling station (or the job left `broken`
   when there is none), and `jigworks lab show <station>` reporting `suspect` or `quarantined`.
3. `uhubctl -l <hub> -p <port>` shows the port **off**.
4. Plug back in; `jigworks lab requalify <station>` returns it to `ready`.

Record each repetition's run id in the gate review under `docs/decisions/`.
