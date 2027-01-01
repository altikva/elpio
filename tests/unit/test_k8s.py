# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-05
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Unit tests for the Kubernetes access layer, with the kubernetes
#              clients mocked out (no cluster, no kubeconfig).

import json
import os
import stat
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

import pytest
import urllib3
from kubernetes import client as kclient
from kubernetes import config as kconfig
from kubernetes import dynamic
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
    dyn = mock.Mock(side_effect=lambda api, **_: ("dyn", api))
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


LIVE = {"metadata": {"name": "web", "namespace": "team-a", "uid": "uid-read"}}


def _delete(refusal=None, now=None):
    """Delete ``LIVE``: what the API was asked, when it answers ``refusal`` and then has ``now``."""
    api = mock.Mock()
    api.delete.side_effect = refusal
    api.get.side_effect = now if isinstance(now, Exception) else None
    api.get.return_value.to_dict.return_value = now
    k8s.delete_object("v1", "ConfigMap", LIVE, dyn=_dyn_with(api))
    return api.delete.call_args.kwargs


def test_delete_object_sends_the_uid_that_was_read():
    assert _delete() == {
        "name": "web",
        "namespace": "team-a",
        "body": {
            "apiVersion": "v1",
            "kind": "DeleteOptions",
            "propagationPolicy": "Background",
            "preconditions": {"uid": "uid-read"},
        },
    }


def test_delete_object_counts_what_is_gone_or_replaced_as_deleted():
    _delete(ApiException(status=404))
    _delete(ApiException(status=409), now={"metadata": {"uid": "uid-of-another"}})
    _delete(ApiException(status=409), now=ApiException(status=404))


@pytest.mark.parametrize(
    "refusal, now, told",
    [
        (403, None, 403),
        # Another conflict: the object that was read is still there.
        (409, LIVE, 409),
        # Nobody can tell whether it is gone.
        (409, ApiException(status=500), 500),
    ],
)
def test_delete_object_raises_when_the_object_may_still_be_there(refusal, now, told):
    with pytest.raises(ApiException) as failed:
        _delete(ApiException(status=refusal), now)
    assert failed.value.status == told


def test_get_object_defaults_to_the_default_client(monkeypatch):
    api = mock.Mock()
    api.get.return_value.to_dict.return_value = {}
    monkeypatch.setattr(k8s, "client", lambda: _dyn_with(api))
    assert k8s.get_object("v1", "Namespace", "team-a") == {}
    api.get.assert_called_once_with(name="team-a", namespace=None)


CONFIG_MAP = {
    "apiVersion": "v1",
    "kind": "ConfigMap",
    "metadata": {"name": "web", "namespace": "team-a"},
}


def _real_client(monkeypatch, answers):
    """The real dynamic client, down to the HTTP requests it sends."""
    sent = []
    core = {
        "kind": "APIResourceList",
        "groupVersion": "v1",
        "resources": [
            {"name": "configmaps", "kind": "ConfigMap", "namespaced": True, "verbs": ["patch"]},
            {"name": "namespaces", "kind": "Namespace", "namespaced": False, "verbs": ["patch"]},
        ],
    }
    known = {
        "/version": {"major": "1", "minor": "36"},
        "/api": {"kind": "APIVersions", "versions": ["v1"]},
        "/apis": {"kind": "APIGroupList", "groups": []},
        "/api/v1": core,
    }

    def request(self, method, url, headers=None, body=None, **kwargs):
        parts = urlsplit(url)
        if method == "GET":
            status, answer = 200, known[parts.path]
        else:
            sent.append((method, parts.path, dict(parse_qsl(parts.query)), headers))
            status, answer = answers
        return urllib3.HTTPResponse(
            body=json.dumps(answer).encode(), status=status, preload_content=True
        )

    monkeypatch.setattr(urllib3.PoolManager, "request", request)
    config = kclient.Configuration(host="http://cluster.test")
    cache = {"cache_file": str(Path(tempfile.mkdtemp()) / "discovery.json")}
    return dynamic.DynamicClient(kclient.ApiClient(config), **cache), sent


class _Cluster:
    """The real client, with a count of what it reads to know the kinds, and a clock."""

    def __init__(self, monkeypatch, tmp_path):
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
        base, _ = _real_client(monkeypatch, (200, CONFIG_MAP))
        answer = urllib3.PoolManager.request
        self.reads, self.now, self.widgets, self.down = 0, 1000.0, False, False

        def request(pool, method, url, **kwargs):
            self.reads += 1
            if self.down:
                raise ConnectionError("no answer")
            reply = answer(pool, method, url, **kwargs)
            if self.widgets and urlsplit(url).path == "/api/v1":
                known = json.loads(reply.data)
                widget = {"name": "widgets", "kind": "Widget", "namespaced": True, "verbs": ["get"]}
                known["resources"].append(widget)
                return urllib3.HTTPResponse(body=json.dumps(known).encode(), status=200)
            return reply

        monkeypatch.setattr(urllib3.PoolManager, "request", request)
        monkeypatch.setattr(k8s, "time", SimpleNamespace(monotonic=lambda: self.now))
        self.dyn = k8s._dynamic(base.client)

    def has(self, kind):
        try:
            return self.dyn.resources.get(api_version="v1", kind=kind).kind == kind
        except ResourceNotFoundError:
            return False


def test_an_absent_kind_is_not_looked_for_again_at_once(monkeypatch, tmp_path):
    cluster = _Cluster(monkeypatch, tmp_path)
    assert not cluster.has("Widget")
    before = cluster.reads
    assert not any(cluster.has("Widget") for _ in range(100))
    assert cluster.has("ConfigMap")
    assert cluster.reads == before


