# Orchestrator on Kubernetes

GitOps, autoscaling and observability at zero cloud cost

[24-second results video](local-demo.mp4) · [Workflow](../.github/workflows/platform.yml) · [Chart](../deploy)

The chart runs an isolated offline FastAPI workload in `app/demo.py`. It exercises the delivery path with three seconds of simulated work and a deterministic answer. The original Compose API runs `/query` in process and uses provider credentials. Its SSE pipeline, prompts and existing worker stay unchanged. No paid LLM key is present in either platform image. Use synthetic queries only.

```mermaid
flowchart LR
  Git[Git deploy/] --> Argo[Argo CD]
  Terraform --> Argo
  Terraform --> KEDA
  Terraform --> Prom[Prometheus]
  Argo --> API[FastAPI]
  Argo --> W[Worker deployment]
  k6 -->|port forward| API
  API -->|insert by UUID| DB[(PostgreSQL)]
  API -->|publish due IDs| Q[(Redis list)]
  Q -->|BLPOP| W
  W -->|conditional claim and result| DB
  Q -->|LLEN| KEDA --> HPA --> W
  API -->|metrics| Prom
  W -->|metrics| Prom
  Prom --> Grafana
  Prom --> Alertmanager --> Discord
  W --> Alloy --> Loki --> Grafana
```

## Local setup

Use a Linux Docker host or Docker Desktop with working cgroups. Allow roughly 4 CPUs, 10–12 GiB RAM and 25 GiB free storage for this single-node lab. Install Git, Bash, Docker, kind 0.27, kubectl 1.32, Helm 3, Terraform 1.11, Trivy, kubeseal, OpenSSL, k6 and Python 3.12 with httpx. Public charts and images require internet access. No cloud account or paid API is needed.

Run from the repository root with the standard ~/.kube/config. The bootstrap creates the orch cluster, changes kubectl context, installs Calico to enforce NetworkPolicy and prompts for the Terraform plan. Confirm the context is kind-orch. Terraform creates five namespaces and six Helm releases. Keep local state private.

```bash
git switch codex/local-kubernetes
bash ops/bootstrap.sh
bash ops/seal.sh
bash ops/load-images.sh
kubectl --context kind-orch apply -f ops/app.yaml
kubectl -n argocd get application orch -w
```

Wait for Synced and Healthy. In another terminal run the following.

```bash
kubectl --context kind-orch -n orch get pods,pvc,scaledobject,hpa
kubectl --context kind-orch -n orch port-forward svc/api 8000:8000
```

The first seal creates one random password and matching database URL, encrypts them with the cluster public key and applies the SealedSecret. Keep the controller key with the volumes if you need to restore data. Do not rotate the password by replacing the Secret alone. The database initializes credentials only on first boot.

The initial tag identifies the Git commit containing the Docker build inputs. The loader builds from that archive, scans both targets and loads them into kind. A main push publishes both full SHA tags to GHCR after verification and both scans. To promote, check package pull permissions, update the tag in deploy/values.yaml to the published SHA, then push the change to the tracked branch. For a private package use local loading or configure pull credentials. After merging, change targetRevision in ops/app.yaml to main and reapply it. Keep the referenced source commit reachable if squashing.

## Recovery and scale tests

Start with one idle worker and a running API port forward.

```bash
python ops/chaos.py
bash ops/scale.sh | tee scale.log
kubectl -n orch exec deploy/postgres -- psql -U postgres -c \
  'SELECT status, count(*), count(result), max(attempts) FROM demo_jobs GROUP BY status'
```

The chaos test force-deletes the pod that owns the first attempt. PostgreSQL retains the request. The API republishes overdue jobs after a 15-second lease, including crashes between BLPOP and claim. Redis LPOS avoids reinserting an ID already waiting. Each worker claims a queued row atomically and can commit only for its current attempt. A duplicate ID with the same input returns the existing row. A different input yields HTTP 409. This gives one stored result with at-least-once execution. External side effects would need their own idempotency keys. The fixed lease assumes short mock jobs. Longer jobs require lease renewal.

Each worker runs one job at a time. Waiting jobs accumulate even when CPU use stays low. KEDA targets four waiting IDs per worker with a range of 1–6. The chart omits worker replicas so Argo leaves scaling to HPA. The 45-second scale-down window absorbs short dips. The script samples ready workers and queue depth every five seconds and fails unless the observed peak exceeds one and returns to one with an empty queue. Inspect load.log for submission failures and verify terminal row counts separately. A zero queue can still mean in-flight jobs.

