# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-05
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Unit tests for the Kubernetes access layer, with the kubernetes
#              clients mocked out (no cluster, no kubeconfig).

import os
import stat
from types import SimpleNamespace
from unittest import mock

import pytest
from kubernetes import config as kconfig
from kubernetes.client import ApiException
from kubernetes.dynamic.exceptions import ResourceNotFoundError

from elpio import k8s


@pytest.fixture(autouse=True)
def _fresh_caches():
    """The client factories are lru-cached; each test starts and ends clean."""
    caches = (k8s.client, k8s.client_for, k8s._client_from_token)
    for fn in caches:
        fn.cache_clear()
    yield
    for fn in caches:
        fn.cache_clear()


@pytest.fixture
def fake_kube(monkeypatch):
    """Replace kube config loading and client construction with mocks."""
    cfg = mock.Mock()
    cfg.ConfigException = kconfig.ConfigException
    dyn = mock.Mock(side_effect=lambda api: ("dyn", api))
    api_client = mock.Mock(side_effect=lambda *args: ("api", args))
    monkeypatch.setattr(k8s, "config", cfg)
    monkeypatch.setattr(k8s.dynamic, "DynamicClient", dyn)
    monkeypatch.setattr(k8s.api_client, "ApiClient", api_client)
    return mock.Mock(config=cfg, dynamic=dyn, api_client=api_client)


@pytest.fixture
def home(monkeypatch, tmp_path):
    """Point ``~`` at a temp dir so the CA cache never touches the real one."""
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


# ---- client selection ------------------------------------------------------


def test_client_prefers_in_cluster_config(fake_kube):
    assert k8s.client() == ("dyn", ("api", ()))
    fake_kube.config.load_incluster_config.assert_called_once_with()
    fake_kube.config.load_kube_config.assert_not_called()


def test_client_falls_back_to_kubeconfig_outside_a_cluster(fake_kube):
    fake_kube.config.load_incluster_config.side_effect = kconfig.ConfigException("no SA")
    k8s.client()
    fake_kube.config.load_kube_config.assert_called_once_with()


def test_client_is_built_once(fake_kube):
    assert k8s.client() is k8s.client()
    assert fake_kube.dynamic.call_count == 1


def test_client_for_none_is_the_default_client(fake_kube):
    assert k8s.client_for(None) is k8s.client()
    fake_kube.config.load_kube_config.assert_not_called()


def test_client_for_named_context_loads_that_context(fake_kube):
    k8s.client_for("prod-eu")
    fake_kube.config.load_kube_config.assert_called_once_with(context="prod-eu")
    fake_kube.config.load_incluster_config.assert_not_called()


@pytest.mark.parametrize(
    "record, kind",
    [
        (None, "context"),
        ({}, "context"),
        ({"context": "dev"}, "context"),
        ({"server": "https://k"}, "context"),
        ({"token": "t"}, "context"),
        ({"server": "https://k", "token": ""}, "context"),
        ({"server": "https://k", "token": "t"}, "token"),
    ],
)
def test_connection_kind(record, kind):
    assert k8s.connection_kind(record) == kind


def test_client_for_record_without_token_uses_the_context(fake_kube):
    k8s.client_for_record({"context": "staging"})
    fake_kube.config.load_kube_config.assert_called_once_with(context="staging")


def test_client_for_record_none_uses_the_default_client(fake_kube):
    assert k8s.client_for_record(None) is k8s.client()


def test_client_for_record_with_token_connects_directly(fake_kube, monkeypatch):
    direct = mock.Mock(return_value="direct")
    monkeypatch.setattr(k8s, "_client_from_token", direct)
    out = k8s.client_for_record(
        {"server": "https://k", "token": "t", "ca": "PEM", "insecure": 1, "context": "ignored"}
    )
    assert out == "direct"
    direct.assert_called_once_with("https://k", "t", "PEM", True)
    fake_kube.config.load_kube_config.assert_not_called()


# ---- token clients and TLS -------------------------------------------------


def _cfg_of(fake_kube):
    """The kubernetes Configuration handed to ApiClient on the last call."""
    (cfg,) = fake_kube.api_client.call_args.args
    return cfg


def test_token_client_sets_bearer_auth_and_verifies_against_system_store(fake_kube):
    k8s._client_from_token("https://k", "secret-token")
    cfg = _cfg_of(fake_kube)
    assert cfg.host == "https://k"
    assert cfg.api_key == {"authorization": "secret-token"}
    assert cfg.api_key_prefix == {"authorization": "Bearer"}
    assert cfg.verify_ssl is True
    assert cfg.ssl_ca_cert is None


def test_token_client_insecure_disables_verification_and_warns(fake_kube, caplog):
    with caplog.at_level("WARNING", logger="elpio.k8s"):
        k8s._client_from_token("https://k", "t", insecure=True)
    assert _cfg_of(fake_kube).verify_ssl is False
    assert "TLS verification disabled for https://k" in caplog.text


def test_token_client_with_ca_uses_it_even_when_insecure(fake_kube, home):
    k8s._client_from_token("https://k", "t", ca_cert="PEM-A", insecure=True)
    cfg = _cfg_of(fake_kube)
    assert cfg.ssl_ca_cert == k8s._ca_cert_path("PEM-A")
    assert cfg.verify_ssl is True
    with open(cfg.ssl_ca_cert) as handle:
        assert handle.read() == "PEM-A"


# ---- CA cache --------------------------------------------------------------


def test_ca_cache_dir_is_private_and_under_home(home):
    path = k8s._ca_cache_dir()
    assert path == os.path.join(str(home), ".cache", "elpio", "ca")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o700


