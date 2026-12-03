# Format compatibility fixtures

Files written by released versions of Jigworks. **Never edit them**: a later version must keep
reading them (`tests/unit/test_compat.py`). When a format changes, add a new directory
(`v2/`, ...) next to the old ones.

* `v1/plan/jigworks.yaml`: plan v1 (the example project's plan at Phase 1).
* `v1/lab/stations.yaml`: inventory v1, the reference bench's, as edited by hand and by tools.
* `v1/results/`: a power-drill run from the reference bench: a build, a hardware attempt
  `broken` with `device_gone`, and its retry on the sibling station, passed. Paths scrubbed.
