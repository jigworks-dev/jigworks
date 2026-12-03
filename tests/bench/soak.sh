#!/bin/sh
# Success criterion 2: N consecutive hardware runs; every non-pass is listed for a hand audit
# ("was this lab failure reported as failed?").
# Usage: tests/bench/soak.sh <plan-dir> [N] [extra jigworks run args...]
set -eu
PLAN=${1:?plan dir}
N=${2:-100}
shift 2 2>/dev/null || shift $#
OUT=${SOAK_OUT:-soak-$(date +%Y%m%d-%H%M%S).tsv}
printf 'n\trun_id\toutcome\tjob\tstatus\tstation\tdiagnoses\n' > "$OUT"
i=1
while [ "$i" -le "$N" ]; do
  json=$(jigworks run "$PLAN" --only hardware --json "$@" || true)
  echo "$json" | python3 -c '
import json, sys
n = sys.argv[1]
d = json.load(sys.stdin)["data"]
for j in d["jobs"]:
    if j["status"] != "passed":
        print("\t".join([n, d["run_id"], d["outcome"], j["key"], j["status"], j.get("station_id") or "", ",".join(j["diagnoses"])]))
' "$i" >> "$OUT"
  echo "run $i/$N done"
  i=$((i + 1))
done
echo "non-passing jobs: $(($(wc -l < "$OUT") - 1)); audit every 'failed' row in $OUT"
echo "SOAK-DONE"
