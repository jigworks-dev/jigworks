# 0010 · Environments: framework versions, pinned by the project, kept side by side

Status: accepted by the maintainer (Dec 2026), with the first draft's questions answered: a
plan may name a manifest or a version; unused instances are kept for 90 days; Jigworks may
build instances on its own, the coordinator included. Builds on [0008](0008-runtimes.md)
(runtimes) and [0009](0009-tool-placement.md) (tool placement); adds D36 and milestone M4d to
the [Phase 2b plan](../phase2b_plan.md).

## Context

A Zephyr build needs more than a compiler. It needs a west workspace (Zephyr and its modules at
particular commits), a Zephyr SDK whose major version that Zephyr accepts, Python packages from
that workspace's requirements, and sometimes host tools built from it (BabbleSim). ESP-IDF is
the same shape: a checkout, the tools its `tools.json` names, a Python environment. Yocto (M5)
adds layers at commits, pinned by a kas lock, plus large download and sstate caches.

Today each machine has exactly one of each, found through global state: `ZEPHYR_BASE` or the
current directory for the workspace, `ZEPHYR_SDK_INSTALL_DIR` or CMake's package registry for
the SDK, whatever Python is on `PATH`, `IDF_PATH` for ESP-IDF. A plan can't choose any of it.
`toolchain: zephyr-sdk@X` only *checks* the installed SDK and fails the run on a mismatch;
`defaults.manifest` is parsed and then ignored.

Moving the Mac and the Lenovo from Zephyr 4.2 / SDK 0.17.2 to Zephyr 4.5 / SDK 1.0.1 (Dec 2026)
showed what that costs:

* **An upgrade is an admin event, all at once.** Every plan pinned to 0.17.x failed the
  toolchain check the moment the coordinator moved. A project can't move on its own schedule.
* **One version per machine.** A project on Zephyr 4.2 and one on 4.5 can't share the
  coordinator, or a developer's laptop.
* **Deleting breaks the past.** With SDK 0.17.2 gone, `repro` of last week's runs can't rebuild
  them, though the records hold the exact west lock.
* **Shared state leaks.** Zephyr 4.5's requirements, and ESP-IDF's esptool, had to go into the
  coordinator's own venv. BabbleSim had to be rebuilt in place. The upgrade also needed manifest
  edits nobody would have predicted (`tinycrypt` gone, `tf-psa-crypto` new).
* **In-place updates race builds.** `west update` ran in the workspace the daemon builds from.
* **Breakage looks like a code failure.** On 4.5, `ip-ping`'s lossy variant started failing two
  runs in five. Nothing in the record said the framework under it had changed.

## Proposal

Separate three things that are merged today: what a project needs, what that resolves to, and
where it exists.

### 1. The plan says what it needs

A plan names its framework by **manifest** or by **version**, at `defaults` or on a build or a
variant (the nearest wins):

```yaml
defaults:
  zephyr: { manifest: west.yml }        # the app's own west manifest (Zephyr's recommended layout)
builds:
  legacy:
    zephyr: v4.2.0                      # a version: Zephyr's own manifest at that ref
  lean:
    zephyr: { version: v4.5.0, projects: [cmsis_6, hal_nordic, mbedtls, tf-psa-crypto] }
  radio:
    system: esp-idf
    esp-idf: v6.1.1
variants:
  upstream: { zephyr: main }            # a floating ref: resolved once per run
```

* `manifest:` is a path in the project's repo. Its `self` and imports are honoured; it's what
  most Zephyr products already have.
* A version is a tag, branch or commit of the framework's own repo. `projects:` narrows
  Zephyr's manifest to an allowlist, as both workspaces do by hand today; without it Jigworks
  uses Zephyr's default groups.
* Toolchains are **derived**: the SDK version from the resolved Zephyr's `SDK_VERSION` file,
  and from the boards built, which toolchains of it (`arm-zephyr-eabi`, `riscv64-zephyr-elf`,
  ...); ESP-IDF's from its `tools.json` for the targets built. `toolchain:` stays, as an
  override or an assertion. A mismatch Zephyr itself would refuse (SDK major) is a plan error.
