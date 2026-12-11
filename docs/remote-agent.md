# Remote stations: `jigworks agent`

The daemon (the **coordinator**) doesn't have to sit next to the boards. Run `jigworks agent` on
each bench host; it registers its stations with the coordinator, which schedules them like its
own. Builds and test code run on the coordinator; every driver call (power, flash, reset) goes to
the agent over HTTP and the console streams back over a WebSocket. A test can't tell a remote
station from a local one: same handle, same errors, same records (decision D20).

```
 coordinator (daemon, builds, test code)          bench host (jigworks agent)
 ───────────────────────────────────────          ────────────────────────────
 POST /agents/register  <──── every 5 s ───────── agent: name, url, key, stations
 lease, power, flash, reset ── HTTP ────────────> the agent's own drivers, guardrails, locks
 console.expect() <──────── WebSocket ─────────── console bytes
 artifacts ── PUT /artifacts/<sha256> ─────────> cache (sent once per image)
```

## Set it up

On the coordinator, listen on the network and make a token with the `agent` scope:

```yaml
# <home>/config.yaml on the coordinator
api:
  listen: 0.0.0.0:8780
```

```sh
jigworks token create bench1 --scope agent      # the secret is printed once
```

On the bench host, with its inventory (the same format as a local one):

```sh
export JIGWORKS_AGENT_TOKEN=...                 # from the coordinator; never on the command line
jigworks agent -i lab/ --coordinator http://ci-host:8780 --advertise http://bench1:8790
```

`jigworks status` and `jigworks lab list` on the coordinator then show the agent and its stations.
`status` also shows the agent's host profile, sent with each registration and probed again every
10 minutes, so a tool installed or a user added to `dialout` shows up without a restart:

```
  agent   pi        ok   http://rpi4.local:8790  seen 2s ago  4 stations
          linux/arm64; reaches gpio, i2c, probe, serial, usb; has nrfutil 9.0.0, JLinkExe, pyocd 0.46.1, esptool, uhubctl 2.6.0; no west, nrfjprog, openocd
```

The coordinator keeps the last profile in `<home>/agents/<agent>.profile.json`; `jigworks check`
uses it to say which stations a lab job can run on ([decision
0009](decisions/0009-tool-placement.md)).
`jigworks lab lease`, `lab requalify`, `run` and `repro` on the coordinator use remote stations too.

The agent keeps its key in `<home>/agent/key` (0600) across restarts; the coordinator keeps each
agent's stations and key in `<home>/agents/<agent>--<lab>.yaml` (0600). An agent can also be used
without registering: write such a file yourself with `key: env:NAME`.

Run the agent with the same `--home` as anything else on that host, so they share its station
locks (see [Sharing a bench host](#sharing-a-bench-host)).

## Build agents (decision 0011)

An agent can also run whole build jobs, for builds too heavy for the coordinator (Yocto). Start
it with the systems it builds; it needs no inventory then:

```sh
jigworks agent --builds yocto --home ~/jw --coordinator http://ci-host:8780 --advertise http://homelab:8790
```

* The coordinator sends every build of an offered system to a connected agent that offers it,
  preferring one that already holds that build's work dir (a Yocto rebuild there takes minutes,
  not hours), and builds locally when none is connected.
* It sends the plan's directory as a tarball (its git-tracked and untracked-but-not-ignored
  files; once per content, by hash). The agent unpacks it, builds in its own home (store, work
  dirs, Yocto caches) with its own `config.yaml` limits (`builds: {cpus, memory}`), and keeps
  the record, attachments and artifacts until the coordinator fetches them. A build's work dir
  is keyed by the plan's repo (or the coordinator's host and path), not where the source
  unpacked, so each commit reuses it.
* `ptest` and `oeqa` tests of an image built on an agent run on that agent, where the build's
  work dir is. Their records say `environment.agent`.
* Artifacts come back into the coordinator's store, verified by hash, so other tests, reports
  and `repro` use them as a local build's.
* Builds run one at a time on an agent; tests as they come. A job keeps running when the
  coordinator goes away, and the coordinator gives up on an agent that doesn't answer for 10
  minutes (`agent_error`, `broken`).

## Timing across the network (decision D20)

Test code runs on the coordinator, so a test that times two console lines with `t.clock()` would
measure the network too. The agent stamps every console chunk with the time it left the board,
and the coordinator replays chunks with their original spacing, 250 ms late (a jitter buffer).
Timing between console lines then matches the bench host to within a few milliseconds, as long as
network jitter stays under 250 ms (`JIGWORKS_CONSOLE_PLAYOUT_S` changes it). `mark()` (before a
flash or reset) flushes the buffer first, so old output never counts as new.

On the reference bench (a MacBook on Wi-Fi as coordinator, a Pi 4 agent), a test timing a
1 s LED toggle between two console lines measured 0.898-1.024 s over 20 runs before this, and
failed one run against its 0.9-1.1 s limit; with it, 0.9964-1.0051 s and 20 of 20 passed.

A second bench host, an Orange Pi 5 with an NXP FRDM-MCXA153 reached over Tailscale, showed
two more effects, both fixed. When latency dropped mid-stream, re-estimating the clock offset
bunched lines together, so the offset is now fixed at the first chunk. And the serial driver
stamped lines up to 100 ms late (a `read()` that waited out its timeout), locally as much as
remotely. A 500 ms tick measured from the Mac now reads 495-502 ms per tick, mean 497.2 ms,
against 496.8 ms measured on the Orange Pi itself.

The cost is 250 ms more latency per console answer. Timing that needs better than that, or that
isn't on the console, belongs in agent-side primitives (`wait_edge`, `sample`; not built yet).

## Sharing a bench host

The agent takes the host's station locks, so a local daemon or `jigworks lab lease` on the bench
host never uses a board the agent has leased, and the other way round: each registration lists
the stations something else on the host holds, and the coordinator doesn't schedule those.

## When the network fails (decision D19)

| What happens | Coordinator | Agent |
| --- | --- | --- |
| No heartbeat for 15 s during a job | the attempt is `broken` with `agent_unreachable` (station), never `failed`; it's retried elsewhere | tears the station down (power off) and frees it |
| Agent silent for 15 s | its free stations become `suspect`; no canary runs while it's away (it would quarantine healthy boards) | |
| A lease ends while the agent is away | the station goes `suspect`, not `ready` | |
| Agent back | each suspect station gets a canary through the agent, then `ready` | ends any lease left from before, with teardown |

Drilled on the reference bench (a Pi 4 agent, a MacBook coordinator) by freezing the agent
mid-test: the console wait failed with `agent_unreachable` 14 s after the freeze, both stations
went suspect, and both were back in `ready` within a second of the agent resuming.

## Security

The agent's API can power, flash and read every board it serves. It needs its key (or a lease
token) on every request, but speaks plain HTTP: keep agents and the coordinator on a private
network (a lab VLAN, Tailscale) or put TLS in front. An `agent` token can register stations and
nothing else; the coordinator only reaches agents at the URL they registered.
