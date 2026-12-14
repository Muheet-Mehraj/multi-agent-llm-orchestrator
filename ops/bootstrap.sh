#!/usr/bin/env bash
set -euo pipefail
kind create cluster --name orch --image kindest/node:v1.32.2 --config - <<'YAML'
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
networking:
  disableDefaultCNI: true
  podSubnet: 192.168.0.0/16
YAML
cluster() { kubectl --context kind-orch "$@"; }
cluster apply -f https://raw.githubusercontent.com/projectcalico/calico/v3.29.3/manifests/calico.yaml
cluster wait --for=condition=Ready node --all --timeout=300s
terraform -chdir=infra init
terraform -chdir=infra apply