## Monitoring and alert drill

```bash
kubectl -n monitoring get secret monitor-grafana -o jsonpath='{.data.admin-password}' | base64 -d
kubectl -n monitoring port-forward svc/monitor-grafana 3000:80
```

Open http://localhost:3000 as admin. Select **Orchestrator jobs** for depth, ready replicas, p95 submission-to-completion time and five-minute retry and failure counts. Select Loki in Explore and query `{app="worker"} |= "claimed"`. Histogram estimates need multiple scrapes and completed jobs. Metrics reset with pods, so use PostgreSQL for exact counts.

Optional Discord delivery sends alerts externally. Supply a webhook only for a channel you manage. Wait for Prometheus to scrape the worker before submitting the failure.

```bash
bash ops/seal.sh discord
curl -fsS localhost:8000/jobs -H 'Content-Type: application/json' \
  -d "{\"id\":\"$(python -c 'import uuid; print(uuid.uuid4())')\",\"query\":\"!fail\"}"
```

Check the OrchestratorJobFailed alert and Discord delivery. If missing, check the orch namespace label in the alert, the discord Secret and AlertmanagerConfig, and the monitoring operator logs. Avoid displaying webhook values during recording.

## Rollback demonstration

On the tracked demo branch, start at blue with a clean checkout. This example changes a pod label and rolls both Deployments without changing data. Argo polls Git automatically. The observer requests an immediate refresh.

```bash
sed -i.bak 's/revision: blue/revision: green/' deploy/values.yaml
mv deploy/values.yaml.bak /tmp/orch-values-before-demo.yaml
git commit -m 'Roll pods to green' -- deploy/values.yaml
change=$(git rev-parse HEAD)
git push
bash ops/rollback.sh green
git revert --no-edit "$change"
git push
bash ops/rollback.sh blue
```

For a release rollback revert the image promotion commit. Keep both images available. Database schema changes and data deletion require separate recovery plans.

## Troubleshooting and cleanup

| Symptom | Check |
| --- | --- |
| kind reports Delegate=yes | Use a Docker host with cgroup delegation. Rootless Docker without cgroups cannot start kind. |
| Terraform timed out | Check node capacity and pods across namespaces. Retry terraform -chdir=infra apply after resolving image pulls or scheduling. |
| ImagePullBackOff | Compare deploy/values.yaml with the loaded image tags. Rerun ops/load-images.sh. |
| No scale-up | Describe the ScaledObject and HPA. Check keda operator logs, Redis DNS and LLEN demo:ready. |
| Empty dashboard | Check ServiceMonitor labels, Prometheus targets and monitoring ingress. Inspect Alloy logs for Loki errors. |
| Database startup fails | Inspect PVC binding, sealedsecret status and database logs. Preserve the original password. |

For teardown, run `terraform -chdir=infra destroy` with the cluster reachable, then `kind delete cluster --name orch`. This deletes local data and sealing keys. Export anything needed first.

## Evidence and recording

Local verification covered 49 existing tests, two non-root health checks, a six-second k6 run with 13 accepted and 13 completed jobs, and a process kill with two attempts and one saved result. The video combines Docker results with the kind test below. The CI cluster job uses temporary credentials, kind networking and monitoring CRDs. It checks KEDA and pod recovery separately from the full Terraform setup.

For a Loom walkthrough, show the Git revision, then Grafana and the scale log side by side. Kill one idle-cluster worker mid-job, show both attempts and the stored result, then show green reverting to blue. Record only observed replica counts. Hide secrets and stop before opening any webhook configuration.

### Measured kind run

[GitHub Actions run 49242510415](https://github.com/Muheet-Mehraj/multi-agent-llm-orchestrator/actions/runs/49242510415/job/151493140087) · [Sampled data](scale.csv)

After a forced deletion at 08:20:07 UTC, a different worker finished job `f5e3a71a-e278-406f-beee-dc86719fa5db` at 08:20:25 on attempt two with one stored result. The same-key replay and conflict assertions passed.

| UTC | Ready workers | Redis depth |
| --- | ---: | ---: |
| 08:20:25 | 1 | 0 |
| 08:20:36 | 2 | 15 |
| 08:21:02 | 6 | 30 |
| 08:21:28 | 6 | 0 |
| 08:22:04 | 1 | 0 |

The k6 submission checks passed. The job counted Redis entries and ready pods, without auditing every load-test row for completion. The 13-row database check above was a separate Docker run.
