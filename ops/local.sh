#!/bin/bash
set -eu
export ANTHROPIC_API_KEY=dummy-key MOCK_LATENCY_SECONDS=0.6 WORKER_LEASE_SECONDS=6
python -m uvicorn app.main:app --port 8000 &
api=$!
python -m app.worker.main &
worker=$!
trap 'kill "$api" "$worker" 2>/dev/null || true' EXIT
export TEST_WORKER_PID=$worker
for i in {1..30}; do
  if curl -fs localhost:8000/health && curl -fs localhost:18081/health; then break; fi
  sleep 1
done
python ops/chaos.py --local
