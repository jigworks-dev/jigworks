# 0012 · Linux stations: the FRDM-IMX93 on eMMC, NXP's BSP, images written over USB

Status: accepted by the maintainer (Dec 11 2026): NXP's `meta-imx` BSP, the eMMC written over
USB through U-Boot, and the NXP EULA left to each build machine's owner (section 2), accepted
for homelab. Open questions below are answered as the work reaches them. Builds on [0011](0011-yocto.md) (Yocto) and amends it
(its open question 3), amends D32 and criterion 2 of the [Phase 2b plan](../phase2b_plan.md),
adds D38 and settles milestone M6.

*Amendment 1, accepted by the maintainer (Dec 11 2026):* this FRDM's U-Boot can't use USB at all (a dead I2C bus,
open question 4), so its eMMC is written by a recovery Linux at the end of the eMMC instead
(section 3a). The `fastboot` driver stays, for boards whose U-Boot has USB.

## Context

M6 adds Linux stations: a board that boots an image Jigworks built, through a fixed boot
sequence, with every lab failure diagnosed as the station's (criterion 6) and lease reuse
(criterion 7, D33). The plan assumed a Raspberry Pi 4 as the board and an SDWire (USB SD mux)
to write its card (D32). Neither is on the bench: the only Pi 4 is the bench host, and there is
no SDWire.

