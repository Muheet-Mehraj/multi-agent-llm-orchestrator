# Multi-Agent LLM Orchestration System

A FastAPI multi-agent orchestrator with a durable PostgreSQL queue and an independent streaming endpoint.

## Durable jobs

Use `POST /jobs` for work that must survive process and pod loss. Choose a fresh idempotency key for each logical request. Retry the same key and body after an ambiguous HTTP timeout.

```bash
curl -i localhost:8000/jobs -H 'Content-Type: application/json' \
  -H 'Idempotency-Key: example-001' -d '{"query":"Explain large language models"}'
# Substitute the UUID returned in the response.
curl localhost:8000/jobs/REPLACE_WITH_UUID
```

Submission commits a pending row before returning HTTP 202 and `{"id":"…"}`. The same key and query return that ID again. Reusing the key with different query text returns 409. Only the query field is accepted. Keys are global for the lifetime of their rows. Poll for `pending`, `running`, `completed` or `failed`. The response includes attempts, owner, result and error. Use the existing trace endpoint for agent events.

PostgreSQL stores the request and one answer on the same row. Workers lock a due or expired row with `FOR UPDATE SKIP LOCKED`, increment its attempt number and renew its lease every third of the lease period. Completion checks the owner, attempt, running status and unexpired lease in one update. Redis pub/sub only wakes idle workers. They also poll PostgreSQL every second. A semaphore limits active claims before work starts. SIGTERM stops new claims and drains active work. A hard kill leaves the lease to expire.

The defaults are `WORKER_CONCURRENCY=2`, `WORKER_LEASE_SECONDS=30` and `WORKER_MAX_ATTEMPTS=3` including the initial try. Execution errors back off exponentially from one second to a maximum of 60 seconds. A final crash becomes a terminal failure when a worker next checks expired leases. Startup adds queue columns and indexes under a PostgreSQL advisory lock. Existing rows have no idempotency key and stay outside the queue.

**Guarantee and limits.** Delivery is at least once within the retry budget. Only one attempt can commit a final answer. Model requests, tool effects and trace entries can repeat. Give external writes their own idempotency controls. The separate `/query` path remains in-process and has no recovery guarantee.

### Verification

