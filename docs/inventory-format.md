# Inventory format (`lab/*.yaml`, v1)

The inventory belongs to whoever runs the hardware; plans never reference it. Jigworks finds it
via `--inventory`, then `inventory:` in `config.yaml`, then `./lab/`. Every `*.yaml` in the
directory is loaded. JSON Schema: [`schemas/inventory.schema.json`](https://github.com/jigworks-dev/jigworks/blob/main/schemas/inventory.schema.json).

```yaml
lab: oakland-bench
stations:
  - id: nrf52-a
    host: bench-pi-1
    labels: { board: nrf52840dk, rev: "B", radio: ble }
    canary: { image: canaries/nrf52840dk.hex, expect: "Hello World", timeout: 20s }
    devices:
      - role: dut
        target: nrf52840dk/nrf52840
        serial: "000683123456"          # probe serial; passed to flash drivers
        flash: { driver: west, runner: nrfutil }
        console: { driver: serial, port: /dev/serial/by-id/usb-SEGGER_J-Link_000683123456-if00, baud: 115200 }
        power: { driver: uhubctl, hub: "1-1", port: 3 }
    instruments:
      - { id: ppk2-a, kind: meter, driver: ppk2, wired_to: dut }
```

Station ids are qualified by the lab: `oakland-bench/nrf52-a`. `canary.image` is relative to
the inventory file.

A device may set `allow_protection_writes: true` to let images write debug-lock, option-byte or
eFuse settings, which the flash guardrails otherwise refuse
([security](security.md#boards-flash-guardrails)). Only for boards you're willing to lose.

## Drivers

| Capability | Driver | Settings |
| --- | --- | --- |
| power | `uhubctl` | `hub`, `port`, `sudo` (bool), `off_time` (seconds off in a power cycle, default 5; shorter can leave on-board probes such as the nRF DK J-Link booting in the wrong mode), `powers_console` (default true; false when the console's USB-serial bridge has its own power, like the FRDM-IMX93's debug port: the console then keeps reading through a power cycle, so the boot's first lines aren't missed) |
| power | `none` | No power control (station teardown resets instead) |
| flash | `west` | `runner` (`nrfutil`, `jlink`, `nrfjprog`, `pyocd`, `openocd`), `extra_args`; `serial` from the device |
| flash | `esptool` | `port` (see [Serial ports](#serial-ports)), `chip` (default `auto`), `baud`, `offset` (default `0x0`) |
| flash | `pyocd` | `target`; `serial` from the device |
| flash | `fastboot` | Linux boards whose U-Boot speaks fastboot (NXP i.MX, decision 0012): stops U-Boot's autoboot on the station's console, runs `fastboot <gadget>` and writes the eMMC with NXP's `uuu`. `usb` (uuu's USB path, from `uuu -lsusb`, to pick the board), `gadget` (U-Boot's USB controller, default 0), `mmc` (default 0), `bootloader` (default false: also write `imx-boot` to the eMMC's `boot0` and boot from it; a broken U-Boot needs serial download by hand), `timeout` (default 900), `device_timeout` (default 30). Needs `uuu` and its udev rule (`uuu -udev`) |
| flash | `recovery` | Linux boards whose U-Boot has no USB (decision 0012, amendment 1): stops U-Boot on the station's console, starts the recovery Linux (`jigworks-recovery`, see `examples/yocto-qemu`) from the eMMC's last blocks, and writes the disk image over SSH on its USB network link, then checks the `.bmap`'s ranges. `usb` (the bench host's USB path of the board's device port, e.g. `1-1.2`), `recovery_block` (first 512-byte block of the recovery FIT on the eMMC; images that would reach it are refused), `recovery_blocks` (blocks U-Boot reads, default `0x30000`), `mmc` (default 0), `device` (default `/dev/mmcblk0`), `timeout` (default 900). Needs `ssh` |
| console | `serial` | `port` (see [Serial ports](#serial-ports)), `baud` |
| gpio | `gpiod` | `chip` (default `gpiochip0`), `lines` (below). Linux, libgpiod v2 (`jigworks[hardware]` installs the bindings); the user needs access to `/dev/gpiochip*` (the `gpio` group on Raspberry Pi OS) |
| meter (instrument) | `ppk2` | `port` (default: the first PPK2; `usb:<serial>` works), `mode` (`ampere`, in series with the board's supply, default; or `source`, the PPK2 powers the board), `voltage` (source voltage, and the VDD level in ampere mode; default `3.0V`). Needs `ppk2-api` (`jigworks[hardware]`) |
| meter (instrument) | `ina219` | `shunt` (ohms, default 0.1, the module's own: too coarse for sleep currents; see the [bench guide](bench-guide.md#a-current-meter)), `bus` (I2C bus number, default 1), `address` (default `0x40`), `range` (`40mV`, `80mV`, `160mV`, `320mV` across the shunt; default `40mV`), `average` (conversions per reading, 1..128; default 1, at most ~1.9 kHz), `offset` (a current subtracted from every reading, like `3uA`: the chip's zero error, read with the board unpowered). Linux; needs `smbus2` (`jigworks[hardware]`) |
| any | `fake` | `board`, `state_dir`: scriptable fake for tests (see `station/drivers/fake.py`). gpio: `lines`, `echo` (`{out_line: in_line}`: the "firmware" copies one to the other), `echo_delay`. meter: the board state's `current` (or `currents` keyed by an image substring), 0 while off; `noise` |

### gpio

Bench-host lines wired to a device, named for the tests:

```yaml
    devices:
      - target: nrf52840dk/nrf52840
        gpio:
          driver: gpiod
          chip: gpiochip0
          lines:
            button: { line: 17, direction: out }                 # drives a board input
            led:    { line: 27, direction: in, bias: pull_down } # reads a board output
            nreset: { line: 22, direction: out, active_low: true, initial: 0 }
```

`direction` is `in` or `out`; `bias` (inputs) is `pull_up`, `pull_down` or `disabled`; `initial`
is an output's value when the station opens; `drive` (outputs) is `push_pull` (the default),
`open_drain` or `open_source`. An open-drain line only pulls low: the way to press a board's
button whose pin has a pull-up, and to stay out of a board running below the host's 3.3 V.
Lines are requested for the length of a job and released afterwards. A device with `gpio`
matches `requires: { gpio: true }`.

Tests call `t.dut.gpio.set(name, value)`, `get(name)` and `wait_edge(name, "rising" | "falling"
| "both", timeout)`. `set` returns when it started driving the line and `wait_edge` the kernel's timestamp of
the edge, both on the bench host's clock, so `wait_edge(...) - set(...)` is the board's response
time even through a remote agent. `wait_edge` sees an edge that came before it was called (after
the last `set`, or the last edge it returned); a missing edge is `edge_timeout`, the code's fault.

`dut_id` is board-intrinsic when the flash driver can read it (nRF FICR via `nrfjprog`, ESP32
eFuse MAC), otherwise the probe serial.

## Station states

`ready` → `leased` → `resetting` → `ready`. A station diagnosis or failed reset makes it
`suspect`; a suspect station runs its canary as soon as it's free (pass → `ready`, fail →
`quarantined`). Two failed canaries in a row, or a station-diagnosis rate above
`health.quarantine_threshold`, quarantines it. `jigworks lab requalify <station>` runs
`health.requalify_cycles` canary cycles that must all pass to return it to `ready`.

After every job and lease, a station with a canary is reflashed with it
(`health.reflash_after_job`); a failed reflash makes it `suspect`.
`jigworks lab drain <station>` takes a station out of scheduling (`drained`; a busy station
finishes its job or lease first) and `jigworks lab undrain` returns it.
`jigworks lab lease` holds a station for a person (`leased`) until they exit, their `--for` time
runs out, or the shell stops sending heartbeats.

## Serial ports

A `port` (serial console, esptool) can be:

| Form | Example | Notes |
| --- | --- | --- |
| `usb:<serial number>` | `usb:000683612121` | Any OS. The USB device's serial number (a J-Link's is printed on it and in `nrfutil device list`); resolved to the current device name every time it's opened, so it survives re-enumeration |
| `usb:<serial number>#<n>` | `usb:001050012345#1` | A device with several serial ports (an nRF5340 DK's J-Link has three): the `n`th, from 0, in interface order |
| A path | `/dev/serial/by-id/usb-SEGGER_J-Link_000683612121-if00` | Linux by-id names are stable too; macOS has no `/dev/serial/by-id`, and its `/dev/cu.usbmodem...` names depend on the USB port |
| A pyserial URL | `socket://bench:4000`, `rfc2217://bench:4000` | A console on the network |

`usb:` works on Linux and macOS alike, so one inventory can move between hosts. `jigworks lab
check` shows what each port resolved to.


### Meters

A meter is a station instrument, measuring the device named by `wired_to` (by default the dut):

```yaml
    instruments:
      - id: ppk2-a
        kind: meter
        driver: ppk2
        wired_to: dut
        mode: source
        voltage: 3.0V
```

The instrument's kind is also a label of the devices it measures (`meter: ppk2-a`), so a test
can require `{ meter: ppk2-a }`, or any value with a label of your own on the station.

Tests call `t.meter.sample(rate, duration)` (attached to the test as `meter-<n>.csv`; a `Series`
with `mean()`, `p99()`, `max()`, `min()`, `charge()`) or `t.meter.read(duration)`, a short
sample's mean, for monitors. The PPK2 samples at 100 kHz and averages down to the rate asked;
the INA219 reads at the rate asked, up to its conversion rate. A meter takes one acquisition at
a time: a monitor reading it waits while the phase samples it. No meter is `no_meter` (kind
`test`), a meter error `meter_failed` (`station`).
