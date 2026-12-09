# Adopting Jigworks (early teams)

Thanks for trying Jigworks on your own lab. This page says what to set up, what to expect, and
what we'd like back after a month. It assumes the [README quickstart](quickstart.md)
works for you; if it doesn't within an hour, that is the first thing we want to hear about.

## What you need

* A Linux bench host (a Raspberry Pi 4 is enough) with your boards on USB. A hub with per-port
  power switching (`uhubctl`) lets Jigworks power-cycle boards; without one, it resets them.
* Zephyr (west + SDK) on the bench host, and a Zephyr app repo the host can `git clone`.
* Supported boards: nRF52840 DK and other J-Link/nrfutil boards via `west flash`, ESP32 family
  via `esptool`. Others work through a `command` driver (see the bench guide).
* Optional: two boards of the same kind (so a lab failure is retried on the other one), a
  canary image per station, `qemu-system-arm` for emulated tests.

## Set up (about an hour)

1. Install on the bench host, in the Python environment west uses:
    `pip install "jigworks[hardware]"`.
2. In your app repo: `jigworks init --board <board>`, then `jigworks check`,
    `jigworks lab check`, `jigworks run`. Commit `jigworks.yaml` and `tests/hil/`.
3. Make it continuous: in `~/.local/share/jigworks/config.yaml`, list your repo under `repos:`
    and start `jigworks daemon` (a systemd unit is in the [bench guide](bench-guide.md)). The
    daemon polls the repo, so it needs no inbound access.
4. Optional, each a few lines of `config.yaml` (see the README):
     * `forge:` for commit statuses per gate and a PR comment. A fine-grained token with commit
       statuses and pull requests write access to the one repo
       ([security](security.md)).
     * `notify:` for a Slack, Matrix or Zulip room: failures on main, fixes, quarantines.
     * `report.url` if you serve `~/.local/share/jigworks/report` (any static file server), so
       statuses and messages link to the run.
     * `api.listen` and `jigworks token create` to start runs from your CI.

## Day to day

* **failed** means the code (or the test) is wrong, **incomplete** means the lab is: a broken
  board, a flaky cable. Incomplete runs stay *pending* on the forge, never green.
* A station that keeps failing is quarantined (you get a chat message); fix it, then
  `jigworks lab requalify <station>`.
* If the lab blocked a run you need merged, `jigworks override <run-id> --reason "..."`
  publishes it as success with your name. It's refused if any failure has a code or test
  diagnosis.
* `jigworks triage link <diagnosis-code-or-test> <issue-url>` marks a known problem; reports and
  PR comments show the link next to matching failures.
* `jigworks repro <job-id>` rebuilds a failed job's commit and reruns it on the same station,
  then tells you whether the outcome repeated and whether the toolchain changed since. A
  simulated job reruns with its original seed and its record is compared too: artifact, seed,
  outcome, measurements and consoles (host timestamps aside). `--exact` counts it reproduced only
  if all of those match, which BabbleSim and native_sim without a network do; a native_sim node
  on a network talks to the host's network stack, so its timings differ from run to run.
* Working on the bench: `jigworks lab drain <station>` before you unplug anything (it finishes
  its current job first); `jigworks lab lease <station>` for a Python shell with the board's
  handle while the scheduler keeps off it.
* Agents: `jigworks mcp` gives an MCP client (Claude Code, an IDE assistant) tools to start
  runs, wait for them and read records and logs; see [MCP server](mcp.md).
* Pull requests: with `pull_requests: true` on the repo (and an `events.pr` in the plan), PRs run
  too. PRs from forks by people without write access wait until you comment
  `/jigworks approve <sha>`: read the [security](security.md) page first.

## What we'd like back

After the first week and at the end of the month (a 30-minute call is fine):

1. **Setup time**: when you started, when the first hardware run passed, where you got stuck.
2. **Run counts**: `jigworks status --json` or the report's index page (runs per day, outcomes).
3. **Every wrong verdict**: a run marked `failed` that was really the lab, or `incomplete` that
    was really the code. Send the run id and, if you can, `results/runs/<id>/` as a tarball.
4. **Overrides you used**, and ones you wanted but were refused.
5. **What you worked around**: missing drivers, boards, plan features, report pages.

Results stay on your machine; Jigworks sends nothing anywhere except what you configure
(your forge, your chat room). Before sharing a results tarball, check it for anything
confidential: console logs and attachments are what your firmware printed.

File issues at https://github.com/jigworks-dev/jigworks/issues, or send them to the maintainer
directly if they include anything you'd rather not post publicly.
