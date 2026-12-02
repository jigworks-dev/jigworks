# Bench guide: a two-architecture lab on one host

The reference bench: one Linux host (a NUC or Raspberry Pi 5), two nRF52840 DKs, one ESP32-S3
DevKitC and a USB hub whose per-port power `uhubctl` can switch.

## Shopping list

| Item | Why |
| --- | --- |
| Linux host (Raspberry Pi 5 8 GB, or any x86 mini PC) | Runs Jigworks, west and the flash tools |
| 2× nRF52840 DK | Two of the same board so a lab failure can be retried on a sibling |
| 1× ESP32-S3 DevKitC | A second architecture and flash path (esptool) |
| A USB hub on [uhubctl's supported list](https://github.com/mvp/uhubctl#compatible-usb-hubs) that really switches per-port power | Power-cycle without relays. Most hubs don't; check the list for "ppps" |
| Short USB cables, two jumper wires | The demo's GPIO loopback (P0.03↔P0.04 on the DK, GPIO4↔GPIO5 on the ESP32-S3) |

## Host setup (Linux)

1. Zephyr: follow the [getting started guide](https://docs.zephyrproject.org/latest/develop/getting_started/index.html)
   (west workspace + Zephyr SDK). Note the SDK version for `defaults.toolchain`.
2. Nordic tools: install `nrfutil` and its `device` command, and SEGGER J-Link (proprietary,
   free download from SEGGER) for the DKs' on-board J-Link OB. `nrfjprog` is optional and lets
   Jigworks read the board-intrinsic FICR device ID.
3. `pip install "jigworks[hardware] @ git+https://github.com/jigworks-dev/jigworks"` (adds esptool and pyOCD); `apt install uhubctl qemu-system-arm`.
4. Permissions: add yourself to `dialout` (serial ports) and install the udev rules shipped by
   SEGGER and nrfutil. For uhubctl without root, add a udev rule for the hub, e.g.
   `SUBSYSTEM=="usb", ATTR{idVendor}=="<vid>", MODE="0666"` plus the per-port `disable` files
   (see uhubctl's README), or set `sudo: true` in the power driver with passwordless sudo for
   `uhubctl`.
5. Stop ModemManager (or tell it to ignore your boards): it grabs `ttyACM` ports.
6. Use `/dev/serial/by-id/...` console paths; `ttyACM0` changes on replug.

## Find the identifiers

```sh
nrfutil device list                 # DK serial numbers
ls -l /dev/serial/by-id/            # stable console paths
uhubctl                             # hub locations (e.g. 1-1) and port numbers
```

Write them into `lab/stations.yaml` (see the [example](../examples/zephyr-hil-demo/lab/stations.yaml))
and build the canary images ([how](../examples/zephyr-hil-demo/lab/canaries/README.md)).

## Verify

```sh
jigworks lab check -i lab           # self-checks, then power-cycle + canary on every station
jigworks run --only hardware -i lab
```

`jigworks lab check` explains the usual failures: missing tools, port permissions, ModemManager,
a hub uhubctl can't see.
