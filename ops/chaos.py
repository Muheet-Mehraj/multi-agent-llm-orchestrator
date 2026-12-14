"""Run against an idle demo API with one worker."""

import os
import subprocess
import sys
import time
import uuid

import httpx

api = httpx.Client(base_url=os.getenv("API", "http://localhost:8000"), timeout=5)
key = str(uuid.uuid4())


def submit():
    return (
        api.post("/jobs", json={"id": key, "query": "recover me"})
        .raise_for_status()
        .json()
    )


def wait(status):
    for _ in range(1800):
        job = api.get("/jobs/" + key).raise_for_status().json()
        if job["status"] == status:
            print(job, flush=True)
            return job
        time.sleep(0.2)
    raise TimeoutError(job)


assert submit()["id"] == key
first = wait("running")
assert first["attempts"] == 1
if "--local" in sys.argv:
    assert first["owner"] == os.environ["TEST_WORKER_PID"]
    os.kill(int(first["owner"]), 9)
    worker = subprocess.Popen([sys.executable, "-m", "app.demo", "worker"])
else:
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
    job = wait("done")
    assert job["attempts"] == 2 and job["results"] == 1
    assert submit() == job
    assert api.post("/jobs", json={"id": key, "query": "different"}).status_code == 409
finally:
    if "--local" in sys.argv:
        worker.terminate()
        worker.wait()
