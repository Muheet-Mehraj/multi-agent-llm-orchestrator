"""Offline queue demo. No provider SDK or credentials required."""

import asyncio
import os
import socket
import sys
from contextlib import asynccontextmanager
from uuid import UUID

import asyncpg
import redis.asyncio as redis
from fastapi import FastAPI, HTTPException, Response
from prometheus_client import Counter, Gauge, Histogram, generate_latest
from pydantic import BaseModel, Field

QUEUE = "demo:ready"
worker = sys.argv[-1] == "worker"
owner = (
    socket.gethostname()
    if "KUBERNETES_SERVICE_HOST" in os.environ
    else str(os.getpid())
)
depth = Gauge("demo_queue", "Waiting Redis entries")
latency = Histogram(
    "demo_seconds",
    "Submission to completion",
    buckets=(1, 3, 5, 10, 20, 30, 60, 120, 300, 600),
)
retries = Counter("demo_retries", "Reclaimed jobs")
failures = Counter("demo_failures", "Terminal failures")
schema = """CREATE TABLE IF NOT EXISTS demo_jobs(
 id uuid PRIMARY KEY, query text NOT NULL, status text DEFAULT 'queued',
 created timestamptz DEFAULT now(), available timestamptz DEFAULT now(),
 attempts integer DEFAULT 0, owner text, result text)"""


async def dispatch():
    # Reserve a short publication window. A crash before RPUSH delays delivery.
    rows = await db.fetch("""UPDATE demo_jobs SET status='queued',owner=NULL,available=now()+interval '15 seconds'
        WHERE id IN (SELECT id FROM demo_jobs WHERE status IN ('queued','running')
        AND available<=now() ORDER BY created LIMIT 500 FOR UPDATE SKIP LOCKED)
        RETURNING id""")
    if rows:
        # A long backlog can outlive the lease. Keep its queue depth accurate.
        await queue.eval(
            """
            for _, id in ipairs(ARGV) do
                if not redis.call('LPOS', KEYS[1], id) then
                    redis.call('RPUSH', KEYS[1], id)
                end
            end
        """,
            1,
            QUEUE,
            *(str(r["id"]) for r in rows),
        )
    await asyncio.sleep(0.25)


async def consume():
    item = await queue.blpop(QUEUE, timeout=1)
    if not item:
        return
    key = UUID(item[1])
    # Attempt number fences late writes from a paused or partitioned worker.
    job = await db.fetchrow(
        """UPDATE demo_jobs SET status='running', owner=$2,
        attempts=attempts+1, available=now()+interval '15 seconds'
        WHERE id=$1 AND status='queued'
        RETURNING attempts,query""",
        key,
        owner,
    )
    if not job:
        return
    attempt = job["attempts"]
    if attempt > 1:
        retries.inc()
    print("claimed", key, attempt, flush=True)
    await asyncio.sleep(3)
    failed = job["query"] == "!fail" or attempt > 3
    duration = await db.fetchval(
        """UPDATE demo_jobs SET status=$3,result=$4
        WHERE id=$1 AND attempts=$2 AND status='running'
        RETURNING extract(epoch from now()-created)::float""",
        key,
        attempt,
        "failed" if failed else "done",
        None if failed else "mock: " + job["query"],
    )
    if duration is not None:
        latency.observe(duration)
        if failed:
            failures.inc()


async def loop():
    while True:
        if worker:
            await consume()
        else:
            await dispatch()


@asynccontextmanager
async def lifespan(app):
    global db, queue, task
    db = await asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=5)
    queue = redis.from_url(
        os.environ["REDIS_URL"], decode_responses=True, socket_timeout=5
    )
    async with db.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(8021)")
        await conn.execute(schema)
    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await queue.aclose()
        await db.close()


app = FastAPI(lifespan=lifespan)


class Request(BaseModel):
    id: UUID
    query: str = Field(min_length=1, max_length=512)


@app.get("/health")
async def health():
    if task.done():
        raise HTTPException(503, "queue loop stopped")
    await queue.ping()
    await db.fetchval("SELECT 1")
    return {"ready": True}


@app.get("/metrics")
async def metrics():
    if not worker:
        depth.set(await queue.llen(QUEUE))
    return Response(generate_latest(), media_type="text/plain")


@app.get("/jobs/{key}")
async def read(key: UUID):
    row = await db.fetchrow(
        """SELECT id,status,owner,attempts,result,
        (result IS NOT NULL)::int AS results FROM demo_jobs WHERE id=$1""",
        key,
    )
    if not row:
        raise HTTPException(404)
    return dict(row)


@app.post("/jobs")
async def submit(req: Request):
    if worker:
        raise HTTPException(405)
    await db.execute(
        "INSERT INTO demo_jobs(id,query) VALUES($1,$2) ON CONFLICT DO NOTHING",
        req.id,
        req.query,
    )
    if (
        await db.fetchval("SELECT query FROM demo_jobs WHERE id=$1", req.id)
        != req.query
    ):
        raise HTTPException(409)
    return await read(req.id)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=18081 if worker else 8000)
