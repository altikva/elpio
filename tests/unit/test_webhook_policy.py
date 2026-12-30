# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Unit tests for the webhook policy.

import base64
import json
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from elpio.webhook.policy import review
from elpio.webhook.server import app


def _ar(obj, uid="uid-1"):
    return {
        "apiVersion": "admission.k8s.io/v1",
        "kind": "AdmissionReview",
        "request": {"uid": uid, "kind": {"kind": obj.get("kind", "ElpioService")}, "object": obj},
    }


def _svc(spec):
    return {"kind": "ElpioService", "metadata": {"name": "api"}, "spec": spec}


def _patch_ops(resp):
    body = resp["response"]
    if "patch" not in body:
        return []
    return json.loads(base64.b64decode(body["patch"]))


def test_denies_service_without_image():
    resp = review(_ar(_svc({})))
    assert resp["response"]["allowed"] is False
    assert "image" in resp["response"]["status"]["message"]


def test_allows_and_defaults_scale_to_zero():
    resp = review(_ar(_svc({"image": {"repository": "ghcr.io/acme/api", "tag": "1"}})))
    assert resp["response"]["allowed"] is True
    assert {"op": "add", "path": "/spec/scaling", "value": {"minScale": 0}} in _patch_ops(resp)


def test_defaults_minscale_when_scaling_present():
    resp = review(_ar(_svc({"image": "ghcr.io/acme/api:1", "scaling": {"maxScale": 5}})))
    ops = _patch_ops(resp)
    assert {"op": "add", "path": "/spec/scaling/minScale", "value": 0} in ops


def test_no_patch_when_minscale_explicit():
    resp = review(_ar(_svc({"image": "ghcr.io/acme/api:1", "scaling": {"minScale": 1}})))
    assert resp["response"]["allowed"] is True
    assert "patch" not in resp["response"]


def test_registry_allowlist_denies_foreign_image():
    resp = review(_ar(_svc({"image": "docker.io/evil/x:1"})), allowed_registries=["ghcr.io/acme"])
    assert resp["response"]["allowed"] is False
    assert "registry not allowed" in resp["response"]["status"]["message"]


def test_registry_allowlist_permits_listed_image():
    resp = review(_ar(_svc({"image": "ghcr.io/acme/api:1"})), allowed_registries=["ghcr.io/acme"])
    assert resp["response"]["allowed"] is True


def test_digest_reference_passes_the_allowlist_and_the_latest_ban():
    image = "ghcr.io/acme/api@sha256:" + "a" * 64
    policy = {"allowed_registries": ["ghcr.io/acme/api"], "ban_latest": True}
    assert review(_ar(_svc({"image": image})), **policy)["response"]["allowed"] is True


def test_registry_allowlist_denies_foreign_digest_reference():
    image = "docker.io/evil/x@sha256:" + "a" * 64
    resp = review(_ar(_svc({"image": image})), allowed_registries=["ghcr.io/acme"])
    assert resp["response"]["allowed"] is False


def test_uid_is_echoed():
    resp = review(_ar(_svc({"image": "ghcr.io/acme/api:1"}), uid="abc-123"))
    assert resp["response"]["uid"] == "abc-123"


def test_ban_latest_rejects_explicit_latest_tag():
    resp = review(_ar(_svc({"image": "ghcr.io/acme/api:latest"})), ban_latest=True)
    assert resp["response"]["allowed"] is False
    assert "mutable image tag" in resp["response"]["status"]["message"]


def test_ban_latest_rejects_bare_repo():
    resp = review(_ar(_svc({"image": "ghcr.io/acme/api"})), ban_latest=True)
    assert resp["response"]["allowed"] is False
    assert "mutable image tag" in resp["response"]["status"]["message"]


def test_ban_latest_rejects_dict_without_tag():
    resp = review(_ar(_svc({"image": {"repository": "ghcr.io/acme/api"}})), ban_latest=True)
    assert resp["response"]["allowed"] is False


def test_ban_latest_allows_pinned_tag():
    resp = review(_ar(_svc({"image": "ghcr.io/acme/api:1.2"})), ban_latest=True)
    assert resp["response"]["allowed"] is True


def test_ban_latest_off_by_default_allows_latest():
    resp = review(_ar(_svc({"image": "ghcr.io/acme/api:latest"})))
    assert resp["response"]["allowed"] is True


