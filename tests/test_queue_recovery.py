"""PostgreSQL integration tests. Each test uses its own disposable schema."""

import asyncio
import os
import uuid

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.database import Base
from app.main import app
from app.worker import main as worker
from app.worker import queue

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def api(monkeypatch):
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("set TEST_DATABASE_URL to run PostgreSQL tests")
    schema = "test_" + uuid.uuid4().hex
    db = create_async_engine(
        url, connect_args={"server_settings": {"search_path": schema}}
    )
    async with db.begin() as conn:
        await conn.execute(text(f"CREATE SCHEMA {schema}"))
        await conn.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(
        queue, "Session", async_sessionmaker(db, expire_on_commit=False)
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client
    finally:
        async with db.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        await db.dispose()


async def post(api, key="key", query="hello"):
    return await api.post(
        "/jobs", headers={"Idempotency-Key": key}, json={"query": query}
    )


async def test_submit(api):
    res = await post(api)
    assert res.status_code == 202
    key = res.json()["id"]
    assert (await api.get("/jobs/" + key)).json()["status"] == "pending"
    assert await queue.depth() == 1
    job = await queue.claim("one")
    assert job.id == key and job.attempts == 1
    assert await queue.depth() == 0


async def test_reclaim_after_crash(api):
    await post(api)
    first = await queue.claim("dead", lease=0.1)
    assert await queue.claim("other") is None
    await asyncio.sleep(0.15)
    second = await queue.claim("other")
    assert second.id == first.id and second.attempts == 2
    assert await queue.complete(second, "answer")
    assert not await queue.complete(second, "duplicate")
    row = (await api.get("/jobs/" + first.id)).json()
    assert row["result"] == "answer" and row["results"] == 1


async def test_idempotency(api):
    a, b = await asyncio.gather(post(api), post(api))
    assert a.status_code == b.status_code == 202 and a.json() == b.json()
    assert (await post(api, query="changed")).status_code == 409
    assert await queue.depth() == 1


async def test_retry_exhaustion(api):
    await post(api)
    job = await queue.claim("a")
    await queue.fail(job, "first", limit=2, backoff=0.15)
    assert await queue.claim("b") is None
    await asyncio.sleep(0.2)
    job = await queue.claim("b")
    await queue.fail(job, "last", limit=2)
    row = (await api.get("/jobs/" + job.id)).json()
    assert row["status"] == "failed" and row["error"] == "last" and row["attempts"] == 2
    assert await queue.claim("c") is None


async def test_stale_writer(api):
    await post(api)
    old = await queue.claim("a", lease=0.1)
    await asyncio.sleep(0.15)
    new = await queue.claim("b")
    assert not await queue.renew(old)
    assert not await queue.fail(old, "stale")
    assert await queue.complete(new, "winner")
    assert not await queue.complete(old, "late")
    assert (await api.get("/jobs/" + old.id)).json()["result"] == "winner"


async def test_bounded_claims(api, monkeypatch):
    for i in range(4):
        await post(api, str(i))
    stop = asyncio.Event()
    gate = asyncio.Event()
    seen = []

    async def hold(job):
        seen.append(job.id)
        await gate.wait()

    monkeypatch.setattr(worker, "process_job", hold)
    run = asyncio.create_task(worker.consume(stop, 2))
    try:
        for _ in range(100):
            if len(seen) == 2:
                break
            await asyncio.sleep(0.02)
        assert len(seen) == 2 and await queue.depth() == 2
    finally:
        stop.set()
        gate.set()
        await asyncio.wait_for(run, 3)


async def test_heartbeat_and_attempt_limit(api, monkeypatch):
    await post(api)
    job = await queue.claim("live", lease=0.6)
    monkeypatch.setattr(queue, "LEASE", 0.6)
    beat = asyncio.create_task(worker.heartbeat(job))
    try:
        await asyncio.sleep(0.8)
        assert await queue.claim("other") is None
    finally:
        beat.cancel()
        await asyncio.gather(beat, return_exceptions=True)
    await queue.renew(job, lease=0.1)
    await asyncio.sleep(0.15)
    assert await queue.claim("other", limit=1) is None
    assert (await queue.read(job.id)).status.value == "failed"


async def test_query_jobs_never_claimed(api):
    from app.database import Job

    async with queue.Session.begin() as db:
        db.add(Job(query="stream"))
    assert await queue.depth() == 0
    assert await queue.claim("worker") is None


async def test_parallel_claims(api):
    await post(api)
    jobs = await asyncio.gather(*(queue.claim(str(i)) for i in range(6)))
    assert len([job for job in jobs if job]) == 1
