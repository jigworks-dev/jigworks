# Security and trust

**Jigworks runs code on your machine and your boards.** Most of what it runs is your own:
firmware and tests from your repo's branches. Since 0.3 it can also run pull requests, and a
pull request from someone else's fork is code you haven't read. This page is what Jigworks
does about that, and what it doesn't.

## Who is trusted (decision D17)

| Code | Trust | Builds, host and emulated tests | Hardware |
| --- | --- | --- | --- |
| A push to a branch or tag of a polled repo | trusted | yes | yes |
| A PR from a branch of the repo itself | trusted | yes | yes |
| A PR from a fork, by someone with write access | trusted | yes | yes |
| A PR from a fork, by anyone else | untrusted | `trust.untrusted: build` only | after approval |
| Any PR when no `forge` is configured (authors can't be checked) | untrusted | as above | after approval |
| A commit on no branch or tag, whoever asks for it (API, `enqueue`) | untrusted | as above | after approval |

* PRs only run with `repos[].pull_requests: true` **and** an `events.pr` in the plan on the
  default branch: a fork can't opt a repo in by editing its own copy of the plan.
* **Approval is per commit.** A maintainer (someone with write access) reviews the commit, then
  comments `/jigworks approve <sha>` on the PR (the command must name the commit, so a push that
  lands while they type isn't approved by accident) or runs `jigworks approve <sha>` (the `lab`
  scope over TCP). The commit reruns as `approved`; a new push needs a new approval.
  Approvals are kept in `<home>/approvals.json`.
* An untrusted run's held jobs are `skipped` with reason `pending_approval`; the run is
  `awaiting_approval`, which the forge shows as pending, and the PR comment says how to approve.
* Twister hardware variants flash with Twister's own tooling, past the guardrails below, so they
  run only for trusted code, never for approved fork commits.

## What untrusted code can still do

**`trust.untrusted: wait` (the default) runs nothing from a fork PR until it's approved.**
Choose `build` only on a bench host with nothing else on it: builds run CMake, west and
compilers on the PR's code, and emulated tests run the PR's test code, all **as the daemon's
user**. Jigworks keeps secrets out of their environment (below), but it is **not a sandbox**: that
code can read any file the daemon's user can (including a `secrets.env`), reach the network, and
leave processes behind. If you need `build` for strangers' PRs, run the daemon as its own user
with nothing else in its home, and keep the host on its own VLAN.

Approved code runs on your boards with the same rights as trusted code. Approve only what you've
read.

## Environments

* **Every run** loses the daemon's own secrets: the variables `config.yaml` reads with
  `env:NAME` (forge tokens, chat webhook URLs, webhook secrets) and `JIGWORKS_INDEX_URL` (it
  can hold a database password). Builds and tests never need them.
* **Untrusted and approved runs** get an allowlist only: `PATH`, `HOME`, locale, `ZEPHYR_*`,
  `IDF_*`, toolchain paths, `JIGWORKS_*` and whatever `trust.env_allow` adds; then anything named
  like a secret (`*TOKEN*`, `*SECRET*`, `*PASSW*`, `*_KEY`, `*AUTH*`, ...) is dropped even if a
  pattern allowed it. `SSH_AUTH_SOCK` is not passed, so fork code can't use your SSH agent.

## Boards: flash guardrails

Before any flash (a test's, a canary's, one from `jigworks lab lease`), Jigworks refuses images
that would lock or permanently change the part:

* Intel HEX data in nRF52 `UICR.APPROTECT`, nRF53/nRF91 `APPROTECT`, `SECUREAPPROTECT` and
  `ERASEPROTECT` (except the erased value and the values that keep debug open), and in STM32
  option bytes (RDP level 2 is permanent).
* Build configuration that locks debug access or burns eFuses at first boot:
  `CONFIG_NRF_APPROTECT_LOCK`, `CONFIG_NRF_SECURE_APPROTECT_LOCK`, ESP32 secure boot and flash
  encryption.

The refusal is a `guardrail_refused` diagnosis of kind `code`: the image asked for it. A device
that is meant to test production lock-down sets `allow_protection_writes: true` in the
inventory; only do that for boards you're willing to lose. Firmware that writes these registers
itself at runtime (not through its image or Kconfig) isn't caught: review it.

After every job and lease, stations with a canary are reflashed with it
(`health.reflash_after_job`), so no test's firmware is left running on the board.

## The daemon and its API

* The API is a Unix socket readable only by its owner (mode 0600). The TCP listener
  (`api.listen`) is off by default; when on, every request needs a token (`jigworks token`),
  stored hashed in `tokens.json` (mode 0600) with scopes `read`, `submit`, `lab`, `admin`. It
  speaks plain HTTP: put TLS in front with a reverse proxy (e.g. Caddy) if it leaves the host.
* Over TCP a run can only be of a repo in `config.yaml`, never a URL or local path the caller
  names: either would be code the daemon runs. Callers never choose a run's trust.
* `lab` scope: requalify, drain, leases, overrides, approvals, repro.
* Webhooks need the repo's `webhook_secret` (HMAC for GitHub and Forgejo/Gitea, the token header
  for GitLab). A verified push only makes the daemon poll the repo, so a webhook can't start
  anything polling wouldn't.
* An override (`jigworks override`) is refused unless every failed or broken job has only
  station diagnoses; the run records who and why.

## Remote agents

* An `agent` token can register stations and nothing else. The coordinator keeps each agent's key
  in `<home>/agents/*.yaml` (mode 0600).
* The agent's API can power, flash and read every board it serves. Every request needs the
  agent's key or a lease token, but the API is plain HTTP: keep agents and the coordinator on a
  private network or put TLS in front.
* The agent checks the flash guardrails itself; it doesn't trust the coordinator to have checked.

## Forge tokens and chat webhooks

Forge tokens (`repos[].forge.token`) need only what Jigworks uses:

* **GitHub** fine-grained token on the one repo: **Commit statuses: write**, **Pull requests:
  write**, and **Metadata: read** (to check a PR author's or approver's write access).
* **GitLab**: a project access token with `api` scope and the Developer role.
* **Forgejo/Gitea**: `write:repository` and `write:issue`.

PR comments are posted as the token's owner, so that account appears on every PR. A bot account
(or a GitHub App, later) keeps your own name off them. Chat webhook URLs are secrets too:
anyone with one can post.

Keep the lab on its own VLAN, with outbound access only to the coordinator and your git remote.
