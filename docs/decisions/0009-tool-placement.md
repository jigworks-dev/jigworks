# 0009 · Tool placement: what a tool needs from where it runs

Status: **proposal** (Dec 2026), not accepted. Builds on [0008](0008-runtimes.md) (runtimes);
if accepted it adds a decision and a milestone to the [Phase 2b plan](../phase2b_plan.md).

## Context

Decision 0008 says *where* a job's processes run: on the host, or in a container. It doesn't
say what each tool needs from that place. That knowledge exists, but it's scattered and mostly
hardcoded:

* `check.LINUX_ONLY_PROVIDERS` and `host_cannot_run` know that `native_sim` and `bsim` need
  Linux. A container satisfies that by being Linux.
* The toolchain check knows a build needs a given Zephyr SDK.
* Drivers find their tools themselves (`shutil.which` for west, nrfutil, nrfjprog, esptool)
  and fail with `tool_missing` at the moment they need one.
* M4b found the rest by running things:
  * BabbleSim builds only on x86-64. Every library is also built 32-bit (`-m32`, hardcoded),
    and its crypto library is OpenSSL configured for i386.
  * A 32-bit `native_sim` doesn't build on arm64; `native_sim/native/64` does.
  * The `ip` medium needs `NET_ADMIN` and `/dev/net/tun` in its container.
  * On Apple silicon, an amd64 image runs under Docker Desktop's emulation, 32-bit code
    included. `examples/ble-link`'s BabbleSim tests passed that way, in about 7 minutes.

None of these failures is about whether a tool exists. They're about what the tool needs from
the place it runs: an operating system, an architecture, and access to things outside it.
Emulation complicates the picture, because it gives a tool a place to *run* without giving it
everything that place could *reach*. Docker Desktop on a Mac runs an amd64 flasher, but the
flasher can't see a USB probe plugged into the Mac.

Hardware tools make this sharper. A flasher has to run on the machine the board is plugged
into, and some vendors' flashers and provisioning tools exist only for Windows. Jigworks has
no Windows place today: the agent uses ptys, `fcntl` locks and process groups.

## Proposal

### 1. Tools declare what they need

Each provider, build system and driver declares the tools it uses, with requirements on three
axes:

| Axis | Examples |
|---|---|
| `os` | `linux` (BabbleSim, the `ip` medium's tooling), `windows` (a vendor flasher), `any` |
| `arch` | `x86_64` (BabbleSim), `x86` 32-bit (a plain `native_sim` build), `any` |
| `access` | `usb`, `serial`, `probe` (a debug probe), `gpio`, `net_admin`, `tun`, `display`, `dongle` (a license key) |

A requirement says whether **emulation** satisfies it. The rule:

* An `arch` requirement can be met by emulation. An x86-64 tool on arm64 under Rosetta or QEMU
  user mode runs; it's slower, and its timing is less steady.
* An `access` requirement is never met by emulation. It's met only if the place reaches the
  resource: natively, or through passthrough that the place declares (Docker `--device` on a
  Linux host, usbipd into WSL2, USB passthrough into a VM).

The requirements live in code, next to the tool's use (a driver declares its flasher's), not
in plans. A plan can add requirements for a `command:` build or test, whose tools Jigworks
can't know.

### 2. Places describe themselves

A *place* is somewhere a tool can run:

* the coordinator host;
* each bench agent's host;
* a container runtime: an image on a given engine.

A place has a **profile**, probed rather than configured wherever possible:

* its OS and architecture;
* which emulation it has (Rosetta for Linux, binfmt/QEMU, 32-bit support) and for which
  architectures;
* which resources it reaches, and which it can pass through to a container or VM;
* which tools it has, with versions. The drivers' existing preflight checks become these
  probes.

Agents already register with the coordinator; they'd send their profile when they register,
and again when it changes (a tool installed, a probe plugged in). A container runtime's
profile comes from the image (its architecture from the manifest, its tools from a probe run
in it) plus the engine's host (whether it can pass devices through).

### 3. One matcher

`jigworks check` and the scheduler use one matcher: a job's tools, with their requirements,
against the places it could run. It replaces the special cases: `LINUX_ONLY_PROVIDERS`,
`host_cannot_run`, the per-driver `tool_missing` checks at run time, and the BabbleSim arch
message.

