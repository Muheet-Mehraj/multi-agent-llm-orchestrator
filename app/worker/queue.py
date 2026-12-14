"""Durable queue. Only requests with an idempotency key belong to workers."""

from datetime import timedelta

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert

from app.config import settings
from app.database import AsyncSessionLocal as Session
from app.database import Job, JobStatus

LEASE = settings.worker_lease_seconds
LIMIT = settings.worker_max_attempts
UTC_NOW = func.timezone("UTC", func.now())
EXPIRED = and_(Job.status == JobStatus.RUNNING, Job.lease_until <= func.now())
READY = and_(
    Job.idempotency_key.is_not(None),
    or_(
        and_(
            Job.status == JobStatus.PENDING,
            or_(Job.available_at.is_(None), Job.available_at <= func.now()),
        ),
        EXPIRED,
    ),
)


async def submit(key, query):
    async with Session.begin() as db:
        stmt = (
            insert(Job)
            .values(query=query, idempotency_key=key)
            .on_conflict_do_nothing(index_elements=[Job.idempotency_key])
            .returning(Job.id)
        )
        created = await db.scalar(stmt)
        if created:
            return created, True
        existing = await db.scalar(select(Job).where(Job.idempotency_key == key))
        if existing.query != query:
            raise ValueError("Idempotency key already used for a different query")
        return existing.id, False


async def read(key):
    async with Session() as db:
        return await db.get(Job, key)


async def depth():
    async with Session() as db:
        return await db.scalar(select(func.count()).select_from(Job).where(READY))


async def claim(owner, lease=LEASE, limit=LIMIT):
    async with Session.begin() as db:
        # Even a crash on the last allowed attempt must reach a terminal state.
        exhausted = (
            select(Job.id)
            .where(READY, Job.attempts >= limit)
            .with_for_update(skip_locked=True)
        )
        await db.execute(
            update(Job)
            .where(Job.id.in_(exhausted))
            .values(
                status=JobStatus.FAILED,
                completed_at=UTC_NOW,
                lease_until=None,
                error_message="Worker lease expired at attempt limit",
            )
            .execution_options(synchronize_session=False)
        )
        candidate = (
            select(Job.id)
            .where(READY, Job.attempts < limit)
            .order_by(Job.created_at, Job.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        return await db.scalar(
            update(Job)
            .where(Job.id == candidate.scalar_subquery())
            .values(
                status=JobStatus.RUNNING,
                owner=owner,
                attempts=Job.attempts + 1,
                available_at=None,
                lease_until=func.now() + timedelta(seconds=lease),
            )
            .returning(Job)
            .execution_options(synchronize_session=False)
        )


async def _write(job, **values):
    async with Session.begin() as db:
        stmt = (
            update(Job)
            .where(
                Job.id == job.id,
                Job.attempts == job.attempts,
                Job.status == JobStatus.RUNNING,
                Job.owner == job.owner,
                Job.lease_until > func.clock_timestamp(),
            )
            .values(**values)
            .returning(Job.id)
        )
        return bool(await db.scalar(stmt))


async def renew(job, lease=LEASE):
    return await _write(job, lease_until=func.now() + timedelta(seconds=lease))


async def complete(job, answer, **metadata):
    return await _write(
        job,
        status=JobStatus.COMPLETED,
        final_answer=answer,
        error_message=None,
        lease_until=None,
        completed_at=UTC_NOW,
        **metadata,
    )


async def fail(job, error, limit=LIMIT, backoff=1):
    if job.attempts >= limit:
        return await _write(
            job,
            status=JobStatus.FAILED,
            error_message=error,
            completed_at=UTC_NOW,
            lease_until=None,
        )
    delay = min(60, backoff * 2 ** (job.attempts - 1))
    return await _write(
        job,
        status=JobStatus.PENDING,
        error_message=error,
        owner=None,
        lease_until=None,
        available_at=func.now() + timedelta(seconds=delay),
    )
