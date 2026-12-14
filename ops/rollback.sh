#!/usr/bin/env bash
# Observe an already pushed revision after Argo reconciles it.
set -euo pipefail
expected=${1:?specify the expected revision label}
cluster() { kubectl --context kind-orch "$@"; }
cluster -n argocd annotate application orch argocd.argoproj.io/refresh=hard --overwrite
for _ in {1..90}; do
  current=$(cluster -n orch get deployment api -o jsonpath='{.spec.template.metadata.labels.revision}')
  if [[ $current == "$expected" ]]; then
    for name in api worker; do
      cluster -n orch rollout status deployment/"$name" --timeout=180s
      [[ $(cluster -n orch get deployment "$name" -o jsonpath='{.spec.template.metadata.labels.revision}') == "$expected" ]]
    done
    cluster -n orch get pods -L revision
    exit 0
  fi
  sleep 4
done
exit 1
