# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Unit tests for the tenant render.

import pytest

from elpio.models.tenant import TenantSpec
from elpio.tenant import platform_namespaces, render_tenant

FULL = TenantSpec.from_cr(
    {
        "namespace": "team-acme",
        "rbac": {"role": "admin", "users": ["alice@acme.io"], "groups": ["acme-devs"]},
        "resourceQuota": {"cpu": "4", "memory": "8Gi", "pods": 20},
        "limits": {"defaultCpu": "1"},
        "secrets": [{"name": "registry", "data": {"token": "s3cr3t"}, "reflect": True}],
    }
)


def _by_kind(objs):
    out = {}
    for o in objs:
        out.setdefault(o["kind"], []).append(o)
    return out


def test_renders_full_guardrail_set():
    objs = render_tenant("acme", FULL)
    kinds = {o["kind"] for o in objs}
    assert kinds == {
        "Namespace",
        "ServiceAccount",
        "ResourceQuota",
        "LimitRange",
        "NetworkPolicy",
        "RoleBinding",
        "Secret",
    }
    # namespace override is honoured everywhere
    ns_names = {o["metadata"].get("namespace") for o in objs if o["kind"] != "Namespace"}
    assert ns_names == {"team-acme"}
    assert _by_kind(objs)["Namespace"][0]["metadata"]["name"] == "team-acme"


def test_rbac_binds_users_groups_and_bound_sa():
    rb = _by_kind(render_tenant("acme", FULL))["RoleBinding"][0]
    assert rb["roleRef"]["name"] == "admin"
    subjects = {(s["kind"], s["name"]) for s in rb["subjects"]}
    assert ("User", "alice@acme.io") in subjects
    assert ("Group", "acme-devs") in subjects
    assert ("ServiceAccount", "acme-sa") in subjects  # the bound SA is always included


def test_quota_maps_requests_and_limits():
    hard = _by_kind(render_tenant("acme", FULL))["ResourceQuota"][0]["spec"]["hard"]
    assert hard["requests.cpu"] == "4" and hard["limits.cpu"] == "4"
    assert hard["requests.memory"] == "8Gi" and hard["limits.memory"] == "8Gi"
    assert hard["pods"] == "20"


def test_reflected_secret_is_annotated():
    secret = _by_kind(render_tenant("acme", FULL))["Secret"][0]
    assert secret["data"] == {"token": "czNjcjN0"}
    assert secret["metadata"]["annotations"]["reflector.v1.k8s.emberstack.com/reflection-allowed"] == "true"


def test_owner_reference_propagates_to_all_children():
    owner = {"apiVersion": "elpio.io/v1alpha1", "kind": "ElpioTenant", "name": "acme", "uid": "u1"}
    objs = render_tenant("acme", FULL, owner=owner)
    assert all(o["metadata"]["ownerReferences"] == [owner] for o in objs)


def test_defaults_minimal_tenant():
    objs = render_tenant("solo", TenantSpec.from_cr({}))
    kinds = {o["kind"] for o in objs}
    # no quota/limits/secrets requested → just ns + sa + isolation + rbac
    assert kinds == {"Namespace", "ServiceAccount", "NetworkPolicy", "RoleBinding"}
    assert objs[0]["metadata"]["name"] == "solo"


def _sources(spec, **kwargs):
    policy = _by_kind(render_tenant("acme", TenantSpec.from_cr(spec), **kwargs))["NetworkPolicy"][0]
    assert policy["spec"]["podSelector"] == {} and policy["spec"]["policyTypes"] == ["Ingress"]
    (rule,) = policy["spec"]["ingress"]
    return rule["from"]


def test_isolation_lets_in_the_tenant_and_the_named_namespaces_only():
    assert _sources({}) == [{"podSelector": {}}]
    assert _sources({}, allowed=["keda", "kourier-system"]) == [
        {"podSelector": {}},
        {
            "namespaceSelector": {
                "matchExpressions": [
                    {
                        "key": "kubernetes.io/metadata.name",
                        "operator": "In",
                        "values": ["keda", "kourier-system"],
                    }
                ]
            }
        },
    ]


def test_no_policy_without_isolation():
    spec = TenantSpec.from_cr({"networkIsolation": False})
    assert "NetworkPolicy" not in _by_kind(render_tenant("acme", spec, allowed=["keda"]))


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({}, ["keda", "knative-serving", "kourier-system"]),
        ({"ELPIO_ENGINE": "keda"}, ["keda"]),
        (
            {"ELPIO_ENGINE": "keda", "ELPIO_KEDA_HTTP_SCALER": "scaler.http-add-on:9090"},
            ["http-add-on", "keda"],
        ),
        (
            {"ELPIO_ENGINE": "keda", "ELPIO_KEDA_HTTP_SCALER": "scaler.other.svc.cluster.local:9090"},
            ["keda", "other"],
        ),
        ({"ELPIO_ENGINE": "keda", "ELPIO_KEDA_HTTP_SCALER": "scaler:9090"}, ["keda"]),
        (
            {"ELPIO_ENGINE": "keda", "ELPIO_TENANT_ALLOWED_NAMESPACES": " ingress-nginx, ,keda,"},
            ["ingress-nginx", "keda"],
        ),
    ],
)
def test_platform_namespaces(monkeypatch, env, expected):
    for name in ("ELPIO_ENGINE", "ELPIO_KEDA_HTTP_SCALER", "ELPIO_TENANT_ALLOWED_NAMESPACES"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert platform_namespaces() == expected