[GitHub Actions run 49251265883](https://github.com/Muheet-Mehraj/multi-agent-llm-orchestrator/actions/runs/49251265883) passed all three jobs, including both image scans and the [kind pod-kill test](https://github.com/Muheet-Mehraj/multi-agent-llm-orchestrator/actions/runs/49251265883/job/151522608333). The test used the real orchestrator with mock model responses.

| Measured event | Result |
| --- | --- |
| First attempt | PostgreSQL recorded JOB_START before CI force-deleted worker-869556f8f-g85ts |
| Recovery | worker-869556f8f-zv2g9 completed attempt 2 about 14 seconds later |
| Database check | One completed row with a final answer, nonempty routing plan and JOB_END event |
| Replay | Same key and body returned the same UUID. A changed query returned 409 |
| k6 and KEDA | [Ready workers rose from 1 to 5 and returned to 1](docs/worker-scale.csv). Pending and running jobs returned to zero |

The database assertion covers job `46e254a7-a1d5-45a2-9920-edd90baf9343`. The scaling check counts outstanding work. It does not audit every load-test answer.

- A separate local upgrade check preserved an existing unkeyed row through concurrent initialization. Worker metrics recorded queue depth falling from one to zero, one attempt and one duration sample.

- All 49 original tests and nine PostgreSQL queue tests passed locally and in CI. The new tests cover racing claims and submissions, stale completion, retries, heartbeat renewal, final lease expiry, bounded concurrency and exclusion of streaming rows.
- Local process tests used the real agent pipeline with the built-in mock model. Killing a worker produced one answer on attempt two. SIGTERM during work finished on attempt one and exited cleanly. Redis was unavailable during these local checks.
- The existing `/query` handler and SSE generator are unchanged. A live request returned HTTP 200, `text/event-stream` and `job_start`. End-to-end token delivery and the final event remain unverified. The generator waits for work scheduled as a response background task, which can delay execution until the stream closes.
- No paid model, external tool side effects, full Argo CD rollout, live Prometheus/Grafana scraping or Discord delivery were tested.

See the [Kubernetes runbook](docs/kubernetes.md) for deployment, recovery and scaling commands.

## Quick Start (5 minutes)

### Prerequisites
- Docker & Docker Compose
- Set ANTHROPIC_API_KEY=dummy-key for the offline model or supply an Anthropic API key for paid calls

### Setup

```bash
# 1. Clone the repository
git clone https://github.com/Muheet-Mehraj/multi-agent-llm-orchestrator.git

cd multi-agent-llm-orchestrator

# 2. Configure environment
cp .env.example .env

# Edit .env and set:
# ANTHROPIC_API_KEY=your_key_here

# 3. Start all services
docker compose up --build

# 4. Verify API health
curl http://localhost:8000/health
```


Check the API and worker logs for successful database initialization.

---

## API Endpoints

All endpoints are documented at `http://localhost:8000/docs` (Swagger UI).

### 1. `POST /query` — Submit query with SSE streaming

```bash
curl -N -X POST http://localhost:8000/query \
  -H "Content-Type: application/json" \
  -d '{"query": "How does the transformer attention mechanism work?", "stream": true}'
```

Returns Server-Sent Events. Each event contains:
- `agent` — which agent is currently writing
- `token` — the streamed token
- `event` — `job_start | token | tool_call | heartbeat | job_end`
- `context_budget_remaining` — tokens left for current agent

Non-streaming mode: `"stream": false` returns `job_id` for polling.

**Error codes:** `EMPTY_QUERY`

### 2. `GET /jobs/{job_id}/trace` — Full execution trace

```bash
curl http://localhost:8000/jobs/{job_id}/trace
```

Returns complete ordered sequence: routing decision → agent executions → tool calls → handoffs → final answer with provenance map.

**Error codes:** `JOB_NOT_FOUND`

### 3. `GET /eval/latest` — Latest eval run summary

```bash
curl http://localhost:8000/eval/latest
```

Returns results broken down by test category (baseline/ambiguous/adversarial) and all 6 scoring dimensions with numeric score + written justification per test case.

**Error codes:** `NO_EVAL_RUN`

### 4. `POST /eval/rewrites/{rewrite_id}/review` — Approve/reject prompt rewrite

```bash
curl -X POST http://localhost:8000/eval/rewrites/{id}/review \
  -H "Content-Type: application/json" \
  -d '{"approved": true, "reviewer_note": "Looks good, clearer citation instructions"}'
```

If approved: automatically re-runs eval on failed cases using new prompt, logs performance delta.

**Error codes:** `REWRITE_NOT_FOUND`, `REWRITE_NOT_PENDING`

### 5. `POST /eval/rerun` — Re-eval on failed cases

```bash
curl -X POST http://localhost:8000/eval/rerun
```

Runs only the test cases that failed in the latest eval run, using latest approved prompts.

**Error codes:** `NO_EVAL_RUN`

### Helper endpoints (not in required 5)

| Endpoint | Description |
|----------|-------------|
| `POST /eval/run` | Trigger full 15-case eval + meta-agent analysis |
| `GET /eval/rewrites` | List all proposed prompt rewrites |
| `GET /health` | Health check |

---

## Architecture

![Architecture](./docs/Architecture.png)
### Agent Descriptions & Decision Boundaries

#### Master Orchestrator (`orchestrator`)
**Decision boundary:** Routes queries dynamically by calling Claude to produce a structured routing plan (JSON). Routing is NOT hardcoded. The orchestrator decides which agents to invoke, in what order, and what context budget each gets. All inter-agent handoffs go through the orchestrator — agents never call each other.

#### Decomposition Agent (`decomposition_agent`)
**Decision boundary:** Receives the raw query. Outputs typed sub-tasks (`research|compute|synthesize|validate`) with an explicit dependency graph. Sub-tasks with dependencies are blocked from execution until their upstream tasks resolve. Activates when: query is complex, multi-part, or ambiguous.

#### Retrieval Agent (`retrieval_agent`)
**Decision boundary:** Performs multi-hop retrieval (minimum 2 hops). Hop 1 = broad web search; Hop 2 = targeted follow-up search using terms from Hop 1 results. Single-hop retrieval is rejected. Each statement in the answer is cited with exact `chunk_id`(s). Falls back to `data_lookup` if web search fails.

#### Critique Agent (`critique_agent`)
**Decision boundary:** Reviews every other agent's output. Assigns confidence scores **per claim**, not per output. Flags specific text spans it disagrees with. Calls the `self_reflect` tool to identify internal contradictions. Does NOT rate outputs holistically.

#### Synthesis Agent (`synthesis_agent`)
**Decision boundary:** Receives all prior agent outputs + critique findings. Resolves ALL flagged contradictions (does not surface them to the user). Produces final answer with a provenance map linking each sentence to its source agent and source chunk IDs.

#### Meta-Agent (`meta_agent`)
**Decision boundary:** Runs after each eval. Reads failure cases, computes per-dimension averages, identifies the worst-performing dimension, maps it to the responsible agent, and proposes a concrete prompt rewrite with unified diff. The rewrite is NEVER auto-applied — requires human approval.

### Tools

| Tool | Purpose | Failure Modes |
|------|---------|---------------|
| `web_search` | Keyword search against curated corpus | `timeout`, `empty`, `malformed` |
| `code_execute` | Python sandbox (subprocess) | `timeout`, `malformed`, `error` |
| `data_lookup` | Structured data lookup against in-memory tables | `empty`, `malformed` |
| `self_reflect` | Contradiction detection in session outputs | `empty`, `malformed` |

Each tool supports up to 2 retries, each logged separately. Fallback strategy depends on failure mode (in code, not in prompts):
- `empty` → broaden/shorten query
- `timeout` → simplify input  
- `malformed` → no retry, return failure

---

## Evaluation Pipeline

### Test Cases (15 total)

| Category | Count | Description |
|----------|-------|-------------|
| Baseline | 5 | Factual queries with verifiable answers |
| Ambiguous | 5 | Underspecified inputs (test decomposition quality) |
| Adversarial | 5 | Prompt injections, wrong premises, contradiction traps |

### Scoring Dimensions (all custom — no third-party eval framework)

| Dimension | Method | Range |
|-----------|--------|-------|
| `answer_correctness` | Keyword coverage + adversarial checks | 0.0–1.0 |
| `citation_accuracy` | Provenance map chunk_id validation | 0.0–1.0 |
| `contradiction_resolution` | Flagged spans vs. resolved contradictions | 0.0–1.0 |
| `tool_efficiency` | Call count vs. max allowed, expected tools | 0.0–1.0 |
| `budget_compliance` | Policy violation count → penalty | 0.0–1.0 |
| `critique_agreement` | Acceptance rate × avg confidence | 0.0–1.0 |

Every dimension produces a **numeric score** and a **written justification string**. Every eval run stores exact prompts sent, exact tool calls made, exact outputs received, and timestamps — making runs fully diff-able.

### Self-Improving Loop

```
eval run → meta_agent identifies worst dimension → proposes prompt rewrite
         → stored as PENDING → human approves via API
         → re-eval on FAILED CASES ONLY → delta logged
```

All steps are timestamped and queryable (`GET /eval/rewrites`).

---

## Observability

### Structured Log Schema

Every event written to `execution_logs` table:

```json
{
  "timestamp": "2026-05-08T12:00:00Z",
  "agent_id": "retrieval_agent",
  "event_type": "tool_call",
  "input_hash": "a3f9b1c2",
  "output_hash": "d7e2a4f1",
  "latency_ms": 142.3,
  "token_count": 156,
  "policy_violation": null
}
```

### Log Query Interface

Datasette runs on `http://localhost:8080` — query any table with SQL directly.

---

## Context Budget Management

Each agent declares its maximum token budget before execution. The `ContextBudget` object tracks consumption in real time. If a budget is exceeded:

1. A **policy violation** is logged (never silent truncation)
2. The event appears in `GET /jobs/{id}/trace`
3. A compression pass runs: **lossless** for structured data (tool outputs, scores, citations), **lossy** only for conversational filler

---

## Known Limitations (Honest Assessment)

### What works well
- The full agent pipeline, tool layer, and SSE streaming are production-quality
- Context budget enforcement with policy violations is strict
- Scoring logic is transparent and all custom
- The self-improving loop is fully auditable

### Where the system breaks

1. **Web search is a stub.** The corpus is ~8 documents. For real use, replace `web_search` with a real search API (Tavily, Serper, etc.). Multi-hop retrieval works correctly structurally, but relevance is limited by the tiny corpus.

2. **NL→SQL is toy-level.** The `data_lookup` tool does keyword-based filtering, not true NL→SQL translation. For production, route through the LLM to generate real SQL against a real schema.

3. **Meta-agent prompt rewrites are LLM-generated.** The quality of proposed rewrites depends on Claude's ability to reason about prompt failures — it will sometimes propose superficial changes.

4. **Repeated execution.** A partitioned worker can continue processing after a lease expires. Its writes to the final answer are fenced, but earlier tool calls may repeat.

5. **Token counting uses char-based fallback.** When `tiktoken` can't download its vocabulary file (network restrictions), it falls back to `len(text) // 4`. This is an approximation, not exact.

6. **SSE stream reconnection.** If the client disconnects mid-stream, the job continues running but the client can't resume the stream. Implement event replay using `Last-Event-ID` for production.

### What the self-improving loop does NOT do
- Does not automatically apply prompt rewrites (by design — requires human approval)
- Does not run A/B testing across prompt versions in parallel
- Does not use gradient-based optimization (it's LLM-in-the-loop, not RL)
- Proposed rewrites are stored per run but not versioned with semantic diff history

### What I would build next
1. **Real RAG pipeline** — ChromaDB or pgvector with actual document ingestion and semantic search
2. **Distributed tracing** — OpenTelemetry spans per agent with a Jaeger dashboard
3. **Prompt versioning database** — Git-like semantic versioning of all agent prompts with rollback
4. **Parallel agent execution** — Run decomposition + retrieval in parallel where dependency graph allows
5. **Real NL→SQL** — LLM-generated SQL with schema introspection and query validation
6. **Stream reconnection** — SSE event replay via Redis pub/sub with `Last-Event-ID`
7. **Rate limiting & auth** — API key middleware, per-client job quotas

---

## AI Collaboration Disclosure

This project was developed with AI-assisted tooling support.

**AI-assisted components:**
- Initial scaffolding of the multi-agent class hierarchy
- Structured JSON schemas for inter-agent communication
- FastAPI endpoint boilerplate
- Test case generation for the evaluation harness

**Human-designed components:**
- System architecture decisions (shared context pattern, no direct agent-to-agent calls)
- Failure contract specifications for each tool
- Scoring dimension logic and justification format
- Budget enforcement policy (violations logged, not silent truncation)
- Self-improving loop approval flow design

The original 49 tests are retained. The worker recovery suite and Kubernetes checks are described above.

---

## Running Tests

Use a disposable PostgreSQL database with permission to create schemas. Each recovery test creates and drops its own schema. The nine integration tests skip without TEST_DATABASE_URL.

```bash
python -m pip install -r requirements.txt pytest pytest-asyncio
export ANTHROPIC_API_KEY=dummy-key
export TEST_DATABASE_URL=postgresql+asyncpg://test:test@localhost:5432/test
python -m pytest tests/ -q
```

Coverage includes:
- orchestration utilities
- tool failure contracts and retries
- context budget enforcement
- dependency graph validation
- evaluation scoring logic
- adversarial handling
- SSE formatting
- prompt versioning
- provenance validation
- token counting and compression

---

## Project Structure

```
multi-agent-llm-orchestrator/
├── app/
│   ├── agents/
│   │   ├── base.py              # BaseAgent with budget enforcement + LLM call
│   │   ├── orchestrator.py      # Master orchestrator with dynamic routing
│   │   ├── decomposition.py     # Sub-task + dependency graph agent
│   │   ├── retrieval.py         # Multi-hop RAG agent
│   │   ├── critique.py          # Per-claim critique agent
│   │   └── synthesis.py         # Final answer + provenance map agent
│   ├── core/
│   │   ├── context.py           # SharedContext schema (Pydantic)
│   │   ├── tokens.py            # Token counting + compression
│   │   └── logger.py            # Structured logger → PostgreSQL
│   ├── tools/
│   │   └── tools.py             # 4 tools + retry logic + failure contracts
│   ├── evaluation/
│   │   ├── harness.py           # 15 test cases + 6 scoring dimensions
│   │   └── meta_agent.py        # Self-improving prompt loop
│   ├── worker/
│   │   └── main.py              # PostgreSQL lease worker
│   ├── database.py              # SQLAlchemy models
│   ├── config.py                # Pydantic settings
│   └── main.py                  # FastAPI app
├── tests/
│   ├── test_suite.py            # Core unit + integration tests
│   ├── test_extended.py         # Extended architecture + eval tests
│   └── test_queue_recovery.py   # PostgreSQL recovery and concurrency tests
├── docs/
│   └── architecture.png         #  Architecture diagram
├── docker-compose.yml
├── Dockerfile
├── Dockerfile.logui
├── requirements.txt
├── .env.example
└── README.md
```
