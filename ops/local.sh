#!/bin/bash
set -eu
python -m app.demo api &
api=$!
python -m app.demo worker &
worker=$!
trap 'kill "$api" "$worker" 2>/dev/null || true' EXIT
export TEST_WORKER_PID=$worker
for i in {1..30}; do
  if curl -fs localhost:8000/health && curl -fs localhost:18081/health; then break; fi
  sleep 1
done
python ops/chaos.py --local
