# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-25
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Every Elpio object we write or document is one its CRD accepts.

"""Every Elpio object we write or document is one its CRD accepts."""

import re

import pytest
import yaml
from crd_schema import ROOT, crd_violations, load_crds
from fastapi.testclient import TestClient

from elpio.api.app import create_app
from elpio.api.gateway import FleetRegistry, InMemoryCRGateway
from elpio.function import render_service
from elpio.models.function import FunctionSpec
from elpio.models.service import ElpioServiceSpec
from elpio.providers.identity import NullIdentityProvider

CRDS = load_crds()
DIGEST = "sha256:" + "a" * 64
FULL_SERVICE = {
    "image": "registry.test:5000/acme/api:1",
    "port": 8081,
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
    "scaling": {"minScale": 1, "maxScale": 5, "target": 50, "metric": "rps", "startOnDeploy": True},
    "ingress": {"host": "api.example.com", "tls": True},
    "serviceAccount": "api",
    "unprivileged": True,
    "traffic": [{"revisionName": "api-1", "percent": 80}, {"latestRevision": True, "percent": 20}],
}


def _refused(obj):
    return crd_violations(obj, CRDS[obj["kind"]])


def test_the_check_refuses_what_the_api_server_refuses():
    service = {"apiVersion": "elpio.io/v1alpha1", "kind": "ElpioService"}
    assert _refused({**service, "spec": {"image": "a:1"}}) == ["spec.image: expected object, got 'a:1'"]
    assert _refused({**service, "spec": {}}) == ["spec.image: required"]
    image = {"repository": "a", "digest": "b"}
    assert _refused({**service, "spec": {"image": image}}) == ["spec.image.digest: not declared"]


def test_the_api_server_writes_no_dispatcher_image():
    """What it writes stays in the task, and outlives the version that wrote it."""
    for version in CRDS["ElpioTask"]["spec"]["versions"]:
        spec = version["schema"]["openAPIV3Schema"]["properties"]["spec"]["properties"]
        assert "default" not in spec["dispatcherImage"]


# With a digest is every generation of a function; without one is what an
# earlier pipeline leaves.
@pytest.mark.parametrize("digest", [DIGEST, None])
@pytest.mark.parametrize("image", ["ghcr.io/acme/fn:v2", "ghcr.io/acme/fn", "172.18.0.4:5000/fn:v2"])
def test_the_service_of_a_function_is_accepted(image, digest):
    spec = FunctionSpec.from_cr(
        {
            "source": {"git": {"url": "u"}},
            "runtime": "python",
            "image": image,
            "env": [{"name": "A", "value": "1"}],
            "serviceAccount": "fn",
        }
    )
    service = render_service("fn", "demo", spec, digest=digest)
    assert _refused(service) == []
    # What the service handler hands to the engine is the image that was built.
    expected = f"{image.removesuffix(':v2')}@{digest}" if digest else image
    assert str(ElpioServiceSpec.from_cr(service["spec"]).image) == expected


def test_a_service_created_through_the_api_is_accepted():
    client = TestClient(
        create_app(
            identity=NullIdentityProvider(), registry=FleetRegistry(), gateway=InMemoryCRGateway()
        ),
        headers={"Authorization": "Bearer dev-token"},
    )
    assert client.post("/clusters", json={"name": "c"}).status_code == 201
    body = {"name": "api", "namespace": "demo", "spec": FULL_SERVICE}
    answer = client.post("/clusters/c/services", json=body)
    assert answer.status_code == 201
    assert _refused(answer.json()) == []


def _documented():
    for path in sorted((ROOT / "examples").glob("*.yaml")):
        for doc in yaml.safe_load_all(path.read_text()):
            if doc and doc.get("apiVersion", "").startswith("elpio.io/"):
                yield pytest.param(doc, id=path.name)
    blocks = re.findall(r"```yaml\n(.*?)```", (ROOT / "README.md").read_text(), re.S)
    for i, block in enumerate(blocks):
        # A block may show the spec alone.
        doc = {"apiVersion": "elpio.io/v1alpha1", "kind": "ElpioService", **yaml.safe_load(block)}
        yield pytest.param(doc, id=f"README-{i}")


@pytest.mark.parametrize("doc", _documented())
def test_documented_resources_are_accepted(doc):
    assert _refused(doc) == []
