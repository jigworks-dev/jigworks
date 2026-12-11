# Operating Jigworks

For whoever runs the daemon: where things live, the configuration, the API and its tokens,
TLS, remote agents, backups and upgrades. Setting up a project is in [adopting](adopting.md),
wiring a bench in the [bench guide](bench-guide.md).

## What runs where

* **The daemon** (`jigworks daemon`) on one machine, the coordinator: it polls repos, queues
  runs, builds, runs host and QEMU tests, schedules hardware jobs on stations, writes results
  and the report, and publishes statuses and chat messages. One per home directory.
* **Stations** are local to the daemon (its inventory) or served by **agents**
  (`jigworks agent`) on bench hosts elsewhere on the network ([remote agents](remote-agent.md)).
* **Clients**: the CLI and `jigworks mcp` on the coordinator use its Unix socket; CI, other
  machines and agents use the TCP API with a token.

## The home directory

`$JIGWORKS_HOME`, else `$XDG_DATA_HOME/jigworks`, else `~/.local/share/jigworks`. Every command
takes `--home`.

| Path | What |
| --- | --- |
| `config.yaml` | The daemon's configuration (below) |
| `results/runs/<run>/` | Run and test records, attachments: **the source of truth** |
| `results/stations/<station>/history.jsonl` | Each station's event history |
| `index.db` | SQLite index of `results/` (or `$JIGWORKS_INDEX_URL`, PostgreSQL); rebuildable |
| `artifacts/` | Build artifacts by content hash |
| `work/` | Build directories (the last `build_cache_size` kept), lease and attempt scratch |
| `envs/` | Environments Jigworks built (`zephyr/`, `esp-idf/`), adopted ones (`adopted.json`), locks, and `git/`: bare repositories by project name that built Zephyr workspaces clone from (objects hardlinked), filled from each one built and pruned with them |
| `toolchains/` | Zephyr SDKs by version, ESP-IDF tools (`espressif/`) |
| `report/` | The static report (`report.out` to put it elsewhere) |
| `tokens.json` | API tokens, hashed (0600) |
| `agents/` | Registered agents' stations and keys (0600) |
| `triage.json`, `approvals.json` | Known-issue links; approved untrusted commits |
| `daemon.sock` | The API's Unix socket (0600); a short path under `/tmp` for long homes |

Station locks live in `$JIGWORKS_LOCK_DIR`, else `/tmp/jigworks-locks-<uid>`, so every Jigworks
process of one user on a host (the daemon, `lab lease`, an agent) shares them.

## `config.yaml`

All keys are optional; [`schemas/config.schema.json`](https://github.com/jigworks-dev/jigworks/blob/main/schemas/config.schema.json) is the full
schema. Secrets can be `env:NAME` to read the environment.

```yaml
schema_version: "1"
inventory: /srv/lab            # the lab inventory (file or directory); default: none
repos:
  - url: https://github.com/acme/fw.git
    poll_interval: 60s
    plan: jigworks.yaml
    webhook_secret: env:FW_WEBHOOK_SECRET   # push webhooks poll now
    pull_requests: true                     # PR heads too; forks wait for approval
    forge: { token: env:GITHUB_TOKEN }      # statuses per gate and a PR comment
workers: { host: 2, emulated: 2, build: 1 } # concurrent jobs of each kind
health:
  canary_idle: 30m             # canary before a lease on a station idle this long (null: never)
  quarantine_threshold: 0.5    # health (EWMA of job outcomes) below which a station is quarantined
  quarantine_min_jobs: 4
  retry_budget: 2              # station-failure retries per job, on other stations
  requalify_cycles: 3
  reflash_after_job: true      # the canary goes back on after every job and lease
report: { auto: true, url: https://bench.example.com/jigworks, history: 20 }
api: { listen: 127.0.0.1:8780 }
notify:
  - { kind: slack, url: env:SLACK_WEBHOOK }  # also matrix, zulip, ntfy
trust: { untrusted: wait }     # or build: fork PRs build and run host/QEMU tests before approval
build_cache_size: 20
environments: { build: auto, keep_days: 90, min_free_gb: 20 }  # build: off to only use adopted ones
builds: { cpus: 10, memory: 24g }  # limits for Yocto builds on this machine (default: none)
# builds: { accept_licenses: [fsl-eula] }  # licenses you, this machine's owner, accept for builds
```

`builds.accept_licenses` is for licenses a build can't proceed without and a plan must not
accept for whoever runs it ([decision 0012](decisions/0012-linux-stations.md)). The one known
today, `fsl-eula`, is NXP's binary EULA for i.MX firmware (Yocto's `ACCEPT_FSL_EULA`): read it
(`EULA.txt` in meta-freescale) before adding it. A build that needs a license the machine hasn't
accepted is `broken` with `license_not_accepted`; one that had it records
`environment.accepted_licenses`.

