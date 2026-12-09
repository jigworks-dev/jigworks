# Bench guide: boards, tools and power switching on one Linux host

The reference bench: a Raspberry Pi 4 (Debian 13, aarch64), two nRF52840 DKs, two ESP32-C3
DevKitCs and a VIA VL817 USB hub whose per-port power `uhubctl` can switch. Any Linux host
works; x86 needs nothing different.

## Shopping list

| Item | Why |
| --- | --- |
| Linux host (Raspberry Pi 4/5 with 4 GB+, or any x86 mini PC) | Runs Jigworks, west and the flash tools |
| Two of each board type (e.g. 2× nRF52840 DK, 2× ESP32-C3 DevKitC) | A lab failure is retried on the sibling |
| A USB hub that really switches per-port power (uhubctl "ppps") | Power-cycle boards without relays. Most hubs don't; see below |
| Short USB data cables, two jumper wires | The demo's GPIO loopback (P0.03↔P0.04 on the DK) |
| Optional: a current meter (Nordic PPK2, or an INA219 module with a 10 Ω shunt) | Idle-current tests and power gates; see [A current meter](#a-current-meter) |

## Host setup (Linux)

1. **Zephyr.** Follow the [getting started guide](https://docs.zephyrproject.org/latest/develop/getting_started/index.html)
    (west workspace, Python venv, Zephyr SDK). Note the SDK version: `jigworks init` pins it as
    `defaults.toolchain`. Install Jigworks **into the same venv as west**. An app outside the
    workspace needs `export ZEPHYR_BASE=<workspace>/zephyr`; `jigworks check` tells you if so.
2. **nRF DKs.**
     * [nrfutil](https://www.nordicsemi.com/Products/Development-tools/nRF-Util) and its device
       command: `nrfutil install device`.
     * SEGGER J-Link: download the `.deb` for your architecture from segger.com **in a browser**
       (the download needs a license click; `wget` gets an HTML page that `apt` rejects with
       "Invalid archive signature"), then `sudo apt install ./JLink_Linux_*.deb`.
     * `nrfjprog` is optional (lets Jigworks read the chip's FICR device ID).
     * **nRF5340 DK:** new chips ship with AP-Protect on, so nothing flashes until it's unlocked
       once with `nrfutil device recover --serial-number <J-Link serial>` (it erases the chip; a
       flash fails with that hint until then). Its application core's console is the J-Link's
       third serial port (`...-if04`), not the first.
3. **ESP32 DevKitC.** Nothing beyond `jigworks[hardware]` (it brings esptool). The board's
    USB-UART is shared by flashing and the console; Jigworks hands the port between them, and the
    console opens with DTR/RTS released (`dtr: false, rts: false`, written by `jigworks init`)
    so opening it doesn't reset the chip.
4. **Packages.** `sudo apt install uhubctl qemu-system-arm`. Debian installs `uhubctl` in
    `/usr/sbin`; Jigworks looks there too.
5. **Permissions.** `sudo usermod -aG dialout $USER` (log out and in) for serial ports, plus the
    udev rules shipped with J-Link and nrfutil.
6. **ModemManager** grabs new `ttyACM` ports (the DKs' consoles) for a few seconds:
    `sudo systemctl disable --now ModemManager`, or tell it to ignore your boards.
7. **aarch64 hosts:** Zephyr's `native_sim` board is 32-bit by default; use
    `native_sim/native/64` for host unit tests (as the example does).

### CMSIS-DAP probes (pyOCD: NXP MCU-Link, DAPLink, ...)

`pip install 'jigworks[pyocd]'`, then the device pack for your part (`pyocd pack install
mcxa153`; `pyocd list --targets` shows what's installed). Linux only lets root open the probe
until a udev rule says otherwise; this one covers NXP's MCU-Link (USB vendor `1fc9`) for the
`plugdev` group:

```sh
sudo tee /etc/udev/rules.d/50-cmsis-dap.rules <<'EOF'
SUBSYSTEM=="usb", ATTR{idVendor}=="1fc9", MODE="0660", GROUP="plugdev"
KERNEL=="hidraw*", ATTRS{idVendor}=="1fc9", MODE="0660", GROUP="plugdev"
EOF
sudo udevadm control --reload && sudo udevadm trigger
```

(pyOCD's own `udev/` rules cover many more vendors.) `jigworks lab check` reports
"probe ... not visible to pyocd" until the probe can be opened.

## USB hub power switching

Power switching lets Jigworks power-cycle a board before each test, switch off a board that
misbehaves, and recover a wedged USB-serial chip. Without it, set `power: { driver: none }`.

* **The hub.** It must switch each port separately: on [uhubctl's list](https://github.com/mvp/uhubctl#compatible-usb-hubs)
  look for "ppps", and check by switching a port off (`sudo uhubctl -l <hub> -p <port> -a off`):
  the board's LEDs must go dark. The VIA VL817 (USB IDs `2109:2817` / `2109:0817`) works.
  A Raspberry Pi 4's own ports switch only all together,
  so don't use them for switched boards.
* **Permissions without root.** Linux powers a port straight back on unless the port's sysfs
  `disable` file is written too, so the hub's device and those files must be writable.
  `jigworks init` prints the rule for your hub when it's needed; for the VL817 it is:

  ```
  # /etc/udev/rules.d/52-jigworks-uhubctl.rules
  SUBSYSTEM=="usb", DRIVER=="usb", ATTR{idVendor}=="2109", ATTR{idProduct}=="2817|0817", MODE="0664", GROUP="dialout"
  SUBSYSTEM=="usb", DRIVER=="hub", ATTRS{idVendor}=="2109", ATTRS{idProduct}=="2817|0817", RUN+="/bin/sh -c \"chown -f root:dialout $sys$devpath/*-port*/disable; chmod -f 660 $sys$devpath/*-port*/disable\""
  ```

  Then `sudo udevadm control --reload && sudo udevadm trigger` and replug the hub.
* **Hubs inside hubs.** A 7-port hub is often two 4-port chips (`1-1.2` and `1-1.2.4`); the
  port numbers printed on the case don't match the logical ports `uhubctl` uses.
  `tests/bench/unplug_guided.py --map-labels` maps them by switching each board off in turn.
* **Off time.** Power cycles keep a port off 5 s by default (`off_time`): an nRF52840 DK's J-Link
  needs that long, or it comes back without its serial port.
* **A dead port.** If a port stops enumerating anything (`dmesg`: "device not accepting address,
  error -71"), Linux retries forever and stalls requests to the whole hub. Jigworks switches such
  a port off and reports `port_not_enumerating`; move the board to another port.

## Find the identifiers

`jigworks init --board <board>` finds them for every board plugged in (Linux) and writes
`lab/stations.yaml`. Boards on hub ports that are switched off aren't visible: `init` lists such
ports; switch them on (`uhubctl -a on -l <hub> -p <port>`) and run it again with `--force`.
By hand:

```sh
nrfutil device list                 # DK serial numbers
ls -l /dev/serial/by-id/            # stable console paths (ttyACM0 changes on replug)
uhubctl                             # hub locations (e.g. 1-1.2) and port numbers
```

See the [inventory format](inventory-format.md) and the
[example](https://github.com/jigworks-dev/jigworks/blob/main/examples/zephyr-hil-demo/lab/stations.yaml). Canary images, so Jigworks can tell a
bad board from bad code: [how](https://github.com/jigworks-dev/jigworks/blob/main/examples/zephyr-hil-demo/lab/canaries/README.md).

## Verify

```sh
jigworks lab check                  # self-checks; with canaries, power-cycle + canary per station
jigworks run --only hardware
```

`jigworks lab check` explains the usual failures: missing tools, port permissions, ModemManager,
a hub uhubctl can't see. It also switches each board's power off and on to prove the hub port in
the inventory powers *that* board (its console port must go away and come back). Run it after
moving or recabling the bench: a swapped cable otherwise goes unnoticed while every power cycle
hits the wrong board. `--no-wiring` skips this.

## A current meter

Idle-current tests (the demo's `tests/hil/power.py`) need a meter in series with the board's
supply. A Nordic PPK2 needs no preparation (`driver: ppk2`). An INA219 module on the bench
host's I2C bus is the cheap alternative (`driver: ina219`), with two changes:

* **Swap the shunt.** The INA219 measures the voltage across its shunt resistor in 10 µV steps.
  Modules ship with 0.1 Ω (marked `R100`): 100 µA steps, blind to sleep currents. Replace it
  with 10 Ω (1 µA steps, up to 4 mA on the 40 mV range) and set `shunt: 10` in the inventory.
  When the board draws more (boot, radio), the reading clips at the range's top and the shunt
  drops more voltage (150 mV at 15 mA), which the nRF52840 tolerates.
* **Enable I2C on the host.** On Raspberry Pi OS: `sudo raspi-config nonint do_i2c 0`, then
  `ls /dev/i2c-1`. The user running Jigworks needs to be in the `i2c` group.

Wiring an nRF52840 DK (check the DK user guide's "Current measurement" section for your
board revision):

1. **Cut SB40**, the solder bridge that shorts **P22** (the nRF `VDD` current-measurement
    header; P23 is `VDDH`). Unplugged, score the thin track between its pads. Check from P22's
    pins, not the pads: powered and with nothing on P22, the voltage across them should be
    about 3 V (0 V means the track still conducts), and the nRF won't boot.
2. **Find the supply side.** Measure each P22 pin to ground; the one at about 3 V goes to
    `VIN+`, the other to `VIN-`. Backwards does no harm: the meter reads negative.
3. **The chip side.** `VCC`, `GND`, `SDA`, `SCL` go to the Pi's pins 1 (3.3 V), 6, 3 (GPIO2)
    and 5 (GPIO3). These modules print labels above and below alternate pins, so SDA and SCL
    are easy to swap; if `i2cdetect -y 1` (from `i2c-tools`) shows nothing at `40`, try that
    first. The DK and the module already share ground through the DK's USB cable.
4. **Switches:** SW9 (nRF power source) on `VDD`, SW10 off, SW6 on `DEFAULT`. `nRF ONLY` gives
    the lowest readings but switches off the on-board debugger, so nothing can flash the board
    or read its console.

With SB40 cut the nRF gets no power unless P22 is bridged, by the meter or a jumper.

**Zero the meter.** The INA219's zero error is up to 100 µV across the shunt, 10 µA at 10 Ω:
a lot against a sleep-current limit. Read the meter with the board's hub port off (it should
read 0) and put that reading in `offset`, which is subtracted from every sample.

```yaml
    instruments:
      - { id: ina-a, kind: meter, driver: ina219, wired_to: dut, shunt: 10, offset: 3uA }
```

`jigworks lab check` reads the chip back and reports its resolution, range and offset.

## Wiring a button and an LED

The demo's `response` test (`tests/hil/response.py`) presses a board's button from the bench
host and times its LED, with two wires from the host's GPIO header. On an nRF52840 DK and a
Raspberry Pi:

| Pi | DK | |
| --- | --- | --- |
| pin 11 (GPIO17) | P0.11 (button 1) | open-drain: the Pi pulls it low, the nRF's pull-up raises it |
| pin 13 (GPIO27) | P0.13 (LED 1) | the nRF drives it, low when lit |

The DK's USB cable already joins the grounds. On the station's device:

```yaml
        gpio:
          driver: gpiod
          chip: gpiochip0
          lines:
            button: { line: 17, direction: out, active_low: true, drive: open_drain }
            led:    { line: 27, direction: in, active_low: true }
```

The user running Jigworks needs to be in the `gpio` group. `gpioinfo` (from `gpiod`) shows the
lines as `jigworks` while a job holds them.

The DK's headers also carry **P1.11** and **P1.13**, which are easy to mistake for P0.11 and P0.13.
Wires on those (or one row off on the Pi) fail as `no both edge on led`. To check the wiring,
run `button_echo on` on the board's console, then read both Pi lines with the Pi's pull-down:
`gpioget -b pull-down -c gpiochip0 17 27` (libgpiod 2). Both read `active` when the wiring is
right: the nRF's pull-up holds the button line high, and it drives the LED line high while LED 1
is off. If a line reads `inactive`, it isn't on that pin. If the wires are swapped, swap the two
`line:` numbers rather than the wires. On an nRF52840 DK and a Pi 4 the test measures about
60 µs, press to LED.

## Run the daemon as a service

A user unit keeps the daemon running across logouts and reboots. Save as
`~/.config/systemd/user/jigworks.service` (adjust the paths to your venv and Zephyr):

```ini
[Unit]
Description=Jigworks daemon
After=network-online.target

[Service]
Environment=ZEPHYR_BASE=%h/zephyrproject/zephyr
# Pin the SDK when several are installed (otherwise CMake's package registry picks one)
Environment=ZEPHYR_SDK_INSTALL_DIR=%h/zephyr-sdk-0.17.2
# ESP-IDF projects: where ESP-IDF is (the default is ~/esp/esp-idf); export.sh isn't needed
Environment=IDF_PATH=%h/esp/esp-idf
# Secrets referenced as env:NAME in config.yaml, one per line, mode 0600:
EnvironmentFile=-%h/.config/jigworks/secrets.env
# Tools west runs (nrfutil, JLink) must be on this PATH; the unit doesn't read your shell profile
Environment=PATH=%h/.local/bin:%h/venv/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=%h/venv/bin/jigworks daemon
Restart=on-failure
TimeoutStopSec=60

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now jigworks
sudo loginctl enable-linger $USER      # start at boot, without a login
journalctl --user-unit jigworks -f   # needs the adm or systemd-journal group
```

`systemctl --user stop jigworks` sends SIGTERM, which the daemon handles like Ctrl-C.

## Bench drills

`tests/bench/` has the scripts used to verify the reference bench: `soak.sh` (N consecutive
runs), `power_drill.py` (power cuts mid-test) and `unplug_guided.py` (guided cable pulls). See
[tests/bench/unplug_drill.md](https://github.com/jigworks-dev/jigworks/blob/main/tests/bench/unplug_drill.md).
