# 0011 · Yocto: kas builds, QEMU boots, ptest and oeqa, and where the builds run

Status: accepted by the maintainer (Dec 2026), with the open questions answered as proposed:
caps of 100 GB of sstate and 50 GB of downloads per machine; QEMU tests run on the build agent
first; the FRDM-IMX93 image comes from the community BSP (meta-freescale). Builds on [0008](0008-runtimes.md) (runtimes),
[0009](0009-tool-placement.md) (tool placement) and [0010](0010-environments.md)
(environments); adds D37 and settles milestone M5 of the [Phase 2b plan](../phase2b_plan.md).

## Context

M5 adds embedded Linux built with Yocto: `system: yocto` through kas, the `qemu` provider for
Yocto's `qemu*` machines with boot verification, and the `ptest` and `oeqa` runners, ending in
an example image whose ptests pass on `qemuarm64` (the QEMU half of criterion 2).

Yocto differs from Zephyr and ESP-IDF in scale. A first build of a small image downloads a few
GB of sources and writes 50 GB or more; it takes hours on a laptop and tens of minutes on a
16-thread machine. After that, the shared-state cache (sstate) brings an unchanged rebuild down
to minutes. So where a build runs, and that its caches stay there, matters more than for
anything Jigworks builds today.

Decision 0008 left one question to M5: the coordinator (the Lenovo, 4 cores) isn't the machine
for Yocto; homelab (16 threads, 45 GB, shared with other services) is. Either the coordinator
drives homelab's Docker as a remote engine, or homelab becomes a build agent.

The bench also has a Linux board now: an NXP FRDM-IMX93 on the Beelink's hub (A55 console on
the CH342's first port; NXP's U-Boot 2025.04 and Linux 6.18, `imx93-11x11-lpddr4x-frdm`,
eMMC and an SD slot, its own power supply). Flashing it and testing on it are M6 (Linux
stations); M5 only makes sure the same plan can build its image.

Yocto itself changed under us: the combined `poky` repository stopped after 5.2 (walnascar). A
current kas file names bitbake, openembedded-core and meta-yocto. The current long-term release
is 6.0 "wrynose" (April 2026).

## Proposal

### 1. The plan: `system: yocto`, the kas file is the manifest

```yaml
builds:
  - id: image
    system: yocto
    kas: kas/qemuarm64.yml          # may include others: kas/base.yml:kas/ptest.yml
    image: core-image-minimal       # optional: overrides the kas file's target
    machine: qemuarm64              # optional: overrides the kas file's machine
    artifacts: ["*.wic*", "*.ext4", "Image*", "*.manifest", "*.spdx.json", "*.qemuboot.conf"]
```

* The kas file pins layers (repos at commits, or branches that resolve to commits). Jigworks
  runs `kas build`; it doesn't parse bitbake configuration.
* `targets:` for a Yocto build are machines, so a build can make the same image for
  `qemuarm64` and `imx93-11x11-lpddr4x-frdm` (two jobs, one cache).
* Artifacts come from `tmp/deploy/images/<machine>/`; the default set is the disk image, the
  kernel, the rootfs, the image manifest, the SPDX SBOM and `*.qemuboot.conf` (which says how
  to boot it in QEMU).

### 2. Environments: the kas lock is the lock (0010's step 4)

* Resolution runs `kas lock` (kas ≥ 4.3), which pins every repo to a commit. Its hash is the
  environment key, recorded with the lock, as a west lock is for Zephyr. `env diff` lists the
  layers that moved.
* The layer checkouts are an instance under `<home>/envs/yocto/<id>`, built once and kept,
  sharing git objects through `<home>/envs/git` (0010, M4c).
* Caches are per machine, not per instance: `<home>/cache/yocto/downloads` and
  `<home>/cache/yocto/sstate`, shared by every build on that machine (`DL_DIR`, `SSTATE_DIR`).
  Each build keeps its own `TMPDIR` under `<home>/work/yocto/<build>` between runs (bitbake
  reuses it), deleted with the instance.
