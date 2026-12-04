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
* The Unix socket: macOS limits its path to 104 bytes, so a long `--home` puts the socket under
  `/tmp` (handled).

## Gaps, and what closes them

| Gap | Today | To support it |
| --- | --- | --- |
| Building Zephyr firmware | Needs the Zephyr SDK and a west workspace on the Mac, as on Linux (the SDK has macOS builds) | Nothing in Jigworks; install them. Not yet tried on the reference Mac |
| Emulated tests (QEMU) | The Zephyr SDK ships QEMU for Linux only | `brew install qemu`; Jigworks finds `qemu-system-*` on `PATH` |
| Stable console port names | There's no `/dev/serial/by-id` on macOS; ports are `/dev/cu.usbmodem<…>` | Name ports by USB serial number (resolved with pyserial, on both OSes): planned |
| `jigworks init` board detection | Linux only (reads sysfs) | The same detection through pyserial's port list (VID, PID, serial number): planned |
| USB hub power (`uhubctl`) | `brew install uhubctl`; works with hubs uhubctl supports, without the Linux sysfs fallback for a port stuck in enumeration | Verify on a hub; until then prefer a Linux bench host |
| Running as a service | The bench guide covers systemd only | A launchd agent (`~/Library/LaunchAgents`), with `caffeinate`/`pmset` so the Mac doesn't sleep: an agent that sleeps is a lost agent |
| Application firewall | Off on the reference Mac | When on, allow incoming connections for the Python running the daemon or agent |
| Port permission hints | Error text mentions the Linux `dialout` group and udev rules | Platform-specific hints |

Probes and flash tools: SEGGER J-Link and `nrfutil` have macOS (arm64) builds; `nrfjprog` does
not (Nordic deprecated it; use `nrfutil`). `esptool` and `pyocd` are Python and work.