def test_require_requests_rejects_spec_without_requests():
    resp = review(_ar(_svc({"image": "ghcr.io/acme/api:1"})), require_requests=True)
    assert resp["response"]["allowed"] is False
    assert "requests" in resp["response"]["status"]["message"]


def test_require_requests_rejects_partial_requests():
    spec = {"image": "ghcr.io/acme/api:1", "resources": {"requests": {"cpu": "100m"}}}
    resp = review(_ar(_svc(spec)), require_requests=True)
    assert resp["response"]["allowed"] is False


def test_require_requests_allows_spec_with_requests():
    spec = {
        "image": "ghcr.io/acme/api:1",
        "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}},
    }
    resp = review(_ar(_svc(spec)), require_requests=True)
    assert resp["response"]["allowed"] is True


def test_require_requests_off_by_default_allows_missing():
    resp = review(_ar(_svc({"image": "ghcr.io/acme/api:1"})))
    assert resp["response"]["allowed"] is True


def test_server_mutate_and_health():
    client = TestClient(app)
    assert client.get("/healthz").json() == {"status": "ok"}
    r = client.post("/mutate", json=_ar(_svc({"image": "ghcr.io/acme/api:1"})))
    assert r.status_code == 200
    assert r.json()["response"]["allowed"] is True


def test_object_image_pinned_by_digest_passes_the_policy():
    image = {"repository": "registry.test:5000/acme/api@sha256:" + "a" * 64}
    policy = {"allowed_registries": ["registry.test:5000/acme"], "ban_latest": True}
    assert review(_ar(_svc({"image": image})), **policy)["response"]["allowed"] is True


def test_registry_port_is_not_a_tag():
    resp = review(_ar(_svc({"image": "registry.test:5000/api"})), ban_latest=True)
    assert resp["response"]["allowed"] is False


def _tenant(operation="CREATE", name="acme", **spec):
    review_of = _ar({"kind": "ElpioTenant", "metadata": {"name": name}, "spec": spec})
    review_of["request"]["operation"] = operation
    return review_of


@pytest.mark.parametrize("tenant", [{"name": "keda"}, {"namespace": "keda"}])
def test_a_new_tenant_cannot_take_a_namespace_of_the_platform(tenant):
    response = review(_tenant(**tenant), reserved=["keda"])["response"]
    assert response["allowed"] is False
    assert "namespace keda has a part" in response["status"]["message"]


@pytest.mark.parametrize(
    "tenant",
    [{}, {"name": "keda", "namespace": "team-a"}, {"name": "keda", "operation": "UPDATE"}],
)
def test_other_tenants_pass(tenant):
    """An update too: a tenant that has such a namespace already can still change."""
    assert review(_tenant(**tenant), reserved=["keda"])["response"]["allowed"] is True


def test_the_server_reserves_the_namespaces_that_the_tenants_let_in(monkeypatch):
    monkeypatch.setenv("ELPIO_ENGINE", "knative")
    monkeypatch.setenv("ELPIO_TENANT_ALLOWED_NAMESPACES", "ingress")
    client = TestClient(app)
    for name in ("keda", "knative-serving", "kourier-system", "ingress", "acme"):
        response = client.post("/mutate", json=_tenant(name=name)).json()["response"]
        assert response["allowed"] is (name == "acme"), name


@pytest.mark.parametrize("registries, said", [("", True), (" , ", True), ("ghcr.io/altikva", False)])
def test_the_server_says_when_it_starts_that_every_registry_is_accepted(
    monkeypatch, caplog, registries, said
):
    monkeypatch.setenv("ELPIO_ALLOWED_REGISTRIES", registries)
    with TestClient(app):
        pass
    assert ("images from every registry are accepted" in caplog.text) is said


def test_the_webhook_file_leaves_the_list_of_registries_to_the_cluster():
    """A value here would replace the list set on the cluster each time the file is applied."""
    file = Path(__file__).parents[2] / "deploy" / "webhook" / "webhook.yaml"
    deployment = next(d for d in yaml.safe_load_all(file.read_text()) if d["kind"] == "Deployment")
    env = deployment["spec"]["template"]["spec"]["containers"][0]["env"]
    assert [e["name"] for e in env] == ["ELPIO_ENGINE"]