* Retention: caches have size caps (open question 1), trimmed least recently used.

### 3. Where it runs: in a kas container, on the machine with the caches

* Yocto builds run in the kas image (`ghcr.io/siemens/kas/kas:<version>`, by digest), as a
  runtime (0008). Its requirements (0009): Linux, x86-64 or arm64, Docker or Podman, and the
  disk space for its caches. On the host they'd need a long list of distribution packages;
  the image carries them.
* A machine's builds get limits from its config, not the plan (the plan doesn't know the
  machine): `config.yaml: builds: { cpus: 12, memory: 32g }` becomes `--cpus`/`--memory` for
  the container and `BB_NUMBER_THREADS`/`PARALLEL_MAKE` for bitbake. Homelab needs this: it
  also runs other services.

### 4. Homelab is a build agent, not a remote engine

A remote engine would make the coordinator's Docker client talk to homelab's daemon. Every path
a build touches (the source, the instance, the caches, `TMPDIR`) is then a path on homelab that
the coordinator has to create and fill over the network, and artifacts come back the same way.
That's an agent with none of an agent's structure.

Instead, `jigworks agent` gains builds:

* An agent that offers builds says so when it registers, with its profile (0009): OS, arch,
  engines, CPUs, memory, free space, and which environments and caches it holds.
* The scheduler places a build job there by the build's requirements, preferring an agent that
  already holds its environment (warm caches beat idle cores).
* The coordinator sends the job (plan, commit, build id, target); the agent fetches the source
  at that commit itself, resolves the environment, builds in its runtime with its caches, and
  sends back the record, log and artifacts. Artifacts are the only large transfer, and they are
  the build's output: a Yocto image is 100 MB to a few GB.
* Tests that need the build's artifacts get them from the coordinator's artifact store, as
  today; QEMU tests may run on the build agent too (placement decides).

Builds on the coordinator keep working as now; a build agent is an option for heavy builds.

### 5. Booting in QEMU, and verifying the boot

* The `qemu` provider boots a Yocto `qemu*` machine from its artifacts and the build's
  `*.qemuboot.conf`, with QEMU from the image's build (`qemu-system-native` in the sysroot) or
  the kas image, not the host's.
* Boot verification is staged, each with a timeout: kernel (`Linux version`), then userspace
  (a login prompt or a systemd target), then a shell (a login without a password, as Yocto's
  `debug-tweaks`/`empty-root-password` images allow). A failure names the stage:
  `kernel_timeout`, `login_timeout` (station-kind diagnosers, as in the spec), so a boot
  failure is `broken`, never `failed`.
* Networking is QEMU's user mode (slirp) with a forwarded SSH port: no TAP, no root.

### 6. Runners: `ptest` and `oeqa`

* `ptest` runs `ptest-runner <packages>` in the booted image (over SSH, the console as a
  fallback) and parses its `PASS:`/`FAIL:`/`SKIP:` lines into cases
  `ptest:<package>/<test>`, with each package's duration.
* `oeqa` runs Yocto's own `testimage` (`bitbake -c testimage`) and reads its
  `testresults.json` into cases `oeqa:<module>/<class>/<method>`. On QEMU, testimage boots the
  image itself; on hardware (M6) it targets a booted board by address (`simpleremote`).
* Both produce ordinary test records, so history, flakiness, gates and reports work as for
  Zephyr tests; the index keeps non-passing cases and counts (the spec's bounded volume).

### 7. Measured by hand on homelab (Dec 10–11 2026)

The example's kas file (`examples/yocto-qemu`, wrynose: bitbake 2.18 at 6e260eb, oe-core at
1dc4b90, meta-yocto at e941c69) built with `kas build` in the kas 5.5 image, capped at 10 CPUs
and 24 GB:

