# Jigworks on macOS

Linux is the reference platform (the bench guide targets a Raspberry Pi). macOS works as a
**coordinator** today and as a **bench host** with the caveats below. CI runs the whole test suite
on macOS.

## What's verified

On an Apple-silicon MacBook (macOS 27), with a Raspberry Pi 4 running `jigworks agent`:

* `jigworks daemon` with the TCP API; an agent on the Pi registering over the LAN.
* Leasing a Pi board from the Mac: power cycle, flash, boot banner, console send/expect, reset,
  device id (a reset-to-banner round trip takes about 1.8 s).
* Canaries and requalification through the agent; the agent-freeze drill (see
  [remote-agent.md](remote-agent.md)).
* Building the firmware on the Mac and testing it on the Pi's boards: the 20-run soak (see
  [remote-agent.md](remote-agent.md)).
* The Unix socket: macOS limits its path to 104 bytes, so a long `--home` puts the socket under
  `/tmp` (handled).

## Gaps, and what closes them

| Gap | Today | To support it |
| --- | --- | --- |
| Building Zephyr firmware | Works: Zephyr SDK 1.0.1 (`west sdk install -t arm-zephyr-eabi`: the minimal bundle plus the ARM toolchain; no macOS host tools yet) and a Zephyr 4.5 west workspace; a blinky for the nRF52840 DK builds in about 8 s | With Homebrew's CMake 4, Zephyr 4.2 fails unless `ZEPHYR_TOOLCHAIN_VARIANT` is set; Jigworks now sets it to `zephyr` for west builds when it's unset |
| Emulated tests (QEMU) | The Zephyr SDK ships QEMU for Linux only | `brew install qemu`; Jigworks finds `qemu-system-*` on `PATH` |
| Stable console port names | Done: `port: usb:<serial number>` resolves through pyserial on macOS and Linux (macOS has no `/dev/serial/by-id`) | Verified on the Pi's J-Links; on a Mac with a board attached, not yet |
| `jigworks init` board detection | Linux only (reads sysfs) | The same detection through pyserial's port list (VID, PID, serial number): planned |
| USB hub power (`uhubctl`) | Verified (Dec 2026, uhubctl 2.6.0, macOS 13, a VIA VL817 hub): `brew install uhubctl`, no root needed. Hubs are named from macOS's location IDs (`20-1.3`, not Linux's `1-1.3`): read them from `uhubctl`. Power really goes off, but macOS keeps the device (and its `/dev/cu.*`) while the port is off and replaces it when power returns. Jigworks tells the new device from the old by its IORegistry id: the console reattaches to the new one after a power cycle, and `jigworks lab check --wiring` passes when the device is replaced. No Linux sysfs fallback for a port stuck in enumeration | A drill on a macOS bench host |
| Running as a service | The bench guide covers systemd only | A launchd agent (`~/Library/LaunchAgents`), with `caffeinate`/`pmset` so the Mac doesn't sleep: an agent that sleeps is a lost agent |
| Application firewall | Off on the reference Mac | When on, allow incoming connections for the Python running the daemon or agent |
| Port permission hints | The console's hint is platform-specific now; uhubctl's still mentions udev | Platform-specific hints everywhere |

Probes and flash tools: SEGGER J-Link and `nrfutil` have macOS (arm64) builds; `nrfjprog` does
not (Nordic deprecated it; use `nrfutil`). `esptool` and `pyocd` are Python and work.
