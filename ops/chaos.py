"""Run against an idle orchestrator API with one worker."""

import os
import subprocess
import sys
import time
import uuid

import httpx

api = httpx.Client(base_url=os.getenv("API", "http://localhost:8000"), timeout=5)
key = str(uuid.uuid4())


headers = {"Idempotency-Key": key}


def postgres(sql):
    return subprocess.check_output(
        [
            "kubectl",
            "--context",
            "kind-orch",
            "-n",
            "orch",
            "exec",
            "deploy/postgres",
            "--",
            "psql",
            "-U",
            "postgres",
            "-Atc",
            sql,
        ],
        text=True,
    ).strip()


def submit():
    return (
        api.post(
            "/jobs", headers=headers, json={"query": "Explain large language models"}
        )
        .raise_for_status()
        .json()
    )


def wait(status):
    for _ in range(1800):
        job = api.get("/jobs/" + key).raise_for_status().json()
        if job["status"] == "failed":
            raise AssertionError(job)
        if job["status"] == status:
            print(job, flush=True)
            return job
        time.sleep(0.2)
    raise TimeoutError(job)


submission = submit()
key = submission["id"]
first = wait("running")
assert first["attempts"] == 1
if "--local" in sys.argv:
    assert first["owner"] == os.environ["TEST_WORKER_PID"]
    os.kill(int(first["owner"]), 9)
    worker = subprocess.Popen([sys.executable, "-m", "app.worker.main"])
else:
    checked = str(uuid.UUID(key))
    started = postgres(
        f"SELECT count(*) FROM execution_logs WHERE job_id='{checked}' AND event_type='JOB_START'"
    )
    assert started == "1", "Expected a live orchestrator execution"
    print("Confirmed JOB_START in PostgreSQL before killing worker", flush=True)
    subprocess.run(
        [
            "kubectl",
            "--context",
            "kind-orch",
            "-n",
            "orch",
            "delete",
            "pod",
            first["owner"],
            "--grace-period=0",
            "--force",
        ],
        check=True,
    )
try:
    job = wait("completed")
    assert job["attempts"] == 2 and job["results"] == 1
    assert submit() == submission
    assert job["result"] and job["owner"] != first["owner"]
    if "--local" not in sys.argv:
        checked = str(uuid.UUID(key))
        sql = f"""SELECT count(*) FROM jobs WHERE id='{checked}' AND attempts=2
            AND status='COMPLETED' AND final_answer IS NOT NULL
            AND json_array_length(routing_plan)>0
            AND EXISTS (SELECT 1 FROM execution_logs WHERE job_id='{checked}' AND event_type='JOB_END')"""
        count = postgres(sql)
        assert count.strip() == "1", count
        print("Verified one PostgreSQL answer, routing plan and JOB_END event")

    assert (
        api.post("/jobs", headers=headers, json={"query": "different"}).status_code
        == 409
    )
finally:
    if "--local" in sys.argv:
        worker.terminate()
        worker.wait()
