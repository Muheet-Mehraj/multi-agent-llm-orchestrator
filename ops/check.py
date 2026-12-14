import subprocess

import yaml

objects = list(
    yaml.safe_load_all(subprocess.check_output(["helm", "template", "orch", "deploy"]))
)


def get(kind, name):
    return next(
        o["spec"]
        for o in objects
        if o and o["kind"] == kind and o["metadata"]["name"] == name
    )


for name in ["worker", "api"]:
    spec = get("Deployment", name)
    pod = spec["template"]["spec"]
    assert pod["securityContext"]["runAsNonRoot"]
    c = pod["containers"][0]
    assert c["readinessProbe"] and c["livenessProbe"]
    assert len(c["image"].split(":")[-1]) == 40
assert "replicas" not in get("Deployment", "worker")
scale = get("ScaledObject", "worker")
assert scale["triggers"][0]["metadata"]["listName"] == "demo:ready"
for name in ["redis", "postgres"]:
    assert get("PersistentVolumeClaim", name)
assert get("NetworkPolicy", "default-deny")["podSelector"] == {}
