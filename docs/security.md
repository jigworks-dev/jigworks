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
* The daemon's API is a Unix socket readable only by its owner (mode 0600). There is no network
  API yet.
* Keep the lab on its own VLAN, with outbound access only to the coordinator and your git remote.
* Secrets: Jigworks stores none. Builds and tests inherit the environment of the process that
  runs them, so don't run the daemon with credentials it doesn't need.
