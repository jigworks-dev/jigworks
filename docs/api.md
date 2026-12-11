# HTTP API reference

The daemon serves this API on its Unix socket (`<home>/daemon.sock`; the CLI uses it, no token)
and, with `api.listen` in `config.yaml`, on TCP, where every call except `/hooks` needs
`Authorization: Bearer <token>` with the scope shown. A token with `admin` has every scope.
Create tokens with `jigworks token create <name> -s <scope>`. Put TLS in front with a reverse
proxy ([operating](operating.md)).

Errors are JSON: `{"error": "..."}` with the HTTP status. Over TCP, `POST /runs` accepts only
the daemon's configured repos (`plan_root` and `inventory` are local-only), and `by` fields are
replaced by the token's name.

This page is generated from [`schemas/openapi.json`](https://github.com/jigworks-dev/jigworks/blob/main/schemas/openapi.json); regenerate both
with `python -m jigworks.plan.schema` and `python -m jigworks.api.reference > docs/api.md`.

| Scope | Allows |
| --- | --- |
| `read` | Runs, jobs, records, attachments, stations, leases, agents, status |
| `submit` | Starting runs |
| `lab` | Leases, drain, requalify, repro, override, approvals |
| `agent` | A `jigworks agent` registering its stations |
| `admin` | Everything, and shutting the daemon down |

## Runs

### `GET /runs`

Recent runs, newest first.

Scope: `read`.

| Parameter | In | Type | Required | Default |
| --- | --- | --- | --- | --- |
| `limit` | query | integer |  | `50` |
| `project` | query | string |  |  |

Returns 200: list of object.

### `POST /runs`

Start a run: one of the daemon's repos at a ref or commit (or, locally, a plan directory).

Scope: `submit`.

Body: `SubmitRequest`

| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `commit` | string |  |  |  |
| `event` | string |  | `"manual"` |  |
| `filters` | FiltersIn |  |  |  |
| `inventory` | string |  |  | Local inventory path (Unix socket only) |
| `plan_root` | string |  |  | Local plan directory (Unix socket only) |
| `priority` | `release` \| `interactive` \| `pr` \| `nightly` \| `background` |  | `"interactive"` |  |
| `project` | string |  |  |  |
| `ref` | string |  |  |  |
| `repo` | string |  |  | Repo URL; over TCP one of the daemon's repos |
| `requested_by` | string |  |  | Set from the token over TCP |
| `station` | string |  |  |  |
| `trigger` | `manual` \| `api` \| `hook` |  |  | hook: a git post-receive hook (jigworks enqueue); over TCP always api |

`filters` (`FiltersIn`):

| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `builds_only` | boolean |  | `false` |  |
| `kinds` | list of string |  |  |  |
| `targets` | list of string |  |  |  |
| `tests` | list of string |  |  |  |
| `variants` | list of string |  |  |  |

Returns 201: `SubmitResponse`.

### `GET /runs/{run_id}`

A run record: outcome, jobs, gates.

Scope: `read`.

| Parameter | In | Type | Required | Default |
| --- | --- | --- | --- | --- |
| `run_id` | path | string | yes |  |

Returns 200: `RunRecord`.

### `GET /runs/{run_id}/events`

A run's events after `after`; waits up to `wait` seconds for new ones (long poll).

Scope: `read`.

| Parameter | In | Type | Required | Default |
| --- | --- | --- | --- | --- |
| `run_id` | path | string | yes |  |
| `after` | query | integer |  | `0` |
| `wait` | query | number |  | `10` |

Returns 200: `RunEvents`.

### `GET /runs/{run_id}/jobs`

A run's jobs, as indexed (status, station, attempts, timings).

Scope: `read`.

| Parameter | In | Type | Required | Default |
| --- | --- | --- | --- | --- |
| `run_id` | path | string | yes |  |

Returns 200: list of object.

### `POST /runs/{run_id}/override`

Publish a run the lab blocked as success, with who and why; refused if any failure is the code's or the test's.

Scope: `lab`.

| Parameter | In | Type | Required | Default |
| --- | --- | --- | --- | --- |
| `run_id` | path | string | yes |  |

Body: `OverrideRequest`

| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `by` | string |  |  | Who decided; set from the token over TCP |
| `reason` | string | yes |  |  |

Returns 200: object.

### `GET /status`

The queue, running jobs, stations, active leases and agents.

Scope: `read`.

Returns 200: object.

## Jobs and records

### `GET /jobs/{job_id}`

A job and its diagnoses.

Scope: `read`.

| Parameter | In | Type | Required | Default |
| --- | --- | --- | --- | --- |
| `job_id` | path | string | yes |  |

Returns 200: object.

### `GET /jobs/{job_id}/attachments`

The files of a job attempt.

Scope: `read`.

| Parameter | In | Type | Required | Default |
| --- | --- | --- | --- | --- |
| `job_id` | path | string | yes |  |
| `attempt` | query | integer |  |  |

Returns 200: object.

### `GET /jobs/{job_id}/attachments/{name}`

One file of a job attempt.

Scope: `read`.

| Parameter | In | Type | Required | Default |
| --- | --- | --- | --- | --- |
| `job_id` | path | string | yes |  |
| `name` | path | string | yes |  |
| `attempt` | query | integer |  |  |

Returns 200: the file's bytes.

### `GET /jobs/{job_id}/record`

A job's test record (the last attempt unless `attempt` is given).

Scope: `read`.

| Parameter | In | Type | Required | Default |
| --- | --- | --- | --- | --- |
| `job_id` | path | string | yes |  |
| `attempt` | query | integer |  |  |

Returns 200: `TestRecord`.

### `POST /jobs/{job_id}/repro`

Rebuild the job's commit and rerun it, on the same station unless told otherwise.

Scope: `lab`.

| Parameter | In | Type | Required | Default |
| --- | --- | --- | --- | --- |
| `job_id` | path | string | yes |  |

Body: `ReproRequest`

| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `any_station` | boolean |  | `false` |  |
| `by` | string |  |  |  |
| `station` | string |  |  |  |

Returns 201: object.

## Stations and leases

### `GET /leases`

Active leases.

Scope: `read`.

Returns 200: list of object.

### `POST /leases`

Lease a station to a person for interactive work (`jigworks lab lease`).

Scope: `lab`.

Body: `LeaseRequest`

| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `by` | string |  |  |  |
| `seconds` | number |  | `1800` | How long; at most a day |
| `selector` | string | yes |  | A station id, or labels: board=nrf52840dk[,k=v] |

Returns 201: object.

### `POST /leases/{lease_id}/end`

End a lease: the station's teardown (and canary reflash) runs.

Scope: `lab`.

| Parameter | In | Type | Required | Default |
| --- | --- | --- | --- | --- |
| `lease_id` | path | string | yes |  |

Returns 200: object.

### `POST /leases/{lease_id}/heartbeat`

Keep a lease alive; 410 once it has ended or was revoked.

Scope: `lab`.

| Parameter | In | Type | Required | Default |
| --- | --- | --- | --- | --- |
| `lease_id` | path | string | yes |  |

Returns 200: object.

### `GET /stations`

Stations with their state, health, owner and labels.

Scope: `read`.

Returns 200: list of StationOut.

### `POST /stations/{station_id}/drain`

Take a station out of scheduling; a busy one drains when its job or lease ends.

Scope: `lab`.

| Parameter | In | Type | Required | Default |
| --- | --- | --- | --- | --- |
| `station_id` | path | string | yes |  |

Body: `DrainRequest`

| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `by` | string |  |  |  |
| `reason` | string |  | `""` |  |

Returns 200: object.

### `GET /stations/{station_id}/events`

A station's recent events (state changes, canaries, quarantines). Use `~` for `/` in the id.

Scope: `read`.

| Parameter | In | Type | Required | Default |
| --- | --- | --- | --- | --- |
| `station_id` | path | string | yes |  |
| `limit` | query | integer |  | `50` |

Returns 200: list of object.

### `POST /stations/{station_id}/requalify`

Return a quarantined or suspect station to ready after repeated canary cycles pass.

Scope: `lab`.

| Parameter | In | Type | Required | Default |
| --- | --- | --- | --- | --- |
| `station_id` | path | string | yes |  |

Returns 200: object.

### `POST /stations/{station_id}/undrain`

Return a drained station to scheduling.

Scope: `lab`.

| Parameter | In | Type | Required | Default |
| --- | --- | --- | --- | --- |
| `station_id` | path | string | yes |  |

Body: `ByRequest`

| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `by` | string |  |  |  |

Returns 200: object.

## Decisions

### `POST /approvals`

Approve an untrusted commit (a fork PR head): its hardware jobs run (D17).

Scope: `lab`.

Body: `ApproveRequest`

| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `by` | string |  |  |  |
| `commit` | string | yes |  | SHA (or a 7+ digit prefix) |

Returns 200: object.

## Agents

### `GET /agents`

Registered remote agents and their link health.

Scope: `read`.

Returns 200: object.

### `POST /agents/register`

A `jigworks agent` offers its stations; repeated every few seconds as its heartbeat.

Scope: `agent`.

Body: `AgentRegistration`

| Field | Type | Required | Default | Description |
| --- | --- | --- | --- | --- |
| `builds` | list of string |  | `[]` |  |
| `busy` | list of string |  | `[]` |  |
| `holds` | list of string |  | `[]` |  |
| `key` | string | yes |  |  |
| `leases` | object |  | `{}` |  |
| `name` | string | yes |  |  |
| `profile` | object |  | `{}` |  |
| `protocol` | integer |  | `1` |  |
| `stations` | list of object |  | `[]` |  |
| `url` | string | yes |  |  |
| `version` | string |  | `""` |  |

Returns 200: object.

## Webhooks

### `POST /hooks`

Forge webhooks (GitHub, GitLab, Forgejo/Gitea), verified by the repo's shared secret instead of a token: a push makes the daemon poll that repo now.

No token: verified by the webhook's secret.

Returns 200: `HookResult`.

## Daemon

### `POST /shutdown`

Stop the daemon (running jobs finish their teardown).

Scope: `admin`.

Returns 202: `Ok`.
