#!/usr/bin/env bash
# Rebuild exactly the source revision declared in Git.
set -euo pipefail
tag=$(awk -F'"' '/^tag:/{print $2}' deploy/values.yaml)
base=$(awk '/^registry:/{print $2}' deploy/values.yaml)
for role in api worker; do
  image="$base/$role:$tag"
  git archive "$tag" app/demo.py app/__init__.py requirements.txt Dockerfile.platform |
    docker build --target "$role" -t "$image" -f Dockerfile.platform -
  trivy image --scanners vuln --severity CRITICAL --exit-code 1 "$image"
  kind load docker-image --name orch "$image"
done