* Yocto (M5) uses the same mechanism with its kas file as the manifest.
* `defaults.manifest` becomes an alias of `zephyr: { manifest: ... }`, so it does what it says.
* A plan that names nothing keeps today's behaviour: the *ambient* environment (`ZEPHYR_BASE`,
  `IDF_PATH`, the SDK CMake finds). Nothing breaks on upgrade to this design.

### 2. Resolution gives a lock, and the lock's hash is the key

At the start of a run the coordinator resolves each distinct requirement once, so every job of
the run sees the same thing, a floating `main` included:

* Zephyr: the frozen manifest (every project at a commit, after `projects:` and group filters),
  plus the SDK version and toolchains derived from it, plus the hash of the workspace's Python
  requirements.
* ESP-IDF: the commit (and submodule commits), the tool versions from `tools.json`, the Python
  requirements.
* Yocto: the kas lock.

The **environment key** is a hash of that lock. Records store the key and the lock (they
already store the west lock), and `jigworks env diff <a> <b>` shows what changed between two:
projects moved, SDK changed, requirements changed. A run that starts failing next to an
environment change says so in its comparison with the last passing run.

### 3. Instances live on machines, side by side and immutable

An **instance** is an environment materialised on one machine, under `<home>/envs/`:

```
<home>/envs/zephyr/<key>/           # west workspace: sources at the lock's commits
<home>/envs/zephyr/<key>/.place/<place>/   # per place: venv, BabbleSim build
<home>/toolchains/zephyr-sdk-1.0.1/ # shared by every instance that derives SDK 1.0.1
<home>/toolchains/espressif/        # IDF_TOOLS_PATH: tools are already versioned inside it
<home>/cache/git/                   # bare mirrors: a second Zephyr workspace clones locally
<home>/cache/yocto/{downloads,sstate}/
```

* **Immutable once built.** An upgrade builds a new instance beside the old one. Nothing changes
  under a running build; the race and the half-upgraded workspace go away.
* **Shared by key.** Every plan, project and run needing the same lock uses the same instance.
* **Sources and place-specific parts are split.** Sources don't depend on the OS or
  architecture; a venv and a BabbleSim build do. A container runtime (0008) is a place: it
  mounts the instance's sources at the same path and gets its own venv (the derived image) and
  BabbleSim (`<home>/work/bsim/<key>` today, moved under the instance). The key of what's built
  is the environment key plus the place (host OS/arch, or image digest).
* **Heavy parts are shared further.** SDKs by version, installed for the toolchains needed
  (`west sdk install --version V -t ...`), added to when a new board needs another. Git objects
  through the mirror cache. Yocto's downloads and sstate across all instances.
* **Built under a lock, complete or not at all.** Like BabbleSim's build now: an fcntl lock per
  key, a marker written last, a partial instance removed. Two jobs needing the same new
  instance wait for one build.

### 4. Existing workspaces are adopted, not replaced

`jigworks env adopt ~/zephyrproject` registers an existing workspace as an instance. Its key is
computed from its current state and recomputed before each use (a `west manifest --freeze` is
cheap), so an adopted workspace someone edits by hand simply becomes a different key. Jigworks
never updates or deletes an adopted instance. The ambient environment is adopted implicitly, so
plans that name nothing still get a key in their records.

### 5. Jigworks builds instances itself, by default

A machine whose places lack a needed instance builds it: west init and update from the mirror
cache, the SDK and toolchains, the venv (with `uv` when present), BabbleSim when a `*_bsim`
build needs it; or ESP-IDF's checkout and `install.sh` for its targets. This is on by default,
the coordinator included. A per-machine setting turns it off (`environments.build: off`), for
offline or tightly managed machines, which then run only with adopted instances and say which
key is missing. A build failure is a `station`-kind diagnosis (`env_build_failed`), not a code
failure. Credentials for private manifests come from the machine's own git configuration;
Jigworks stores none.

### 6. Retention: 90 days unused, never while needed

* An instance Jigworks built is deleted when it hasn't been used for **90 days** (configurable),
  unless a kept record references it as a release or a gate run, or a plan on the machine's
  watched branches still resolves to it.
* SDKs, venvs and BabbleSim builds are deleted with the last instance that uses them. Git
  mirrors and Yocto caches have their own size caps.
