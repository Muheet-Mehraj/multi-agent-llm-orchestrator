# Orchestrator on Kubernetes

GitOps, autoscaling and observability at zero cloud cost

[Workflow](../.github/workflows/platform.yml) · [Chart](../deploy)

The chart runs `app.main:app` and `python -m app.worker.main`. The worker calls OrchestratorAgent.execute with the real routing, agents, tools and execution logger. Only the model is configured for built-in mock responses. The 650 ms delay per mock call makes in-flight work observable. Use synthetic queries.

```mermaid
flowchart LR
  Git[Git deploy/] --> Argo[Argo CD]
  Terraform --> Argo
  Terraform --> KEDA
  Terraform --> Prom[Prometheus]
  Argo --> API[FastAPI]
  Argo --> W[Worker deployment]
  k6 -->|port forward| API
  API -->|commit keyed request| DB[(PostgreSQL)]
  API -->|optional wake| Q[(Redis pub/sub)]
  Q -->|notify| W
  W -->|conditional claim and result| DB
  DB -->|claimable count| KEDA --> HPA --> W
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

The initial tag identifies the Git commit containing the Docker build inputs. The loader builds from that archive, scans both targets and loads them into kind. On a main push, CI exports both scanned images into a one-day workflow artifact. The kind and publish jobs consume that same archive independently. Publication uses Skopeo to write OCI manifests and verifies both digests against GHCR. The packages are `ghcr.io/muheet-mehraj/multi-agent-llm-orchestrator-api` and `ghcr.io/muheet-mehraj/multi-agent-llm-orchestrator-worker`, each tagged with the full commit SHA.

To promote, check package pull permissions, update the tag in deploy/values.yaml to the published SHA, then push the change to the tracked branch. For a private package use local loading or configure pull credentials. After merging, change targetRevision in ops/app.yaml to main and reapply it. Keep the referenced source commit reachable if squashing.

## Recovery and scale tests

Start with one idle worker and a running API port forward.

```bash
python ops/chaos.py
bash ops/scale.sh | tee scale.log
kubectl -n orch exec deploy/postgres -- psql -U postgres -c \
  'SELECT status, count(*), count(final_answer), max(attempts) FROM jobs WHERE idempotency_key IS NOT NULL GROUP BY status'
```

The chaos test checks for a JOB_START log in PostgreSQL before deleting the first owner pod. The chart uses a ten-second renewable lease. A replacement worker can reclaim a job after lease expiry. The test requires a different owner, exactly two attempts, one stored answer, a nonempty routing plan and a JOB_END log. It replays the submission and checks conflict handling. See the [delivery guarantees](../README.md#durable-jobs).

Each pod runs up to two jobs. KEDA queries PostgreSQL for due pending rows and expired running rows, targeting four claimable jobs per worker across 1–6 pods. The chart omits worker replicas so Argo leaves scaling to HPA. The scale-down stabilization window is 45 seconds. The script samples ready pods and outstanding rows, including active work, every five seconds. It requires a peak above one, a return to one and no pending or running rows. Check the SQL status totals separately for failed jobs.

## Monitoring and alert drill

```bash
kubectl -n monitoring get secret monitor-grafana -o jsonpath='{.data.admin-password}' | base64 -d
kubectl -n monitoring port-forward svc/monitor-grafana 3000:80
```

Open http://localhost:3000 as admin. Select **Orchestrator jobs** for depth, ready replicas, p95 submission-to-completion time and five-minute retry and failure counts. Select Loki in Explore and query `{app="worker"} |= "claimed"`. Histogram estimates need multiple scrapes and completed jobs. Metrics reset with pods, so use PostgreSQL for exact counts.

Workers expose `orchestrator_queue`, `orchestrator_attempts_total`, `orchestrator_retries_total`, `orchestrator_failures_total` and the `orchestrator_seconds` histogram at /metrics on port 18081. Use max across replicas for the shared depth and sum for per-process attempts. The failure counter tracks terminal execution errors. A crashed process cannot report its last attempt, so audit final lease expirations in PostgreSQL.

Optional Discord delivery sends alerts externally. Run `bash ops/seal.sh discord` only for a channel you manage. The failure rule fires when the terminal execution failure counter increases. The former demo failure command is retired.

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
| No scale-up | Describe the ScaledObject and HPA. Check keda operator logs, the queue-database TriggerAuthentication and PostgreSQL connectivity from the keda namespace. |
| Empty dashboard | Check ServiceMonitor labels, Prometheus targets and monitoring ingress. Inspect Alloy logs for Loki errors. |
| Database startup fails | Inspect PVC binding, sealedsecret status and database logs. Preserve the original password. |

For teardown, run `terraform -chdir=infra destroy` with the cluster reachable, then `kind delete cluster --name orch`. This deletes local data and sealing keys. Export anything needed first.

## Evidence

The [README](../README.md#verification) records current verification. The CI cluster uses temporary credentials, standard kind networking and monitoring CRDs. It does not provision the full Terraform stack or verify Calico policy enforcement.

The [earlier video](local-demo.mp4) and [original CSV](scale.csv) describe the retired demo workload. Do not use its Redis measurements as evidence for the real worker.
