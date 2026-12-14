import uuid

import redis.asyncio as redis
from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from app.config import settings
from app.worker import queue

router = APIRouter()
WAKE = "mega_ai:wake"


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str = Field(min_length=1)


@router.post("/jobs", status_code=202)
async def submit(
    body: Submission, idempotency_key: str = Header(min_length=1, max_length=200)
):
    try:
        key, created = await queue.submit(idempotency_key, body.query)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if created:
        try:
            async with redis.from_url(
                settings.redis_url, socket_connect_timeout=0.25, socket_timeout=0.25
            ) as client:
                await client.publish(WAKE, "1")
        except redis.RedisError:
            pass  # The commit already succeeded. Workers also poll PostgreSQL.
    return {"id": key}


@router.get("/jobs/{key}")
async def read(key: uuid.UUID):
    job = await queue.read(str(key))
    if not job or not job.idempotency_key:
        raise HTTPException(404)
    return {
        "id": job.id,
        "status": job.status.value,
        "owner": job.owner,
        "attempts": job.attempts,
        "result": job.final_answer,
        "results": int(job.final_answer is not None),
        "error": job.error_message,
    }
