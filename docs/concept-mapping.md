# Concept mapping

Jigworks borrows concepts and words, not code or formats. Where it uses another project's term,
it means the same thing; where the meaning differs, this page says so.

| Jigworks | Jumpstarter | OpenHTF | Allure | Notes |
| --- | --- | --- | --- | --- |
| Station | Exporter's devices | Station | – | A schedulable fixture: device slots plus instruments, served by one host |
| Station agent | Exporter | – | – | In-process in the POC; a daemon per bench host in Phase 2a |
| Driver | Driver | Plug | – | One capability (`power`, `flash`, `console`), small typed interface |
| Label / selector | Labels / selectors | – | – | Same idea; selectors add revision comparison |
| Lease | Lease | – | – | Exclusive, time-bounded, heartbeated; always ends in station teardown |
| DUT | DUT | DUT | – | `dut_id` is board-intrinsic when readable |
| Test, phase | – | Test, phase | Test, step | Phase results `continue/stop/repeat/skip/fail` as in OpenHTF |
| Measurement, validator | – | Measurement, validator | – | Values stored in SI base units; marginal limits as in OpenHTF |
| Diagnosis | – | Diagnosis | – | Adds a **kind** (station/code/test/info) that decides `broken` vs `failed` |
| Attachment | – | Attachment | Attachment | Console logs and driver actions are attached automatically |
| Test record | – | Test record | Result | Own JSON format, one per attempt |
| `broken` | – | – | `broken` | **Narrower than Allure:** station, infrastructure or test defect only; the result says nothing about the code |
| Flaky | – | – | Flaky | Passed and failed on the same artifact and history key; `broken` never counts |
| Category, history, known issue | – | – | Same | Categories file and known issues arrive in Phase 2a |
| Plan, run, job, variant, gate | – | – | – | Jigworks's own orchestration layer |

Links: [Jumpstarter](https://jumpstarter.dev) · [OpenHTF](https://www.openhtf.com/concepts) · [Allure](https://allurereport.org)