* A free-space floor: below it, Jigworks evicts the least recently used unprotected instances
  first, and refuses to build a new one (with `env_disk_full`) rather than fill the disk.
* `jigworks env list` shows instances, sizes, last use and what protects them; `jigworks env
  prune --dry-run` shows what would go.
* Deleting is safe because an instance can be rebuilt from its lock: `repro` of an old run
  rebuilds its environment if it's gone, and says that it did (and how long it took).

### 7. Placement and changes over time

* **Placement (0009).** An environment is one more requirement a job has. Places report the
  instances they have and whether they can build more; the matcher prefers a place with a warm
  instance and otherwise one that can build it. Today builds run on the coordinator, so this
  matters first for container runtimes and later for build agents.
* **Upgrades are commits.** Moving a product to a new Zephyr is a change to its `west.yml` or
  `zephyr:` line, run through the same gates as any change, while other projects stay where
  they are. The coordinator's admin installs nothing.
* **Upstream early warning.** An optional variant on `zephyr: main` (or the next release
  branch), run nightly, finds breakage like `ip-ping`'s before a product moves.

## What this doesn't change

* Runtimes (0008): an image still supplies the OS and, for container builds, the toolchain;
  an instance supplies the sources. A plan with both is checked for agreement (the image's SDK
  against the one Zephyr derives).
* Stations and agents: they flash artifacts and run tests with their own tools. Pinning a
  flasher's version through an environment (esptool from ESP-IDF) is possible later and not
  part of this.
* Records stay the source of truth: the lock is already in them; the key makes it addressable.

## Steps (milestone M4d)

1. **Keys and locks.** Parse `zephyr:` and `esp-idf:` (and make `defaults.manifest` work),
   resolve them at run start, record the key and lock, adopt the ambient environment, `jigworks
   env diff`. No behaviour change for plans that name nothing.
2. **Several instances, chosen by key.** `env adopt`, selection per build, shared
   `<home>/toolchains`, SDK derived from Zephyr; container runtimes mount the chosen instance.
   With this, Zephyr 4.2 and 4.5 projects can share a machine.
3. **Instances built by Jigworks.** Git mirror cache, SDK and toolchain install, venvs,
   BabbleSim, ESP-IDF; build locks; retention, the free-space floor, `env list` and `env prune`;
   `repro` rebuilds a missing environment.
4. **With placement and Yocto.** Place profiles list instances (with M4c); M5's kas builds use
   the same store and caches.

Steps 1 and 2 are small and fix the immediate problems; 3 is most of the work.

## Open questions

* **Mirror freshness.** Fetching the mirrors once per run is simplest and costs a few seconds
  per repository; a floating ref has to fetch anyway. Probably: fetch when resolving a floating
  ref or a lock whose commits aren't in the mirror, otherwise not at all.
* **The coordinator's current workspace.** Adopt `~/zephyrproject` (step 2), then let managed
  instances replace it once step 3 lands, and retire it with the maintainer's OK.
* **Default caps.** Mirror and Yocto cache sizes, and the free-space floor; to be set from the
  Lenovo's numbers (a Zephyr instance with an allowlist is about 1.5 GB, SDK 1.0.1 with two
  toolchains 3 GB).
* **Per-project Python packages.** A project's own test or build requirements (beyond the
  framework's) belong in the instance's venv too; whether they extend the key or get a venv
  layered on top.

## Alternatives considered

* **Keep the ambient environment and the version check.** Today's design: cheap, but every
  item in Context stays true.
* **A workspace per project clone.** Each project checks out its own west workspace (Zephyr's
  "workspace application" layout taken literally). Simple and isolated, but nothing is shared:
  every clone and every agent pays the full checkout and SDK, and repro still depends on what's
  left on disk.
* **Images for everything.** An image per framework version (0008 taken further). It covers
  OS and toolchain well, but the sources are per project manifest, not per image; an image per
  manifest would be gigabytes per change. Images stay the place, instances the sources.
* **Nix or similar.** Reproducible and shared by hash, which is the same idea. But it's foreign
  to most embedded teams, west and IDF's installers fight it, and it doesn't run on Windows
  bench hosts.
