# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-25
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The API server accepts every object the operator renders.

"""The API server accepts every object the operator renders.

Custom resources are compared with the schema installed in the cluster, built-in
ones are applied as a server-side dry run. Nothing is created. A PipelineRun is
left out: its schema accepts anything.
"""

import json
import os
import subprocess

import pytest
from crd_schema import crd_violations

from elpio.engines.keda import KedaEngine
from elpio.engines.knative import KnativeEngine
from elpio.models.service import ElpioServiceSpec
from elpio.models.task import TaskSpec
from elpio.models.tenant import TenantSpec
from elpio.task import render_task
from elpio.tenant import render_tenant

# The cluster of either leg has the same CRDs: once is enough.
_ENGINE = os.getenv("ELPIO_ENGINE", "knative").lower()
pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(_ENGINE != "knative", reason="runs in the knative leg only"),
]

NS = "default"
# Not installed in the e2e cluster.
UNCHECKED = {"Certificate", "ExternalSecret"}
SERVICE = {
    "image": "ghcr.io/acme/api:1",
    "env": [
        {"name": "A", "value": "1"},
        {"name": "B", "valueFrom": {"secretKeyRef": {"name": "s", "key": "k"}}},
    ],
    "envFrom": [{"prefix": "P_", "configMapRef": {"name": "c"}}],
    "externalSecrets": [
        {"name": "db", "storeRef": "vault", "data": [{"secretKey": "p", "remoteKey": "prod/db"}]}
    ],
    "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}, "limits": {"memory": "1Gi"}},
    "readinessProbe": {"path": "/healthz", "initialDelaySeconds": 1},
    "scaling": {"minScale": 0, "maxScale": 5, "target": 50},
    "ingress": {"host": "api.example.com", "tls": True},
    "serviceAccount": "default",
    "unprivileged": True,
    "traffic": [{"revisionName": "api-1", "percent": 80}, {"latestRevision": True, "percent": 20}],
}
TASK = {
    "queue": "jobs",
    "handlerService": "worker",
    "schedule": "*/5 * * * *",
    "minReplicas": 0,
    "maxReplicas": 3,
}
TENANT = {
    "rbac": {"role": "edit", "users": ["alice@example.com"], "groups": ["devs"]},
    "resourceQuota": {"cpu": "4", "memory": "8Gi", "pods": 20},
    "limits": {"defaultCpu": "1"},
    "secrets": [{"name": "registry", "data": {"token": "x"}, "reflect": True}],
}


def _rendered():
    digest = "registry.test:5000/fn@sha256:" + "a" * 64
    for name, spec in {
        "service": SERVICE,
        "function": {"image": {"repository": digest}},
        "cpu": {**SERVICE, "scaling": {"maxScale": 3, "metric": "cpu"}},
    }.items():
        for engine in (KnativeEngine(), KedaEngine()):
            for obj in engine.render("check", NS, ElpioServiceSpec.from_cr(spec)):
                yield f"{engine.name}-{name}", obj
    for broker in ("nats", "redis", "rabbitmq"):
        spec = TaskSpec.from_cr({**TASK, "broker": {"type": broker, "address": "broker.infra:1234"}})
        for obj in render_task("check", NS, spec):
            yield f"task-{broker}", obj
        access = {
            "auth": {"secretName": "mq", "usernameEnv": "USER", "passwordEnv": "PASS"},
            "tls": {"enabled": True, "caSecretName": "mq-ca"},
        }
        spec = TaskSpec.from_cr(
            {**TASK, "broker": {"type": broker, "address": "broker.infra:1234", **access}}
        )
        for obj in render_task("check", NS, spec):
            yield f"task-{broker}-secured", obj
    for obj in render_tenant("check", TenantSpec.from_cr(TENANT)):
        # The tenant namespace does not exist in a dry run.
        if obj["kind"] != "Namespace":
            obj["metadata"]["namespace"] = NS
        yield "tenant", obj


def _kubectl(*args, stdin=None):
    return subprocess.run(["kubectl", *args], input=stdin, capture_output=True, text=True)


@pytest.fixture(scope="module")
def crds():
    done = _kubectl("get", "crd", "-o", "json")
    assert done.returncode == 0, done.stderr
    items = json.loads(done.stdout)["items"]
    return {(c["spec"]["group"], c["spec"]["names"]["kind"]): c for c in items}


@pytest.mark.parametrize(
    "obj", [pytest.param(obj, id=f"{source}-{obj['kind']}") for source, obj in _rendered()]
)
def test_the_api_server_accepts_a_rendered_object(crds, obj):
    if obj["kind"] in UNCHECKED:
        pytest.skip(f"{obj['kind']} is not installed in the e2e cluster")
    crd = crds.get((obj["apiVersion"].partition("/")[0], obj["kind"]))
    if crd:
        assert crd_violations(obj, crd) == []
        return
    done = _kubectl(
        "apply", "--server-side", "--dry-run=server", "-f", "-", stdin=json.dumps(obj)
    )
    assert done.returncode == 0, done.stderr
