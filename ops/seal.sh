#!/usr/bin/env bash
set -euo pipefail
cluster() { kubectl --context kind-orch -n orch "$@"; }
seal() {
  kubeseal --context kind-orch --controller-namespace sealed --controller-name sealed-secrets --format yaml | cluster apply -f -
}
if [[ ${1:-database} == discord ]]; then
  read -rs -p "Discord webhook URL " url
  printf '%s' "$url" | cluster create secret generic discord --from-file=url=/dev/stdin --dry-run=client -o yaml | seal
  cluster apply -f ops/discord.yaml
else
  if cluster get sealedsecret database -o name | grep -q database; then
    echo "Database already sealed. Skipping rotation."
    exit 0
  fi
  password=$(openssl rand -hex 24)
  printf 'password=%s\nurl=postgres://postgres:%s@postgres:5432/postgres\n' "$password" "$password" |
    cluster create secret generic database --from-env-file=/dev/stdin --dry-run=client -o yaml | seal
fi