The daemon reads `config.yaml` at start; restart it after changes.

## Running the daemon

On Linux, a systemd user unit (in the [bench guide](bench-guide.md#run-the-daemon-as-a-service)),
with secrets in an `EnvironmentFile` (mode 0600) rather than in `config.yaml`. On macOS, see
[macOS](macos.md). `SIGTERM` stops it like Ctrl-C: running jobs finish their station teardown.

Check on it with `jigworks status`, `jigworks lab list` and the report. A station that keeps
failing is quarantined (and announced, if `notify` is set); `jigworks lab requalify <station>`
returns it once fixed.

## The API, tokens and TLS

The Unix socket needs no token: anyone who can open it is the daemon's user. The TCP listener
(`api.listen`) is off until you set it, and every request on it needs a token:

```sh
jigworks token create ci -s submit -s read     # the secret is printed once
jigworks token list
jigworks token revoke <id-or-name>
```

| Scope | For |
| --- | --- |
| `read` | Dashboards, `jigworks mcp` reading results |
| `submit` | CI starting runs (only of repos in `config.yaml`) |
| `lab` | Leases, drain, requalify, repro, overrides, approvals |
| `agent` | A bench host's `jigworks agent` |
| `admin` | Everything |

The [API reference](api.md) lists every call and its scope.

The listener speaks plain HTTP. Keep it on `127.0.0.1` behind a TLS reverse proxy when anything
reaches it from another host. With Caddy:

```
bench.example.com {
    handle_path /api/* {
        reverse_proxy 127.0.0.1:8780 {
            flush_interval -1          # run events are long polls
        }
    }
    handle_path /jigworks/* {
        root * /home/ci/.local/share/jigworks/report
        file_server
    }
}
```

With nginx, the same with `proxy_pass http://127.0.0.1:8780/;`, `proxy_read_timeout 60s;`
(event polls wait up to 30 s) and `proxy_buffering off;`. Clients then use
`https://bench.example.com/api` as the daemon's URL (`jigworks mcp --url`, agents'
`--coordinator`, CI's `POST /runs`).

Forge webhooks go to `/hooks` (`/api/hooks` behind the proxy above) and need no token: the repo's
`webhook_secret` verifies them.

## Remote agents

Each bench host runs `jigworks agent` with an `agent`-scope token; the coordinator reaches back
to the agent's `--advertise` URL for flashing, consoles and meters, so the coordinator must be
able to open connections to each agent. Setup, timing and failure handling are in
[remote agents](remote-agent.md). Agents and the coordinator should run the same Jigworks
version: upgrade them together.

## The report

`report.auto` regenerates the static report in `<home>/report` after every run (or run
`jigworks report`). Its pages:

* **Runs**: each run's jobs, gates, failure categories, size deltas and traces.
* **Tests**: one page per test, variant and target over the last `report.history` runs: the pass
  rate, first-try passes, retries and lab (`broken`) results, each station's share and median
  duration, charts of duration and of each measurement, and a table with one row per run (when,
  commit, event, the station of every attempt, diagnoses, measurement values, result). The table
  replaces scripting over `run.json` files to audit a soak.
* **Stations**: state, health and events per station.
* **Timeline**: which station ran what, when, one bar per attempt colored by its result, with
  lanes for builds and host or emulated jobs. Activity splits into sessions at gaps of 30 minutes
  (a soak, a nightly), and each lane shows how busy it was: stations that sit idle while the
  builds lane is full mean the builds are the bottleneck.
* **Size trends**: ROM and RAM per build target.

## Simulated networks

A `native_sim` test whose topology has an `ip` or `ethernet` medium runs in a network of its
own: a bridge, a TAP per node and the impairments as `tc netem`, inside a user and network
namespace that disappears with the attempt. No host interface is touched and nothing runs as
root. It needs Linux with `nsenter` (util-linux), `ip` and `tc` (iproute2), and the `tun`,
`bridge` and `sch_netem` kernel modules.

Ubuntu (24.04 on) doesn't let unprivileged programs create user namespaces
(`kernel.apparmor_restrict_unprivileged_userns=1`). Instead of lifting that for every program,
install Jigworks' small `jigworks-netns` helper with an AppArmor profile that allows it for that
one file, once per host:

```sh
sudo $(which jigworks) netns install    # /usr/local/libexec/jigworks/jigworks-netns + profile
jigworks netns check                    # as yourself: builds and tears down a test network
```

The helper only creates the namespace and waits; Jigworks builds the network in it. It runs with
`/usr/bin/python3` (3.12 or later), and only the installing user's group may run it. `sudo
jigworks netns uninstall` removes both. Other Linux distributions, which allow unprivileged user
namespaces, need no install: `jigworks netns check` says so. Without either, such tests are
`broken` with `network_setup_failed` and this hint.

## BabbleSim

`bsim` variants (like `native_sim` ones) run on a Linux host only; a run on macOS refuses them.
They need BabbleSim built on the host that runs them, and the daemon (or `jigworks
run`) started with `BSIM_OUT_PATH` pointing at it; Zephyr's `*_bsim` builds need it too, along
with `BSIM_COMPONENTS_PATH`. In a west workspace, add `nrf_hw_models` and the `babblesim_*`
projects (Zephyr's `west.yml` lists them in the `babblesim` group) to the manifest's
`name-allowlist`, enable the group (`group-filter: [+babblesim]`), `west update`, then:

```sh
cd tools/bsim
ln -s components/common/Makefile Makefile
BSIM_OUT_PATH=$PWD BSIM_COMPONENTS_PATH=$PWD/components make everything -j8
```

and set `BSIM_OUT_PATH=<workspace>/tools/bsim` and `BSIM_COMPONENTS_PATH=<workspace>/tools/bsim/components`
in the daemon's environment (for systemd, `Environment=` lines in the unit). A `bsim` attempt
without BabbleSim is `broken` with `sim_setup_failed`.

## Backups, disk and the index

Back up `results/`, `config.yaml`, `tokens.json`, `agents/`, `triage.json` and `approvals.json`.
`artifacts/`, `work/` and `report/` are caches. The index is derived: after restoring, or if it
is ever lost or corrupt, rebuild it from `results/`:

```sh
jigworks report --rebuild-index
```

Results are kept until you remove them; a run's directory can be deleted (then rebuild the
index). Builds keep the last `build_cache_size` build directories.

## Upgrading

```sh
systemctl --user stop jigworks          # running jobs finish their teardown
pip install -U "jigworks[hardware]"     # in the daemon's environment; then each agent's
systemctl --user start jigworks
```

Read the [changelog](changelog.md) first for anything that needs a change to `config.yaml`,
plans or inventories. Records carry a `schema_version` (`1` so far).
