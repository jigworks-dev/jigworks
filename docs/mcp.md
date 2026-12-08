# MCP server (`jigworks mcp`)

`jigworks mcp` serves the daemon's API as [MCP](https://modelcontextprotocol.io) tools over
stdio, so an agent (Claude Code, an IDE assistant) can start runs, wait for them and read why a
test failed. Each tool is one API call; the server keeps no state of its own except the leases it
took (below).

Install the extra: `pip install 'jigworks[mcp]'`.

## Connecting

On the daemon's machine it uses the daemon's Unix socket, like the CLI:

```json
{ "mcpServers": { "jigworks": { "command": "jigworks", "args": ["mcp"] } } }
```

From another machine, point it at the daemon's TCP API (behind your TLS proxy) with a token:

```json
{
  "mcpServers": {
    "jigworks": {
      "command": "jigworks",
      "args": ["mcp", "--url", "https://ci.example.com"],
      "env": { "JIGWORKS_TOKEN": "..." }
    }
  }
}
```

Over TCP the daemon's own rules apply: runs only of its configured repos (no local plan
directories), and the token's scopes (`read` for the read tools, `submit` for `start_run`, `lab`
for `repro_job` and leases). Create one with `jigworks token create agent -s read -s submit`.

## Tools

| Tool | What it does |
| --- | --- |
| `status` | Queue, running jobs, stations, leases, agents |
| `list_stations` | Stations with state, health and labels |
| `list_runs` | Recent runs, newest first |
| `get_run` | A run with its jobs and gates |
| `start_run` | Run a local plan directory, or a repo at a ref or commit; filters for tests, targets, kinds (`host`, `emulated`, `hardware`), variants; optionally wait |
| `wait_for_run` | Wait (up to 30 minutes) for a run to finish |
| `get_test_record` | A job's test record: phases, measurements and limits, cases, diagnoses |
| `list_attachments` | A job attempt's files (console logs, runner logs, series CSVs) |
| `read_attachment` | An attachment's text, the end by default (`max_bytes`) |
| `repro_job` | Rebuild a job's commit and rerun it on the same station |
| `lease_station` | Reserve a station for someone at the bench; held while the server runs |
| `end_lease` | Give a leased station back |

The read tools are marked read-only. Outcomes follow the CLI's: `failed` is the code's (or the
test's) fault, `incomplete` the lab's; each diagnosis carries a `kind` (`code`, `test`,
`station`, `info`) that says which.

Leases taken through `lease_station` are kept alive by the MCP server's heartbeats and ended
when it exits, so a forgotten lease ends with the agent's session.
