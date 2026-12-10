# 0008 · Runtimes: where builds and simulators run

Status: accepted by the maintainer (Dec 2026). Adds D34 and milestone M4b to the
[Phase 2b plan](../phase2b_plan.md); refines D29.

## Context

A plan says *what* runs a test (the provider: `lab`, `qemu`, `native_sim`, `bsim`) but not
*where* its processes run. Today they all run as processes on the host that runs Jigworks:
builds, QEMU, `zephyr.exe` nodes, BabbleSim's PHY, the network helper.

`native_sim` and BabbleSim exist only for Linux, so on a Mac Jigworks refuses them (0.8.0).
D29 answered "they need Linux" by making a Linux machine the coordinator, with the Mac as a
development machine: a simulated test written on a Mac runs on the Lenovo. That still holds,
but it leaves a developer on a Mac unable to run a simulated test locally, even though
Docker runs Linux there in a VM.

The design has nearby pieces, none of which says where a process runs:

* The spec's build workers are "local subprocess or container"; `toolchain: image@sha256:...`
  is recorded and nothing runs in it ("container builds: later").
* The spec's topology `services:` are Testcontainers-style containers beside the nodes (not
  built).
* Test sandboxing for untrusted code (spec, Phase 3) is about trust, not platform.
* M5 plans Yocto builds in Docker on a shared machine (`homelab`).

## Decision

A **runtime** is where a job's processes run, independent of the provider. A provider says what
is simulated or which hardware is used; a runtime says on which operating system and with which
tools.

* Two runtimes: `host` (today's behavior and the default) and `container`, a pinned image run
  by Docker or Podman. VMs (QEMU, VirtualBox, Lima) are not runtimes of their own: Docker
  Desktop, Colima and Podman machine already put a Linux VM behind the container engine.
* A plan names it under `defaults.runtime` or on a build or a variant:
  `runtime: { image: ghcr.io/zephyrproject-rtos/ci@sha256:... }`. An image is pinned by digest
  (a tag is refused), and the digest goes in the record's provenance, so replay covers it.
* **A build and the simulated tests of its artifact share a runtime.** A `native_sim` binary
  runs where it was built (its OS, its architecture: arm64 inside Docker on Apple Silicon), so
  `jigworks check` refuses a simulated variant whose runtime differs from its build's.
* **Paths are the same inside and out.** The container mounts the project, Jigworks' work
  directory and the artifact store at their host paths, so build directories (stable since
  0.8.0, for reproducible builds), artifacts and attachments need no translation. This needs a
  local engine; a remote one (`DOCKER_HOST=ssh://...`) is out of scope (below).
* **One container per attempt.** A simulated attempt starts one container and runs each of its
  processes in it (`exec`): BabbleSim's devices share the PHY's FIFOs under `/tmp`, and
  native_sim's `ip` medium builds its namespaces, TAPs and `tc` rules inside (the container
  gets `NET_ADMIN` and `/dev/net/tun`; no AppArmor helper is needed). Consoles are the same pty
  as today, attached through `exec -i`.
* **Cleanup covers containers.** Containers carry labels (attempt, owner process); the child
  ledger records a container as well as a pid, and the sweep removes it (`rm -f`), since
  killing the engine's client doesn't stop the container. A new engine removes labelled
  containers whose owner is gone, as it sweeps stale ledgers now.
* **The Linux-only rule becomes a runtime rule.** `native_sim` and `bsim` need a Linux runtime:
  the host on Linux, or any container. On a Mac without one, the run refuses them as it does
  now, and says a container runtime would run them.
* `toolchain: image@sha256:...` names the runtime image's toolchain: the toolchain check runs
  inside the container, as it does on the host.

## Consequences

* A plan can run its simulated tests on a Mac with Docker or Podman installed, the same plan
  the Lenovo runs on the host. The reference platform stays Linux (D29): CI and the nightly
  run there, and timing measurements (native_sim runs roughly in real time) are less steady in
  a VM.
* The reference images are [embeddedcontainers](https://github.com/embeddedcontainers/zephyr)
  Zephyr images (maintained by the Jigworks maintainer): small, one per toolchain
  architecture on a shared `base` (Debian, west, the minimal SDK), and a `posix` image for
  `native_sim`. They carry no Zephyr workspace, which suits same-path mounts: the workspace is
  mounted where it is on the host. Zephyr's own CI image (`ghcr.io/zephyrproject-rtos/ci`) is
  the fallback: larger, but it has more host tools.
  What M4b needs from them, checked in its first step:
  * `posix` was amd64 only (`gcc-multilib`, for 32-bit `native_sim`, has no arm64 package),
    so on Apple Silicon it ran emulated. #23 builds it for arm64 too, where it builds
    `native_sim/native/64`: a plan's `native_sim` target depends on the runtime's
    architecture.
  * Neither BabbleSim nor `iproute2` (`ip`, `tc`, for the `ip` medium) is in it: a `posix`
    image with both, or a `bsim` one, is needed for the BLE and IP examples.
  * The images follow the latest SDK (1.0.1); a Zephyr workspace needs an SDK it supports, so
    the image is chosen per workspace (the toolchain check runs inside).
* The images carry no workspace-specific Python packages, and won't: what a Zephyr build
  needs (`scripts/requirements-base.txt`) depends on the workspace, so the consumer adds them.
  Jigworks does that: it derives a local image from the plan's (`FROM` it, install the
  workspace's requirements), named by the base's digest and the requirements file's hash, so
  it's built once per pair and reused; the record names both the base and the derived image.
  The `posix` image's arm64 build was added upstream for this
  ([embeddedcontainers/zephyr#23](https://github.com/embeddedcontainers/zephyr/pull/23),
  merged Dec 2026; `posix-1.0.1SDK` is published for amd64 and arm64). Only the latest SDK's
  images are rebuilt, and a Zephyr release accepts only SDKs of one major version (4.2 wants
  0.x), so a workspace on an older Zephyr needs an image for its SDK built from the same
  Dockerfile, or older-SDK tags published upstream.
* Jigworks itself doesn't run in the container: it runs the build tool, the simulators and
  `ip`/`tc` there through the engine (`exec`), so the image needs no Python package of ours.
  The `ip` medium's setup, which on a Linux host goes through the namespace helper, runs as
  commands in the container instead.
* M5's Yocto builds use the same mechanism with a kas image, on the machine that runs the
  build. Building on a different machine (homelab) is a remote engine: paths stop being the
  same and artifacts have to move. M5 decides between that and making homelab a build agent.
* The spec's topology `services:` will run as containers on the attempt's network when they
  are built; this decision doesn't build them.
* Not a sandbox: a container runtime isolates the platform, not untrusted code (security.md;
  sandboxing stays Phase 3).
* Milestone **M4b · Runtimes** (about 2 weeks) comes before M5:
  1. The runtime model: plan syntax, `jigworks check` rules, provenance, the engine seam
     (`spawn`, `exec`, `stop`, labels), a fake engine CLI for tests.
  2. Builds in a container runtime.
  3. Simulated attempts in a container: native_sim, then the `ip` medium, then BabbleSim.
  4. Container cleanup in the ledger and the engine's startup sweep.
  5. Verified on the Mac (Docker Desktop, arm64): `examples/ble-link` and `examples/ip-ping`
     pass in an embeddedcontainers image, and replay exactly.
