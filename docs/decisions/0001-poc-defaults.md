# 0001 · POC implementation defaults

Status: accepted (Dec 2026). Proposed in `docs/implementation_plan.md` §2 and approved with it.

| # | Decision |
| --- | --- |
| D1 | Jigworks home: `$JIGWORKS_HOME`, default `~/.local/share/jigworks/` (`results/`, `artifacts/`, `index.db`, `work/`, `config.yaml`). Station locks are host-wide (`/tmp/jigworks-locks-<uid>`, or `$JIGWORKS_LOCK_DIR`), so two homes on one bench host never drive the same board. |
| D2 | Inventory: `--inventory`, else `config.yaml: inventory`, else `./lab/`. |
| D3 | Daemon config is `config.yaml` in the home (schema in `schemas/config.schema.json`). |
| D4 | CLI ↔ daemon: HTTP over a Unix socket (`daemon.sock`; a short path under `/tmp` when the home path is too long for a socket). |
| D5 | Build dirs are kept in `work/builds/<artifact>` (LRU, `build_cache_size`); flashing uses `west flash -d <dir> --hex-file <stored hex>`. `runners.yaml`, `.config` and the QEMU command line are stored with the artifact. |
| D6 | Plan v1 subset: see `jigworks check` "not supported yet" diagnostics. |
| D7 | IDs are type-prefixed ULIDs (`r_`, `j_`, `l_`). |
| D8 | ROM/RAM from the linker memory report, else ELF section sums. |
| D9 | Health defaults in `config.yaml: health` (canary idle 30 min, EWMA α 0.3, quarantine at 0.5 over ≥ 4 jobs, retry budget 2, 3 requalify cycles). `canary_idle: null` disables canaries before a lease. |
| D10 | Own units module; bare numbers are SI base units, strings carry units (`"15uA"`). |
| D11 | uv, ruff, pyright, pytest; GitHub Actions. |
