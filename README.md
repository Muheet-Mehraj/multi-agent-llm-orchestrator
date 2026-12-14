# Multi-Agent LLM Orchestration System

A FastAPI application with four specialist agents, a durable PostgreSQL job queue, and a local Kubernetes platform. Workers recover interrupted jobs using renewable leases and save results through an atomic completion check. The demo runs the real agent pipeline with built-in mock model responses, so it needs no paid LLM API.

[Verified CI run](https://github.com/Muheet-Mehraj/multi-agent-llm-orchestrator/actions/runs/49254844854) · [Kubernetes runbook](docs/kubernetes.md) · [Recovery tests](tests/test_queue_recovery.py) · [Scaling measurements](docs/worker-scale.csv)

## Problem found

The original worker removed each job from Redis before finishing it, so a crash lost the job, and nothing in the API enqueued to that queue. I wrote failing tests first, then replaced it with a PostgreSQL-backed queue with leases, heartbeats, idempotency keys and fenced completion, and proved recovery by killing a real worker pod in CI.

See the starting point at [before-durable-queue](https://github.com/Muheet-Mehraj/multi-agent-llm-orchestrator/tree/before-durable-queue), immediately before the recovery tests were added.

## Verified results

| Check | Observed result |
| --- | --- |
| Python tests | 58 passed, including all 49 original tests and nine PostgreSQL recovery tests |
| Container security | API and worker images passed the critical-vulnerability gate |
| GHCR publication | Both images published and their manifests read back successfully |
| Worker pod failure | CI confirmed a real orchestrator JOB_START event, then force-deleted the owning pod |
| Recovery | Another pod completed attempt two with one stored answer, a routing plan and a JOB_END event |
| Autoscaling | Ready workers scaled from 1 to 5 and back to 1 under k6 load |
| Graceful shutdown | A local SIGTERM test finished the active job on attempt one and exited cleanly |

The [recorded recovery run](https://github.com/Muheet-Mehraj/multi-agent-llm-orchestrator/actions/runs/49251265883/job/151522608333) recovered in approximately 14 seconds. The [latest verified platform run](https://github.com/Muheet-Mehraj/multi-agent-llm-orchestrator/actions/runs/49254844854) also passed publication and the kind recovery and scaling checks. These tests used mock model responses. Scaling checks count outstanding jobs and ready pods, without auditing every load-test answer.

## Architecture

```mermaid
flowchart TD
    Client[Client] --> API[FastAPI]
    API -->|POST /jobs commits request| DB[(PostgreSQL jobs and traces)]
    API -.->|Optional wake notification| Redis[(Redis pub/sub)]
    Redis -.-> Worker[Worker with bounded concurrency]
    Worker -->|Poll, claim and renew lease| DB
    Worker --> Orchestrator[Master orchestrator]
    API -->|Separate /query path| Orchestrator
    Orchestrator <--> Context[Shared context and token budgets]
    Orchestrator --> Decompose[Decomposition agent]
    Orchestrator --> Retrieve[Retrieval agent]
    Orchestrator --> Critique[Critique agent]
    Orchestrator --> Synthesis[Synthesis agent]
    Retrieve --> Tools[Search, data lookup and reflection tools]
    Critique --> Tools
    Synthesis --> Result[Answer and provenance]
    Result -->|Worker completion checks owner and attempt| DB
    DB -->|Claimable job count| KEDA[KEDA and Kubernetes HPA]
    KEDA -->|Scale replicas| Worker
    Worker -->|Metrics| Prometheus[Prometheus and Grafana]
    Worker -->|Logs via Alloy| Loki[Loki]
```

PostgreSQL is the source of truth for queued jobs. Redis notifications reduce polling delay. Workers continue to discover jobs when Redis is unavailable. The `/query` endpoint retains its separate in-process execution path.

The master orchestrator chooses agent routing and passes a shared context containing subtasks, retrieved evidence, claims, provenance, tool history, budgets and errors. The agent layer includes decomposition, retrieval, critique and synthesis. Evaluation code scores answers and can propose prompt rewrites for human review.

## Run locally with mock responses

Install Docker with Docker Compose, then run from a clone of this repository.

```bash
git clone https://github.com/Muheet-Mehraj/multi-agent-llm-orchestrator.git
cd multi-agent-llm-orchestrator
cp .env.example .env
export ANTHROPIC_API_KEY=dummy-key
docker compose up --build db redis api worker
```

The exported `dummy-key` selects the built-in mock model and overrides the placeholder in `.env`. Keep it set in terminals running Compose, or set that value in `.env`. Open [Swagger UI](http://localhost:8000/docs) and check the API.

```bash
curl -fsS http://localhost:8000/health
curl -i http://localhost:8000/jobs \
  -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: example-001' \
  -d '{"query":"Explain large language models"}'
```

Submission returns HTTP 202 with an `id`. Substitute that UUID below to poll the job and inspect its agent trace.

```bash
curl http://localhost:8000/jobs/REPLACE_WITH_UUID
curl http://localhost:8000/jobs/REPLACE_WITH_UUID/trace
```

Choose a new idempotency key for each logical request. Retry the same key and query after an ambiguous timeout. The API returns the same job ID. A changed query under that key returns HTTP 409. Keys remain global for the lifetime of their rows. Only the `query` field is accepted in the submission body.

## Delivery and completion

1. The API commits a PENDING row before returning success and attempts a Redis wake notification.
2. A worker acquires a semaphore slot, then claims a due pending or expired running job using PostgreSQL row locks and `FOR UPDATE SKIP LOCKED`.
3. Claiming records an owner, increments the attempt and sets a lease. A heartbeat renews it every third of the lease period.
4. The real orchestrator executes the agents. Completion updates the answer only when the job ID, owner, attempt, running status and unexpired lease still match.
5. Execution errors retry with exponential backoff. An expired lease allows another worker to reclaim interrupted work. Exhausted attempts produce a terminal failure.

Delivery is at least once within the retry budget, with one committed final answer. Model calls, tool side effects and trace entries can repeat. External writes need their own idempotency controls.

| Setting | Default | Purpose |
| --- | --- | --- |
| `WORKER_CONCURRENCY` | `2` | Maximum active jobs per worker process |
| `WORKER_LEASE_SECONDS` | `30` | Lease duration, renewed during execution |
| `WORKER_MAX_ATTEMPTS` | `3` | Total allowed attempts including the first |
| `MOCK_LATENCY_SECONDS` | `0` | Optional delay per mock model call |
| `ANTHROPIC_API_KEY` | Required | Use `dummy-key` for the offline demo |
| `DATABASE_URL` | See `.env.example` | PostgreSQL connection |
| `REDIS_URL` | See `.env.example` | Optional worker wake notifications |

Retry delays start at one second and cap at 60 seconds. SIGTERM stops new claims and drains active work. If Kubernetes subsequently kills the process, remaining work becomes reclaimable after lease expiry. Startup adds queue columns and indexes under an advisory lock. Legacy rows without an idempotency key stay outside the durable queue.

## API surface

| Endpoint | Purpose |
| --- | --- |
| `POST /jobs` | Submit durable work with the `Idempotency-Key` header |
| `GET /jobs/{id}` | Read status, attempts, owner, result and error |
| `GET /jobs/{id}/trace` | Inspect execution events |
| `POST /query` | Existing in-process query and SSE interface |
| `GET /health` | API health response |
| `GET /eval/latest` | Read evaluation results |
| `GET /eval/rewrites` | List proposed prompt rewrites |
| `POST /eval/rewrites/{id}/review` | Review a proposed rewrite |
| `POST /eval/rerun` | Rerun failed evaluation cases |

The durable queue guarantees apply to `/jobs`. The `/query` handler and SSE generator remain unchanged. A live smoke test verified HTTP 200, the event-stream content type and `job_start`. End-to-end tokens and the final event remain unverified. Its response background-task scheduling can delay execution until the stream closes. Reconnection and replay are also unimplemented.

## Local Kubernetes platform

The [runbook](docs/kubernetes.md) covers kind, Calico, Terraform, secrets, image loading, Argo CD, incident drills and teardown. Allow approximately 4 CPUs, 10–12 GiB RAM and 25 GiB storage for the full lab. Local hardware and internet access are required. No Azure or AWS account is needed.

| Component | Role |
| --- | --- |
| Helm | Deploy API, worker, Redis, PostgreSQL, persistent volumes and network policies |
| Terraform | Create namespaces and install Argo CD, KEDA, Sealed Secrets, monitoring, Loki and Alloy |
| Argo CD | Reconcile the `deploy/` chart from Git |
| KEDA | Query PostgreSQL for claimable jobs and scale workers between 1 and 6 replicas |
| Prometheus and Grafana | Collect worker metrics and show queue depth, p95 duration, retries and failures |
| Alloy and Loki | Collect and query pod logs |
| Alertmanager | Route configured failure alerts to an optional Discord webhook |

The chart uses mock responses with a 650 ms delay per model call and a ten-second renewable lease. KEDA targets four claimable jobs per worker. The worker Deployment omits replicas so HPA controls scaling.

`ops/app.yaml` currently tracks `codex/local-kubernetes`. To deploy current `main`, change its `targetRevision` to `main` before applying it. This is a required configuration choice for the current manifest. Image promotion is explicit through `deploy/values.yaml`. A Git revert can restore a previous chart or image selection when those images remain available. Database changes require a separate recovery plan.

## CI and published images

[GitHub Actions](.github/workflows/platform.yml) runs four jobs.

1. **Verify** runs all tests, lint, local worker recovery, Helm checks and Terraform validation.
2. **Images** builds both non-root images from `Dockerfile.platform`, scans them with Trivy, and exports the scanned images as a one-day artifact. Critical findings fail the job.
3. **Publish** runs on `main`, writes OCI manifests to GHCR using Skopeo and verifies both published digests.
4. **Cluster** loads the same scanned images into kind, kills a real worker during execution, checks the committed result and runs the k6 scaling test.

Publication and cluster testing run independently after successful scans. Images use full commit SHA tags.

```text
ghcr.io/muheet-mehraj/multi-agent-llm-orchestrator-api:<commit-sha>
ghcr.io/muheet-mehraj/multi-agent-llm-orchestrator-worker:<commit-sha>
```

Package pull access depends on GHCR permissions. The runbook also supports building and loading images locally. The platform Dockerfile provides API and worker health checks. The original Compose Dockerfile remains a development setup.

## Tests and observability

Use a disposable PostgreSQL database whose user can create schemas. Each recovery test creates and drops its own schema.

```bash
python -m pip install -r requirements.txt pytest pytest-asyncio
export ANTHROPIC_API_KEY=dummy-key
export TEST_DATABASE_URL=postgresql+asyncpg://test:test@localhost:5432/test
python -m pytest tests/ -q
```

Without `TEST_DATABASE_URL`, the nine PostgreSQL tests skip. They cover submission, concurrent idempotency, lease recovery, stale writers, retry exhaustion, bounded concurrency, heartbeat renewal, competing claims and exclusion of `/query` rows.

The worker exposes `/health` and `/metrics` on port 18081. Kubernetes scrapes the worker service. Compose does not publish that port to the host by default.

| Metric | Meaning |
| --- | --- |
| `orchestrator_queue` | Claimable PostgreSQL jobs, use max across worker replicas |
| `orchestrator_attempts_total` | Attempts started by each worker |
| `orchestrator_retries_total` | Second and later attempts |
| `orchestrator_failures_total` | Terminal execution failures observed by a live worker |
| `orchestrator_seconds` | Histogram from submission to a terminal state |

Counters reset when pods restart. A dead process cannot report its final failure. PostgreSQL remains the audit source for exact job state and final lease expiry.

## Current limitations

- The full Terraform installation, Argo CD rollout and rollback, Calico enforcement, live Grafana/Loki views and Discord delivery have configuration and runbook coverage but have not been verified together in a live deployment.
- Tests use mock LLM responses. Paid model behavior and external tool side effects are unverified.
- Search uses a small built-in corpus, and data lookup uses simple matching. They are demonstration tools.
- The API has no authentication or tenant isolation. Use a local environment with synthetic inputs.
- Platform images omit tiktoken and use the existing approximate token-count fallback. Prompt rewrite persistence in their read-only filesystem is not configured.
- The older `docs/Architecture.png`, `docs/local-demo.mp4` and `docs/scale.csv` describe the previous architecture or retired demo workload. Use the diagram above and `docs/worker-scale.csv` for the current design and recorded real-worker measurements.

## Repository guide

| Path | Contents |
| --- | --- |
| `app/api/jobs.py` | Durable submission and status API |
| `app/worker/queue.py` | PostgreSQL claims, leases, retries and completion checks |
| `app/worker/main.py` | Bounded worker, heartbeats, shutdown and metrics |
| `app/agents/` | Master orchestrator and four specialist agents |
| `app/core/` | Shared context, logging, prompts and token budgets |
| `app/tools/` | Tool implementations and failure contracts |
| `app/evaluation/` | Evaluation harness and prompt-rewrite proposals |
| `tests/` | Original tests and queue recovery suite |
| `deploy/` | Application Helm chart and Grafana dashboard |
| `infra/` | Terraform providers, releases and chart values |
| `ops/` | Bootstrap, sealing, loading, chaos, scaling and rollback scripts |

Implementation and documentation were developed with AI assistance. The linked tests and CI logs provide reproducible evidence for the results stated here.
