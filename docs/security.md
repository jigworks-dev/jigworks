# Security and trust (POC)

**The POC assumes a trusted lab on a trusted network.** It runs only code you trust: your own
firmware and test code, on your own machine. Don't point it at untrusted pull requests.

* Everything runs in one process tree on one host; test code runs with your user's rights and
  full USB access.
* The poller only watches branches and tags the plan names. Pull-request refs are never polled.
* Twister flashes through its own runner; driver guardrails (refusing fuse and debug-lock writes)
  arrive in Phase 2a, with trust levels and per-commit approval for untrusted runs.
* Station teardown powers the board off (or resets it) after every lease; reflashing a known image
  on teardown arrives in Phase 2a.
* The daemon's API is a Unix socket readable only by its owner (mode 0600). The TCP listener
  (`api.listen`) is off by default; when on, every request needs a token (`jigworks token`),
  stored hashed in `tokens.json` (mode 0600) with scopes `read`, `submit`, `lab`, `admin`. It
  speaks plain HTTP: put TLS in front with a reverse proxy (e.g. Caddy) if it leaves the host.
* Over TCP a run can only be of a repo in `config.yaml`, never a URL or local path the caller
  names: either would be code the daemon runs.
* Webhooks need the repo's `webhook_secret` (HMAC for GitHub and Forgejo/Gitea, the token header
  for GitLab). A verified push only makes the daemon poll the repo, so a webhook can't start
  anything polling wouldn't. Pull request webhooks are ignored until trust levels exist.
* Forge tokens (`repos[].forge.token`) need only what publishing uses. GitHub fine-grained
  token: **Commit statuses: write** and **Pull requests: write** on the one repo. GitLab: a
  project access token with `api` scope and the Developer role. Forgejo/Gitea: `write:repository`
  and `write:issue`. Chat webhook URLs are secrets too (anyone with one can post).
* An override (`jigworks override`) is refused unless every failed or broken job has only
  station diagnoses; it needs the `lab` scope over TCP, and the run records who and why.
* Keep the lab on its own VLAN, with outbound access only to the coordinator and your git remote.
* Secrets: forge tokens and chat webhook URLs are read from `config.yaml` or, better, from the
  environment (`env:NAME`). Builds and tests inherit the daemon's environment and run as its
  user, so **test code can read them**. That is acceptable only while all test code is trusted;
  untrusted runs (Phase 2a M4) will get a scrubbed environment. Don't run the daemon with
  credentials it doesn't need.
