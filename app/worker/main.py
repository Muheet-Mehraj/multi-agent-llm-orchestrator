"""PostgreSQL-backed worker with bounded claims and renewable leases."""

import asyncio
import logging
import os
import signal
import socket
import time
from contextlib import nullcontext
from datetime import UTC

import redis.asyncio as redis
import uvicorn
from fastapi import FastAPI, Response
from prometheus_client import Counter, Gauge, Histogram, generate_latest

from app.agents.orchestrator import OrchestratorAgent
from app.api.jobs import WAKE
from app.config import settings
from app.core.context import SharedContext
from app.core.logger import StructuredLogger
from app.database import init_db
from app.worker import queue

log = logging.getLogger("worker")
OWNER = (
    socket.gethostname()
    if "KUBERNETES_SERVICE_HOST" in os.environ
    else str(os.getpid())
)
attempts = Counter("orchestrator_attempts", "Claimed attempts")
retries = Counter("orchestrator_retries", "Second and later attempts")
failures = Counter("orchestrator_failures", "Terminal execution failures")
duration = Histogram(
    "orchestrator_seconds",
    "Job creation to terminal state",
    buckets=(1, 3, 5, 10, 20, 30, 60, 120, 300, 600),
)
depth = Gauge("orchestrator_queue", "Claimable PostgreSQL jobs")
app = FastAPI()


@app.get("/health")
async def health():
    await queue.depth()
    return {"ready": True}


@app.get("/metrics")
async def metrics():
    depth.set(await queue.depth())
    return Response(generate_latest(), media_type="text/plain")


async def heartbeat(job):
    while True:
        await asyncio.sleep(queue.LEASE / 3)
        if not await queue.renew(job, lease=queue.LEASE):
            return


async def execute(job):
    agent = OrchestratorAgent(StructuredLogger(job.id))
    context = await agent.execute(
        SharedContext(job_id=job.id, original_query=job.query)
    )
    if not context.final_answer or any(e.startswith("Agent ") for e in context.errors):
        raise RuntimeError("; ".join(context.errors) or "No final answer")
    return context


async def process_job(job):
    attempts.inc()
    if job.attempts > 1:
        retries.inc()
    print("claimed", job.id, job.attempts, flush=True)
    beat = asyncio.create_task(heartbeat(job))
    work = asyncio.create_task(execute(job))
    terminal = False
    try:
        done, _ = await asyncio.wait([beat, work], return_when=asyncio.FIRST_COMPLETED)
        if beat in done:
            beat.result()
            return
        ctx = work.result()
        terminal = await queue.complete(
            job,
            ctx.final_answer,
            provenance_map=[p.model_dump(mode="json") for p in ctx.provenance_map],
            routing_plan=ctx.routing_plan,
            total_tokens=sum(b.used_tokens for b in ctx.budgets.values()),
        )
    except Exception as exc:
        log.exception("Attempt failed for %s", job.id)
        if await queue.fail(job, str(exc)) and job.attempts >= queue.LIMIT:
            failures.inc()
            terminal = True
    finally:
        for task in (beat, work):
            task.cancel()
        await asyncio.gather(beat, work, return_exceptions=True)
        if terminal:
            duration.observe(
                time.time() - job.created_at.replace(tzinfo=UTC).timestamp()
            )


async def listen(wake):
    while True:
        try:
            async with (
                redis.from_url(settings.redis_url, socket_connect_timeout=1) as client,
                client.pubsub() as channel,
            ):
                await channel.subscribe(WAKE)
                async for event in channel.listen():
                    if event["type"] == "message":
                        wake.set()
        except (redis.RedisError, OSError):
            await asyncio.sleep(2)


async def consume(stop, concurrency):
    slots = asyncio.BoundedSemaphore(concurrency)
    wake = asyncio.Event()
    active = set()

    async def run(job):
        try:
            await process_job(job)
        except Exception:
            log.exception("Lease will expire for %s", job.id)
        finally:
            slots.release()

    listener = asyncio.create_task(listen(wake))
    try:
        while not stop.is_set():
            await slots.acquire()
            if stop.is_set():
                slots.release()
                break
            wake.clear()
            job = await queue.claim(OWNER)
            if job:
                task = asyncio.create_task(run(job))
                active.add(task)
                task.add_done_callback(active.discard)
            else:
                slots.release()
                try:
                    await asyncio.wait_for(wake.wait(), timeout=1)
                except TimeoutError:
                    pass
    finally:
        listener.cancel()
        await asyncio.gather(listener, *active, return_exceptions=True)


async def main():
    await init_db()
    stop = asyncio.Event()
    server = uvicorn.Server(
        uvicorn.Config(app, host="0.0.0.0", port=18081, access_log=False)
    )
    # The worker owns SIGTERM so health and lease renewal continue while draining.
    server.capture_signals = nullcontext
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    metrics = asyncio.create_task(server.serve())
    metrics.add_done_callback(lambda _: stop.set())
    try:
        await consume(stop, settings.worker_concurrency)
    finally:
        server.should_exit = True
        await metrics


if __name__ == "__main__":
    asyncio.run(main())
