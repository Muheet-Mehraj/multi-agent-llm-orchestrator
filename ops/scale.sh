#!/usr/bin/env bash
set -euo pipefail
cluster() { kubectl --context kind-orch -n orch "$@"; }
workers() { cluster get deployment worker -o jsonpath='{.status.readyReplicas}'; }
[[ $(workers) == 1 ]] || { echo "Start with one ready worker"; exit 1; }
k6 run ops/load.js > load.log 2>&1 &
load=$!
peak=1
for i in {1..90}; do
  ready=$(workers)
  depth=$(cluster exec deploy/postgres -- psql -U postgres -Atc "SELECT count(*) FROM jobs WHERE idempotency_key IS NOT NULL AND status IN ('PENDING','RUNNING')")
  echo "$(date -u +%T) ready=${ready:-0} depth=$depth"
  if (( ready > peak )); then peak=$ready; fi
  if (( peak > 1 && ready == 1 && depth == 0 )) && ! kill -0 "$load" 2>/dev/null; then
    wait "$load"
    echo "Observed 1 -> $peak -> 1 workers"
    exit 0
  fi
  sleep 5
done
echo "Scale cycle incomplete. Check load.log, HPA conditions and KEDA logs."
exit 1