def test_a_kind_installed_later_is_seen(monkeypatch, tmp_path):
    cluster = _Cluster(monkeypatch, tmp_path)
    assert not cluster.has("Widget")
    cluster.widgets = True
    cluster.now += k8s.ABSENT_SECONDS - 1
    assert not cluster.has("Widget")
    cluster.now += 1
    assert cluster.has("Widget")


def test_a_kind_that_another_look_up_found_is_seen_at_once(monkeypatch, tmp_path):
    cluster = _Cluster(monkeypatch, tmp_path)
    assert not cluster.has("Widget")
    cluster.widgets = True
    assert not cluster.has("Gadget")
    assert cluster.has("Widget")


def test_a_cluster_that_does_not_answer_says_nothing_of_a_kind(monkeypatch, tmp_path):
    cluster = _Cluster(monkeypatch, tmp_path)
    assert cluster.has("ConfigMap")
    cluster.widgets = cluster.down = True
    with pytest.raises(ConnectionError):
        cluster.has("Widget")
    cluster.down = False
    assert cluster.has("Widget")


def test_a_missing_kind_does_not_disturb_the_other_handlers(monkeypatch, tmp_path):
    # Each look-up of a missing kind makes the client forget all kinds and read them again.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    old, _ = _real_client(monkeypatch, (200, CONFIG_MAP))
    answer = urllib3.PoolManager.request

    def slow(self, *args, **kwargs):
        time.sleep(0.001)
        return answer(self, *args, **kwargs)

    monkeypatch.setattr(urllib3.PoolManager, "request", slow)
    dyn, failed = k8s._dynamic(old.client), []

    def look_up(kind):
        for _ in range(15):
            try:
                dyn.resources.get(api_version="v1", kind=kind)
            except ResourceNotFoundError:
                if kind != "Gone":
                    failed.append(kind)
            except Exception as exc:
                failed.append(repr(exc))

    threads = [threading.Thread(target=look_up, args=(k,)) for k in ["Gone", "ConfigMap"] * 4]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not failed


@pytest.mark.parametrize("force", [True, False])
def test_apply_object_sends_the_force_that_was_asked(monkeypatch, force):
    # Checked in the request itself: the client drops an argument it does not know.
    dyn, sent = _real_client(monkeypatch, (200, CONFIG_MAP))
    k8s.apply_object(CONFIG_MAP, dyn=dyn, force=force)
    [(method, path, query, headers)] = sent
    assert (method, path) == ("PATCH", "/api/v1/namespaces/team-a/configmaps/web")
    assert query["force"].lower() == str(force).lower()
    assert query["fieldManager"] == "elpio"
    assert headers["Content-Type"] == "application/apply-patch+yaml"


def test_apply_object_cluster_scoped_and_custom_field_manager(monkeypatch):
    dyn, sent = _real_client(monkeypatch, (200, CONFIG_MAP))
    monkeypatch.setattr(k8s, "client", lambda: dyn)
    obj = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "team-a"}}
    k8s.apply_object(obj, field_manager="elpio-tenant")
    [(_method, path, query, _headers)] = sent
    assert path == "/api/v1/namespaces/team-a"
    assert query["fieldManager"] == "elpio-tenant"


def test_a_conflict_says_who_holds_the_fields_and_never_a_value(monkeypatch):
    causes = [
        {"message": 'conflict with "operator" using v1: s3cret', "field": ".data.a"},
        {"message": 'conflict with "kubectl-edit" using v1', "field": '.data.b[="s3c]ret"]'},
    ]
    answer = {"reason": "Conflict", "message": "s3cret", "details": {"causes": causes}}
    dyn, _sent = _real_client(monkeypatch, (409, answer))
    with pytest.raises(k8s.ApplyFailed) as failed:
        k8s.apply_object(CONFIG_MAP, dyn=dyn)
    assert str(failed.value) == (
        "ConfigMap web: Conflict on .data.a, .data.b[], held by kubectl-edit, operator"
    )


@pytest.mark.parametrize(
    "answer, reason",
    [
        ({"reason": "Forbidden", "message": "s3cret"}, "Forbidden"),
        ({"reason": "the value s3cret is refused"}, "HTTP403"),
        ("s3cret", "HTTP403"),
        ({}, "HTTP403"),
    ],
)
def test_a_refusal_gives_its_reason_and_not_its_text(monkeypatch, answer, reason):
    dyn, _sent = _real_client(monkeypatch, (403, answer))
    with pytest.raises(k8s.ApplyFailed) as failed:
        k8s.apply_object(CONFIG_MAP, dyn=dyn)
    assert str(failed.value) == f"ConfigMap web: {reason}"


def test_only_the_first_fields_of_a_refusal_are_listed():
    exc = ApiException(status=422)
    causes = [{"field": f"spec.f{n}"} for n in range(7)]
    exc.body = json.dumps({"reason": "Invalid", "details": {"causes": causes}})
    message = str(k8s.ApplyFailed(CONFIG_MAP, exc))
    assert message.endswith("Invalid on spec.f0, spec.f1, spec.f2, spec.f3, spec.f4 and 2 more")


def test_a_kind_the_cluster_does_not_have_is_a_refusal(monkeypatch):
    dyn, sent = _real_client(monkeypatch, (200, CONFIG_MAP))
    with pytest.raises(k8s.ApplyFailed, match="Widget web: KindNotInstalled"):
        k8s.apply_object({**CONFIG_MAP, "kind": "Widget"}, dyn=dyn)
    assert sent == []

