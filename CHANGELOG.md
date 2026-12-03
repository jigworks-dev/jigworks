# Changelog

Versions are git tags (`vX.Y.Z`); the package version comes from them.

## Unreleased (Phase 2a, M2)

* The daemon's API moves to FastAPI (served by uvicorn): the CLI's Unix socket as before, plus
  an optional TCP listener (`api.listen`) where every request needs a token
  (`jigworks token create|list|revoke`; scopes `read`, `submit`, `lab`, `admin`).
* New endpoints: `/runs` (list), `/runs/{id}/jobs`, `/jobs/{id}`, `/jobs/{id}/record`,
  `/jobs/{id}/attachments[/{name}]`, `/stations`, `/stations/{id}/events`, `/leases`. OpenAPI
  document committed as `schemas/openapi.json`.
* Webhooks on `/hooks` for GitHub, GitLab and Forgejo/Gitea (`repos[].webhook_secret`): a
  verified push or tag polls the repo at once. Pull request webhooks are ignored until M4.
* Scheduled runs: plan events with `cron` start runs on the default branch.
* Run records gain `requested_by` (the token's name for runs started over TCP).

## Phase 2a, M1

* The index runs on PostgreSQL too (`jigworks[postgres]`, `$JIGWORKS_INDEX_URL`); CI runs the
  whole suite on both databases.
* nRF device ID read with `nrfutil device read` (FICR DEVICEID); `nrfjprog` no longer needed.
* Tool calls that time out kill their whole process group; a tool stuck in the kernel (a hung
  `uhubctl`) is abandoned after 2 s instead of blocking the station for minutes.
* Format compatibility fixtures: v1 plan, inventory and results from the reference bench must
  keep loading.
* Release plumbing: version from git tags, wheel checked in CI, tagged releases build a draft
  GitHub release.

## 0.1.0 (Phase 1: proof of concept)

Plans, job graphs and local builds with provenance; stations with `uhubctl`, `west`,
`esptool`, `pyocd` and `serial` drivers; the test kit, QEMU and Twister runners; the daemon,
queue, leases and git poller; canaries, station health, `broken` vs `failed` and retries on a
sibling; the index, gates and static report; `jigworks init` with board detection. Verified on
the reference bench ([decision 0003](docs/decisions/0003-phase1-review.md)).
