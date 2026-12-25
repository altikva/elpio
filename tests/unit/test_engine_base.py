# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-05
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Unit tests for the serving-engine base: the abstract interface
#              through a minimal concrete engine, the selector and the shared
#              render helpers.

import pytest

from elpio.engines import base
from elpio.engines.base import ServingEngine, get_engine
from elpio.engines.keda import KedaEngine
from elpio.engines.knative import KnativeEngine
from elpio.models.service import (
    ElpioServiceSpec,
    EnvFromSource,
    EnvVar,
    ExternalSecret,
    ResourceUnits,
)


class EchoEngine(ServingEngine):
    """The smallest engine that satisfies the interface, built on the helpers."""

    name = "echo"

    def render(self, name, namespace, spec, owner=None):
        container = {
            "name": "app",
            "image": spec.image.repository,
            "env": [base.container_env(e) for e in spec.env],
            "envFrom": [base.container_env_from(f) for f in spec.envFrom],
            **base.container_resources(spec),
        }
        return [{"kind": "Pod", "metadata": {"name": name, "namespace": namespace},
                 "spec": {"containers": [container]}}]

    def url_for(self, name, namespace):
        return f"http://{name}.{namespace}.svc"


# ---- interface -------------------------------------------------------------


def test_the_interface_cannot_be_instantiated():
    with pytest.raises(TypeError):
        ServingEngine()


def test_a_subclass_missing_a_method_stays_abstract():
    class Half(ServingEngine):
        def url_for(self, name, namespace):
            return ""

    with pytest.raises(TypeError):
        Half()


def test_a_minimal_engine_renders_through_the_shared_helpers():
    spec = ElpioServiceSpec(
        image="ghcr.io/acme/web:1",
        env=[{"name": "MODE", "value": "prod"}],
        envFrom=[{"configMapRef": {"name": "settings"}}],
        resources={"limits": {"memory": "256Mi"}},
    )
    engine = EchoEngine()
    (pod,) = engine.render("web", "team-a", spec)
    (container,) = pod["spec"]["containers"]
    assert container == {
        "name": "app",
        "image": "ghcr.io/acme/web",
        "env": [{"name": "MODE", "value": "prod"}],
        "envFrom": [{"configMapRef": {"name": "settings"}}],
        "resources": {"limits": {"memory": "256Mi"}},
    }
    assert engine.url_for("web", "team-a") == "http://web.team-a.svc"


# ---- selector --------------------------------------------------------------


def test_get_engine_defaults_to_knative(monkeypatch):
    monkeypatch.delenv("ELPIO_ENGINE", raising=False)
    assert isinstance(get_engine(), KnativeEngine)


def test_get_engine_reads_the_environment(monkeypatch):
    monkeypatch.setenv("ELPIO_ENGINE", "keda")
    assert isinstance(get_engine(), KedaEngine)


def test_get_engine_explicit_name_wins_and_is_case_insensitive(monkeypatch):
    monkeypatch.setenv("ELPIO_ENGINE", "keda")
    assert isinstance(get_engine("KNative"), KnativeEngine)
    assert isinstance(get_engine("KEDA"), KedaEngine)


def test_get_engine_rejects_an_unknown_name():
    with pytest.raises(ValueError, match="unknown ELPIO_ENGINE 'lambda'"):
        get_engine("lambda")


# ---- resources -------------------------------------------------------------


def test_resource_units_stringifies_and_skips_missing():
    assert base.resource_units(ResourceUnits(cpu=1, memory="128Mi")) == {
        "cpu": "1",
        "memory": "128Mi",
    }
    assert base.resource_units(ResourceUnits(cpu="500m")) == {"cpu": "500m"}
    assert base.resource_units(ResourceUnits()) == {}


def test_container_resources_absent_is_empty():
    assert base.container_resources(ElpioServiceSpec(image="i")) == {}


def test_container_resources_with_no_bounds_is_empty():
    assert base.container_resources(ElpioServiceSpec(image="i", resources={})) == {}


def test_container_resources_requests_and_limits():
    spec = ElpioServiceSpec(
        image="i",
        resources={"requests": {"cpu": "250m"}, "limits": {"cpu": 1, "memory": "1Gi"}},
    )
    assert base.container_resources(spec) == {
        "resources": {
            "requests": {"cpu": "250m"},
            "limits": {"cpu": "1", "memory": "1Gi"},
        }
    }


# ---- env -------------------------------------------------------------------


def test_container_env_literal_value():
    assert base.container_env(EnvVar(name="A", value="1")) == {"name": "A", "value": "1"}


def test_container_env_secret_key_ref():
    e = EnvVar(name="DB", valueFrom={"secretKeyRef": {"name": "db", "key": "url"}})
    assert base.container_env(e) == {
        "name": "DB",
        "valueFrom": {"secretKeyRef": {"name": "db", "key": "url"}},
    }


def test_container_env_config_map_key_ref_keeps_optional():
    e = EnvVar(
        name="FLAG",
        valueFrom={"configMapKeyRef": {"name": "flags", "key": "f", "optional": False}},
    )
    assert base.container_env(e) == {
        "name": "FLAG",
        "valueFrom": {"configMapKeyRef": {"name": "flags", "key": "f", "optional": False}},
    }


def test_container_env_from_secret_with_prefix_and_optional():
    f = EnvFromSource(secretRef={"name": "creds", "optional": True}, prefix="APP_")
    assert base.container_env_from(f) == {
        "secretRef": {"name": "creds", "optional": True},
        "prefix": "APP_",
    }


def test_container_env_from_config_map():
    f = EnvFromSource(configMapRef={"name": "settings"})
    assert base.container_env_from(f) == {"configMapRef": {"name": "settings"}}


# ---- external secrets ------------------------------------------------------


def test_external_secret_minimal_defaults_target_to_its_name():
    es = ExternalSecret(name="db", storeRef="gcp")
    out = base.external_secret(es, "team-a", {"app": "web"})
    assert out["apiVersion"] == "external-secrets.io/v1beta1"
    assert out["kind"] == "ExternalSecret"
    assert out["metadata"] == {"name": "db", "namespace": "team-a", "labels": {"app": "web"}}
    assert out["spec"]["secretStoreRef"] == {"name": "gcp", "kind": "SecretStore"}
    assert out["spec"]["target"] == {"name": "db"}
    assert out["spec"]["refreshInterval"] == es.refreshInterval
    assert "data" not in out["spec"]


def test_external_secret_with_data_and_explicit_target():
    es = ExternalSecret(
        name="db",
        storeRef="vault",
        storeKind="ClusterSecretStore",
        secretName="db-creds",
        data=[
            {"secretKey": "user", "remoteKey": "prod/db", "remoteProperty": "username"},
            {"secretKey": "token", "remoteKey": "prod/token"},
        ],
    )
    spec = base.external_secret(es, "team-a", {})["spec"]
    assert spec["secretStoreRef"] == {"name": "vault", "kind": "ClusterSecretStore"}
    assert spec["target"] == {"name": "db-creds"}
    assert spec["data"] == [
        {"secretKey": "user", "remoteRef": {"key": "prod/db", "property": "username"}},
        {"secretKey": "token", "remoteRef": {"key": "prod/token"}},
    ]