* **First build:** 4,672 tasks, about 2 h 40 min of build time on 10 CPUs. 6 GB of downloads,
  64 GB of `TMPDIR`, 4.4 GB of sstate. Peak memory about 12 GB.
* **Rebuild after a config change:** 30 tasks in 5.5 min, the rest from sstate and `TMPDIR`.
* **QEMU's graphics cost the most.** `qemu-system-native` with SDL, virglrenderer and epoxy
  pulls in Mesa, and Mesa pulls in LLVM and Clang: 666 tasks and the longest compiles. Removing
  them (`PACKAGECONFIG:remove:pn-qemu-system-native`) is in the example; Jigworks boots headless.
* **Booting:** `runqemu ... nographic slirp snapshot` reaches the login prompt in 15–20 s
  (TCG, no KVM; aarch64 on x86-64). Snapshot mode is required for the default `ext4.zst`
  rootfs, and right for tests: nothing a test does persists.
* **ptest:** `ptest-runner` over SSH (QEMU's slirp forwards host port 2222): zlib, lzo and
  bzip2, `TOTAL: 3 FAIL: 0` in 8 min, almost all of it bzip2's large samples under emulation.
  Each package prints `BEGIN:`/`END:`, its cases as `PASS:`/`FAIL:`/`SKIP:` lines, and
  `DURATION:`. core-image-minimal leaves no free space: the ptests need
  `IMAGE_ROOTFS_EXTRA_SPACE`, or they fail with "No space left on device".
* **An interrupted build isn't safely resumable as is.** A Docker restart (an `apt upgrade`)
  killed the build mid-compile; on resume, `make` took the half-written objects as up to date
  and binutils and GCC failed to link. So Jigworks retries an interrupted build once, after
  `bitbake -c clean` of the recipes whose tasks were running when it died (from the build's
  log), never by just running it again.

## Steps (milestone M5)

1. **kas builds** on any Linux host with Docker: `system: yocto`, the kas image as runtime,
   caches and `TMPDIR`, build limits from config, the kas lock in provenance, artifacts.
   Example `examples/yocto-qemu`: core-image-minimal plus a few small ptest packages for
   `qemuarm64`, wrynose. Verified on homelab with `jigworks run --local`.
2. **QEMU boots** with staged verification, and **ptest**.
3. **oeqa** (testimage).
4. **Build agents**: homelab registers as one; the Lenovo coordinator's nightly builds the
   example there and runs its QEMU tests. Done when criterion 2's QEMU half passes in CI.

## Open questions (answered)

1. **Cache caps.** Downloads and sstate grow without end. Accepted defaults: 100 GB of sstate
   and 50 GB of downloads per machine, trimmed least recently used, configurable.
2. **QEMU tests on the build agent or the coordinator.** Running them where the image was built
   avoids moving it; the coordinator then holds only the record. Accepted: wherever placement
   finds QEMU and the artifacts, the build agent first.
3. **The FRDM-IMX93 image.** NXP's layers (meta-freescale, meta-imx) on wrynose, or NXP's own
   release manifest (`imx-6.18` on whinlatter, which the board runs today)? Accepted: build
   the community BSP (meta-freescale) in M5's example as a second target, so M6 starts with an
   image Jigworks built; NXP's release stays possible through its own kas file. *Amended by
   [0012](0012-linux-stations.md): NXP's release (`meta-imx`, now on wrynose).*

## Alternatives considered

* **A remote Docker engine** (section 4): rejected; paths and caches make it an agent anyway.
* **Building on the coordinator only.** It works (sstate makes rebuilds fast) but a first build
  takes hours on 4 cores, and a team's real Yocto builds won't fit any coordinator. Kept as the
  default for small projects.
* **bitbake-setup instead of kas.** Yocto's own replacement for poky's layout is newer and
  narrower; kas is what teams use today and its lock file is what 0010 needs. A kas file can
  wrap a bitbake-setup configuration later.