def test_ca_cert_path_is_deterministic_per_bundle(home):
    a = k8s._ca_cert_path("PEM-A")
    assert a == k8s._ca_cert_path("PEM-A")
    assert a != k8s._ca_cert_path("PEM-B")
    assert os.path.basename(a).startswith("elpio-ca-") and a.endswith(".crt")


def test_materialize_ca_writes_a_0600_file(home):
    path = k8s._materialize_ca("PEM-A")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    with open(path) as handle:
        assert handle.read() == "PEM-A"


def test_materialize_ca_reuses_a_matching_file(home):
    first = k8s._materialize_ca("PEM-A")
    assert k8s._materialize_ca("PEM-A") == first


def test_materialize_ca_rejects_a_tampered_file(home):
    path = k8s._materialize_ca("PEM-A")
    with open(path, "w") as handle:
        handle.write("EVIL")
    with pytest.raises(RuntimeError, match="does not match"):
        k8s._materialize_ca("PEM-A")


def test_materialize_ca_refuses_a_planted_symlink(home, tmp_path):
    # O_EXCL refuses to create through the link, and the content check then
    # rejects what the link points at: the attacker's file is never trusted.
    target = tmp_path / "attacker.crt"
    target.write_text("EVIL")
    os.symlink(target, k8s._ca_cert_path("PEM-A"))
    with pytest.raises(RuntimeError, match="does not match"):
        k8s._materialize_ca("PEM-A")
    assert target.read_text() == "EVIL"


# ---- get / apply -----------------------------------------------------------


def _dyn_with(api):
    dyn = mock.Mock()
    dyn.resources.get.return_value = api
    return dyn


def test_get_object_returns_the_object_as_a_dict():
    api = mock.Mock()
    api.get.return_value.to_dict.return_value = {"metadata": {"name": "web"}}
    dyn = _dyn_with(api)
    out = k8s.get_object("v1", "ConfigMap", "web", namespace="team-a", dyn=dyn)
    assert out == {"metadata": {"name": "web"}}
    dyn.resources.get.assert_called_once_with(api_version="v1", kind="ConfigMap")
    api.get.assert_called_once_with(name="web", namespace="team-a")


def test_get_object_returns_none_when_not_found():
    from kubernetes.dynamic.exceptions import NotFoundError

    api = mock.Mock()
    api.get.side_effect = NotFoundError(mock.Mock(status=404, reason="Not Found", data=b""))
    assert k8s.get_object("v1", "ConfigMap", "gone", namespace="team-a", dyn=_dyn_with(api)) is None


def test_get_object_lets_an_unknown_kind_through():
    # Only the object lookup is guarded; a kind the cluster does not serve
    # (CRD not installed) surfaces to the caller instead of reading as absent.
    from kubernetes.dynamic.exceptions import ResourceNotFoundError

    dyn = mock.Mock()
    dyn.resources.get.side_effect = ResourceNotFoundError("no such kind")
    with pytest.raises(ResourceNotFoundError):
        k8s.get_object("x.io/v1", "Nope", "n", dyn=dyn)


def test_read_object_tells_nothing_there_from_no_answer():
    obj = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "a", "namespace": "n"}}

    def read(error):
        def get(**_):
            raise error

        return k8s.read_object(obj, dyn=_dyn_with(SimpleNamespace(get=get)))

    assert read(ApiException(status=404)) is None
    with pytest.raises(ApiException):
        read(ApiException(status=403))


def test_read_object_of_an_unknown_kind_is_nothing():
    def get(**_):
        raise ResourceNotFoundError("no such kind")

    dyn = SimpleNamespace(resources=SimpleNamespace(get=get))
    obj = {"apiVersion": "x.io/v1", "kind": "Nope", "metadata": {"name": "a"}}
    assert k8s.read_object(obj, dyn=dyn) is None


def test_get_object_defaults_to_the_default_client(monkeypatch):
    api = mock.Mock()
    api.get.return_value.to_dict.return_value = {}
    monkeypatch.setattr(k8s, "client", lambda: _dyn_with(api))
    assert k8s.get_object("v1", "Namespace", "team-a") == {}
    api.get.assert_called_once_with(name="team-a", namespace=None)


def test_apply_object_server_side_applies_with_force():
    api = mock.Mock()
    api.patch.return_value = "applied"
    dyn = _dyn_with(api)
    obj = {
        "apiVersion": "elpio.dev/v1alpha1",
        "kind": "ElpioService",
        "metadata": {"name": "web", "namespace": "team-a"},
    }
    assert k8s.apply_object(obj, dyn=dyn) == "applied"
    dyn.resources.get.assert_called_once_with(api_version="elpio.dev/v1alpha1", kind="ElpioService")
    api.patch.assert_called_once_with(
        body=obj,
        name="web",
        namespace="team-a",
        content_type="application/apply-patch+yaml",
        field_manager="elpio",
        force=True,
    )


def test_apply_object_cluster_scoped_and_custom_field_manager(monkeypatch):
    api = mock.Mock()
    monkeypatch.setattr(k8s, "client", lambda: _dyn_with(api))
    obj = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "team-a"}}
    k8s.apply_object(obj, field_manager="elpio-tenant")
    kwargs = api.patch.call_args.kwargs
    assert kwargs["namespace"] is None
    assert kwargs["field_manager"] == "elpio-tenant"


def test_apply_object_lets_api_errors_through():
    from kubernetes.dynamic.exceptions import ConflictError

    api = mock.Mock()
    api.patch.side_effect = ConflictError(mock.Mock(status=409, reason="Conflict", data=b""))
    obj = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "c", "namespace": "n"}}
    with pytest.raises(ConflictError):
        k8s.apply_object(obj, dyn=_dyn_with(api))