* `check` reports, per job, where it can run, or why it can't anywhere. A refusal names the
  unmet requirement and what would meet it: "BabbleSim needs x86-64 and this runtime is
  arm64; an amd64 image runs it under emulation".
* The scheduler places a job on a place that meets everything. For a lab job, that place is
  the station's host, fixed by where the board is plugged in (below).
* A requirement met only by emulation is allowed, with a warning in `check`.

### 4. Emulation is provenance

A record names the place a job ran in, as it names a runtime image's digest today, including
"ran emulated": arch requested, arch of the host, emulator. Replay restores it, and
comparisons know it. Timing results from an emulated run aren't compared with native ones:
`flaky` and duration reports keep them apart.

### 5. Hardware binds tools to the station's host

A tool with `access` to a station's hardware must run where that hardware is reachable. That's
the station's host, or a place that host passes the hardware to. The coordinator's OS doesn't
matter for it. So a Windows-only flasher is a requirement on the **bench host**, and there are
two ways to meet it.

**A. A tool shim (proposed first).** The agent stays on Linux and keeps the console, power,
locks and cleanup. Only the Windows-only action runs elsewhere: in a Windows VM on the same
bench host, with the probe passed through to it, reached by a small shim. The driver calls the
shim the way it calls `docker exec` for a container: command in, exit code and output back,
files through a shared directory.

* Narrow: one action crosses, and everything Jigworks already does well stays where it is.
* Risk: USB passthrough into a VM. A probe that re-enumerates during flashing (a bootloader
  mode, a firmware update of the probe) can drop out of the VM. The shim has to report that as
  an infrastructure fault, not a test failure.
* A Windows VM is a license and a few GB of RAM on the bench host.

**B. A Windows agent.** The agent runs natively on Windows. That's real porting work: the
station code relies on ptys, `fcntl` locks, process groups and `killpg`, and the ledger,
consoles and cleanup would each need a Windows design. It's worth it only for a bench that is
Windows as a whole.

The profile model doesn't change between A and B: a shim is a place with `os: windows` that
reaches the probes passed to it.

## What this doesn't change

* Runtimes (0008) stay as they are: a runtime is one kind of place.
* Plans don't name places. They name providers, runtimes and boards, and the matcher finds the
  place; a plan can pin one only through what it already has (a runtime, a station's board).
* The reference platform stays Linux (D29).

## Steps, if accepted

1. Requirements declared for the existing providers, build systems and drivers, and the
   matcher behind `check` and the scheduler. No behavior change: the Linux-only rule and the
   drivers' run-time tool checks fall out of it, with the same or clearer messages.
2. Emulation in provenance, and emulated runs kept apart in timing reports.
3. Agents send their profiles when they register; `jigworks status` shows them.
4. A prototype of the shim (A) with a real Windows-only tool, on one bench host.

Steps 1 to 3 fit alongside M5: Yocto via kas asks the same question, which place can run this
build.

## Open questions

* **The first real Windows-only tool.** None is in use yet. The shim's details depend on it:
  whether it has a command line at all, how it finds the probe, and whether its license is
  tied to a machine. The prototype (step 4) waits for one.
* **How much to probe.** Probing every tool on every agent at registration is cheap for
  `which` and versions, but probing access (is the probe really reachable?) means touching
  hardware. Probably: probe tools at registration, and check access at lease time, as the
  canary does for flashing now.
* **macOS and Windows as coordinators.** The matcher would let a Mac or Windows machine
  coordinate, placing simulated jobs in containers and hardware jobs on agents. Whether that's
  supported is a separate decision.
* **GUI-only tools.** Some vendor tools have no command line. Driving a GUI is out of scope;
  such a tool can only be supported if it gains a command line or an automation interface.

## Alternatives considered

* **Keep special cases.** Add a rule each time a tool turns out to need something (as M4b did
  for BabbleSim). It's cheap per case, but every new tool or host adds one, and `check` can't
  explain placement as a whole.
* **Requirements in plans.** Let plans declare what each tool needs. Plans would repeat
  knowledge Jigworks has about its own drivers, and drift from it. Plans add requirements only
  for their own `command:` jobs.
* **Containers for everything.** Run every tool in an image. That works for builds and
  simulators (0008), but not for hardware tools on a Mac (no USB passthrough) or for
  Windows-only tools.