There is an NXP FRDM-IMX93 on the Beelink (0011's context), set to boot from its eMMC, which may
be rewritten freely. What the bench shows of it (Dec 11 2026):

* Its debug USB-C (P16, a CH342F) is on the Beelink's switchable hub (`1-1.3`, port 1): two
  UARTs, `…USB_Dual_Serial_5B6D004166-if00` (Cortex-A55, the Linux console) and `-if02`
  (Cortex-M33). Both were silent at 115200 when read, with a carriage return sent.
* Its power comes only through P1, a USB-C PD input (5 to 20 V; the board's user manual).
  Switching the debug port's hub port powers the CH342, not the board (open question 1).
* Its USB-C OTG port (P2) wasn't seen; it enumerates only in serial download or fastboot.
* SW1 is set to eMMC boot. The maintainer agreed it stays there.

NXP's own BSP is now on the Yocto release the example uses: `meta-imx` has branches for
wrynose (6.0), the newest release `imx-6.18.54-2.2.0` (Dec 4 2026) pins every layer at
`yocto-6.0.4`. When 0011 was accepted NXP's release the board ran was on whinlatter, which is
why 0011 chose the community BSP (meta-freescale) alone. `meta-imx-bsp` builds on
`meta-freescale` and adds NXP's kernel (`linux-imx` 6.18), U-Boot (`u-boot-imx`) and firmware:
what NXP tests and documents for this board, fastboot and `uuu` included.

## Proposal

### 1. The image: NXP's release, as a kas file

The Yocto example gains a second build, its own kas file (`kas/frdm-imx93.yml`), so the
`qemuarm64` build and its sstate stay untouched by NXP's bbappends:

* Layers and commits from NXP's manifest `imx-6.18.54-2.2.0.xml`: bitbake, openembedded-core
  and meta-yocto at `yocto-6.0.4`, the meta-openembedded layers `meta-imx-bsp` needs,
  `meta-freescale`, and `meta-imx/meta-imx-bsp`. Not `meta-imx-sdk` (Qt, Chromium, Flutter,
  Matter). The kas lock records them as for any build (D37).
* Machine `imx93-11x11-lpddr4x-frdm`; the same `core-image-minimal` with the ptest packages and
  an SSH server as the QEMU image.
* Artifacts: the root filesystem `.wic.zst` (and its `.bmap`), the boot image
  `imx-boot-…-flash_singleboot` and the testdata.

A newer NXP release is a change to that kas file's commits, reviewed like any other.

### 2. NXP's EULA: accepted by the build machine's owner, never by a plan

NXP's i.MX firmware (DDR training, EdgeLock enclave) is under the NXP binary EULA; the build
stops unless `ACCEPT_FSL_EULA = "1"`. A plan in a public repository must not accept it for
whoever runs it. So:

* `config.yaml` gains `builds: { accept_licenses: [fsl-eula] }`, set by the machine's owner.
  Jigworks adds `ACCEPT_FSL_EULA = "1"` to the build's kas overlay only on a machine that has
  it, and records that it did.
* Without it, a build that needs it fails before bitbake with `license_not_accepted` (setup
  kind: the machine's config, not the code), naming the license and the setting. `jigworks
  check` warns when a plan's build will need it.
* The homelab's config accepts it (the maintainer agreed, Dec 11 2026).

### 3. Writing the eMMC: U-Boot's fastboot over USB (D38)

A new `flash` driver for Linux boards, `fastboot`:

1. Power the board on, wait for U-Boot's banner on the console and stop autoboot
   (`bootloader_timeout` if neither comes).
2. At the `=> ` prompt, `fastboot 0`: the board appears on P2 as a fastboot device.
3. On the bench host, NXP's `uuu` writes the root filesystem to the eMMC's user area
   (`FB: flash -raw2sparse all <image>`; `uuu` takes `.zst`). A failed or short write is
   `image_write_failed`.
4. Reset; the boot sequence (section 4) checks the result.

The boot image (U-Boot, in the eMMC's `boot0` hardware partition) is written only when a
station's config asks for it (`flash: { bootloader: true }`), never by default. A test that
breaks the root filesystem leaves U-Boot working, so the next write still works.

Recovery when U-Boot itself is broken needs serial download: SW1 to `0001` by hand, then
`uuu -b emmc_all`. Whether the i.MX93's boot ROM falls back to serial download by itself when
`boot0` holds no valid image (which would make recovery unattended) is open question 3.

`ums` (U-Boot exposing the eMMC as a USB disk) also works, but needs write access to a block
device on the bench host; fastboot needs only a USB device (a udev rule for NXP's IDs, like
`52-jigworks-uhubctl.rules`).

### 3a. Amendment 1: a recovery Linux writes the eMMC (accepted, Dec 11 2026)

For boards whose U-Boot has no USB (this FRDM, open question 4), a second flash driver,
`recovery`, writes the eMMC from a small Linux that U-Boot starts from the eMMC itself:

1. **The recovery image.** A FIT image (NXP's kernel, the board's device tree, a busybox
   initramfs with `dropbear`) built by the example alongside the test image: a small layer in
   `examples/yocto-qemu` with one image recipe, so it is built and versioned as the test image
   is, under the same EULA setting. Its init switches P2 to device mode (as above), starts a USB
   Ethernet gadget (CDC NCM, MAC addresses fixed in the image) and `dropbear` with the station's
   key, and prints `JW-RECOVERY-READY` on the console.
2. **Where it lives.** A raw region at the *end* of the eMMC's user area (the last 256 MiB),
   outside every partition. A test image is written from the start of the eMMC, so it never
   reaches it; the driver refuses an image whose size (its `.bmap`'s `ImageSize`, ~1 GiB for
   core-image-minimal) would (`bad_config`). The region is written once from the board's
   running Linux with the maintainer's OK, as `boot0` was, and afterwards by the driver itself
   (from the recovery Linux) when the recovery artifact changes.
3. **Starting it.** The driver stops U-Boot (section 4's sequence), then at `=> `: `mmc dev 0;
   mmc read ${loadaddr} <first block> <blocks>; bootm ${loadaddr}`. Nothing is stored in
   U-Boot's environment: a power cycle without the driver boots the test image as before.
4. **The link.** The Beelink side needs no configuration: the gadget's interface comes up with an
   IPv6 link-local address (seen Dec 11 2026, NetworkManager), and the driver finds it by the
   board's USB path (`usb: 1-1.2`, the station's P2 port) and reaches the board at the
   link-local address derived from the image's fixed MAC (`fe80::…%<interface>`). No route, no
   DHCP, no change to the Beelink's network config. If an interface isn't brought up by the
   host, a static address is the fallback, with the maintainer's OK.
5. **The write.** Over SSH: the image streamed, decompressed on the board, `dd` to
   `/dev/mmcblk0` with `conv=fsync`, only the `.bmap`'s mapped ranges when a `.bmap` is there
   (82 MB of the 1 GiB image). Then the written ranges are read back and hashed on the board
   against the `.bmap`'s checksums. A failure is `image_write_failed`; the recovery Linux not
   answering is `recovery_timeout`; both station kind.
6. **Then** a power cycle, and section 4's boot sequence checks the test image, as after
   fastboot.

The same link carries SSH to the *test* image (open question 2) when that image runs the same
gadget setup (a `jigworks-usbnet` package in the example's test image).

What this costs: one more artifact per board (the recovery image, ~20 MB), ~1 min per write
(boot into recovery, ~82 MB over USB 2), and a bootstrap write with the maintainer's OK. What it
gains: it works whatever U-Boot's USB does, on any board whose Linux has a USB device port, and
the bootloader in `boot0` is never touched by a test.

### 4. The boot sequence and its diagnoses

One state machine for Linux stations, recorded as phases (as `ptest`'s boot is):

| State | Waits for | On timeout or error |
| --- | --- | --- |
| off → bootloader | U-Boot's banner, then `=> ` | `bootloader_timeout` |
| bootloader → kernel | `Linux version` | `bootloader_timeout` (`kernel_timeout` without a bootloader stage: QEMU) |
| kernel → login | `login:`; `Kernel panic` at any point | `login_timeout`, `kernel_panic` |
| (any, after the kernel) | U-Boot's banner again: the board restarted | `unexpected_reset` |
| login → shell | a prompt after `root` | `shell_timeout` (as `ptest` already named it) |
| shell → network | SSH answering | `ssh_unreachable` (a board's link missing: `network_setup_failed`) |

All are station kind: `broken`, never `failed` (criterion 6). The canary runs the sequence on a
known-good image. `ptest`'s QEMU boot (0011) becomes this machine's first user, so both boot
the same way. *Built in step 2 (`station/linux.py`), Dec 11 2026.*

### 5. The shell driver

Commands and file transfer, over the console first (as `ptest` in QEMU does) and over SSH when
the station has a network (`shell: { ssh: … }`). `ptest` runs over either; `oeqa` needs SSH
(section 6).

### 6. Tests on the board

* `ptest` with `variant: frdm` (or any Linux station) runs on the bench agent: write the image,
  boot, run `ptest-runner`, as in QEMU.
* `oeqa` on hardware uses Yocto's `testexport`: the build exports the tests and their data
  (an artifact), and the bench agent runs them against the board over SSH
  (`TEST_TARGET_IP`), with no work dir there. That keeps the build agent (homelab) and the
  bench (Beelink) separate.
  *Built Dec 12 2026:* the agent forwards a local port to the board's SSH and `oe-test`
  targets `127.0.0.1:<port>`. oeqa builds scp targets as `user@ip:path`, which an IPv6
  address breaks, and ssh refuses a bracketed one; so the board's link-local address can't
  be given directly. The cost: oeqa skips its ping test for a localhost target (as it does
  under QEMU's user-mode network). An IPv4 address on the USB link (the board serving DHCP,
  or a host profile) would test ping too; not needed yet.

### 7. Known-good image and lease reuse (D33)

Every Linux station names a known-good image (an artifact digest). Teardown writes it back
unless the run's last job sharing the lease (`share_lease: true`) ended without failure, in
which case the next lease may skip the write when it needs the same image. The writes are
counted in the record (criterion 7).

## Steps (milestone M6)

1. **The image.** `kas/frdm-imx93.yml` from NXP's manifest, the EULA setting (section 2), the
   build on homelab. Done when the example builds both machines on homelab.
2. **Boot sequence and shell driver** (sections 4, 5), on fakes: a console script per
   failure. Done when each diagnosis has a test.
3. **The fastboot driver** (section 3) and the station on the Beelink: `uuu` and the udev rule
   there, P2 cabled. *Driver built Dec 11 2026 (0055e2d); this FRDM can't use it (open
   question 4).* Amendment 1 replaces the rest of this step for the FRDM:
   * 3a. The recovery image in the example (section 3a, 1) and the `jigworks-usbnet` package.
     *Done Dec 11 2026:* `jigworks-recovery-<machine>.itb`, 44 MB (36 MB of it the kernel).
   * 3b. The `recovery` flash driver, on fakes: a scripted U-Boot and recovery console, a fake
     SSH. Done when each failure (`recovery_timeout`, `image_write_failed`, an image too large)
     has a test. *Done Dec 11 2026.* The write is the whole image, decompressed on the board
     (~1 GiB for core-image-minimal); the `.bmap` is used to check it. Writing only its mapped
     ranges is for later.
   * 3c. Bootstrap (the recovery region written once, with the maintainer's OK) and the FRDM
     station on the Beelink. Done when Jigworks writes and boots the board unattended.
     *Done Dec 11 2026:* recovery FIT at block 60547072 (last 256 MiB); station
     `my-bench/frdm-imx93-a`. Unattended: U-Boot to recovery Linux 8 s, write 11 s
     (1 GiB, zstd decompressed on the board), check 1.3 s, then our image to a shell in 34 s.
     Found on the way: the initramfs needs its mount points made; P2's role must go through
     `none` to `device`; the last `.bmap` range ends mid-block; and SSH must wait for the
     bench host's link-local address on the new interface.
4. **Tests on the board**: `ptest`, then `oeqa` through testexport. Done when both pass on the
   board in a nightly (criterion 2's hardware half).
5. **Known-good image, lease reuse, drills**: power cut mid-write, mid-boot; a broken root
   filesystem; the network unplugged. Done when each ends `broken` with its diagnosis and the
   station returns to ready.
   *Drills done Dec 11 2026* (on the FRDM through the Beelink; the cuts by uhubctl, P1 for
   power and P2's VBUS for the link; `oeqa-frdm` as the test). Each ended with attempt 1
   `broken` and a station diagnosis; the station went suspect or, cut again, quarantined, and
   requalified to ready (3 canary cycles):

   | Drill | Diagnosis | Found and fixed |
   | --- | --- | --- |
   | Power cut 4 s into the write (×4) | `image_write_failed` within 25 s; retried and passed | `ssh` waited 15 min on the dead connection (keepalives); the error quoted the board's last words, not the lost connection |
   | Power cut 3 s into the test image's kernel (×2) | `unexpected_reset` | The second boot's login prompt was taken for the first's, and the test **passed**. Then, the fix's own bug: a remote board's console still held the write's U-Boot and kernel, so every write read as a reset; a boot now reads only what follows its power-on |
   | Root filesystem's superblock zeroed | `kernel_panic` (VFS: unable to mount root fs) | — |
   | USB link off right after login, 2 min | `network_setup_failed` | Named `recovery_timeout` (the write's link wait) |

   Not reproduced: once, a requalify right after a quarantine found the board's serial port
   busy on the Beelink; a second's-resolution log of the port's holders on the next drill
   showed only the agent, released before the lease ended. Lease reuse (`share_lease`) is not
   built yet: step 5 is done but for it.

## Open questions

1. **Power.** *Answered (Dec 11 2026):* P1 is cabled to the Beelink's hub (a Plugable
   USBC-HUB7BC: two VIA VL817 hubs, 5 V BC 1.2 ports), `1-1.3` port 4. P1 accepts 5 V/3 A, the
   board boots on it, and cycling that port with `uhubctl` reboots the board (U-Boot SPL on the
   console). So the station's power is `uhubctl`, as the DKs'; no PD switching needed.
2. **Network for SSH.** *Changed (Dec 11 2026): no spare Ethernet cable on the bench.*
   Proposed now: USB Ethernet from the board on P2 once Linux runs (a USB gadget; P2 carries
   fastboot only in U-Boot, so they don't overlap), link-local addresses, no route beyond (a
   change to the Beelink's network config, with the maintainer's OK). The Ethernet cable stays
   the alternative.
3. **Unattended recovery.** Does the i.MX93's boot ROM enter serial download when `boot0` has
   no valid image, with SW1 at eMMC boot? To confirm in the i.MX93 reference manual (chipdocs).
   If yes, the canary can repair a broken bootloader itself; if no, it's a manual step,
   diagnosed as `bootloader_timeout`.
4. **The board's U-Boot can't use USB.** Found Dec 11 2026: the U-Boot the board came with (a
   Yocto build of 2025.04, `bootflow scan`) fails `fastboot` and `ums` on either controller
   (`Failed to initialize board for USB`, -19). NXP's U-Boot for the FRDM supports fastboot
   on P2 (NXP's `uuu` flashes the board through it). The maintainer agreed (Dec 11 2026) to
   write NXP's boot image from the example's build once, from the running Linux on the board;
   if NXP's U-Boot then didn't start, SW1 would have to be set to serial download by hand.

   How the board boots today (read from Linux, Dec 11 2026): its eMMC's boot partitions are
   off (`PARTITION_CONFIG` 0x00), `boot0` and `boot1` are empty, and U-Boot is in the user area
   at 32 KB, where a `.wic` puts it, so writing a `.wic` replaces the bootloader too. NXP's
   `uuu emmc_all` instead writes the `.wic` to the user area, the bootloader to `boot0` (offset
   0 on i.MX9, per u-boot-imx's `bootloader_mmc_offset`) and boots from `boot0` (`mmc partconf
   0 <emmc_ack, 0 here> 1 0`). Jigworks does the same: NXP's `imx-boot` into `boot0`, then `mmc
   bootpart enable 1 0 /dev/mmcblk0` from Linux. Tests' `.wic` writes then leave the U-Boot in
   use alone (section 3); `mmc bootpart enable 0 0` goes back to the user area's.

   *Found after writing it (Dec 11 2026):* NXP's U-Boot boots from `boot0`, and fails USB in the
   same way. The cause is the board, not U-Boot: I2C bus 3 (`i2c@42530000`) answers nothing in
   U-Boot *or* Linux (`tcpci 2-0050` and `rtc-pcf2127 2-0053` fail to probe with -110, `i2cget`
   times out), with nothing plugged into the board. That bus carries the USB-C controller
   (PTN5110), without which U-Boot won't start USB on either port, and Linux leaves P2's role
   `none`. Linux *can* use P2 with its role set by hand (`echo device >
   /sys/class/usb_role/ci_hdrc.0-role-switch/role`, then `g_ether`): the Beelink saw the
   gadget and gave it an IPv6 link-local address. Hence amendment 1 (section 3a).
5. **`uuu` on the Beelink.** *Answered:* Ubuntu 26.04's `uuu` 1.5.243, installed by the
   maintainer, with `53-jigworks-uuu.rules` giving the `dialout` group its USB devices.

## Amendments

* **D32** becomes: the NXP FRDM-IMX93 as the Linux board, its eMMC written over USB through
  U-Boot's fastboot (D38), or by a recovery Linux on the eMMC where U-Boot has no USB
  (amendment 1). The SDWire and the `storage` driver leave Phase 2b.
* **Criterion 2** reads: a Yocto image (kas) passes ptest and oeqa on QEMU and on a real board
  written over USB.
* **0011's open question 3** (the FRDM-IMX93 image): NXP's release, not the community BSP alone.

## Alternatives considered

* **The community BSP alone** (0011's answer). Works, but not what NXP tests on this board, and
  0011's reason (NXP's release on an older Yocto) no longer holds.
* **A Raspberry Pi 3 with network boot** (TFTP and NFS). No card writes, but a TFTP and NFS
  server on the bench and a boot path unlike most products. Kept for later as a second station.
* **Buying an SDWire.** Keeps D32, but SD cards in muxes wear and fail; eMMC is how shipped
  i.MX products boot.
* **`ums` instead of fastboot** (section 3): needs a block device writable on the bench host.
* **For amendment 1:**
  * *Repair the board's I2C bus.* Unknown fault on a second-hand board; the recovery route
    doesn't depend on it, and other boards may have the same gap.
  * *A mass-storage gadget from the recovery Linux* (the eMMC as a USB disk on the Beelink):
    needs a writable block device on the bench host, as `ums` does.
  * *The recovery Linux in `boot1`* (the second boot partition): 4 MB, too small for a kernel.
  * *Boot the recovery Linux over USB serial download* (SW1 at `0001`): needs the switch moved
    by hand, so not unattended.
