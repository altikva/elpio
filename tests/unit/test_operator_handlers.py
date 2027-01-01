# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-05
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Unit tests for the kopf handlers of the four Elpio CRDs.

"""Unit tests for the kopf handlers of the four Elpio CRDs.

kopf's decorators return the function unchanged, so each handler is called
directly. The Kubernetes dynamic client is replaced by an in-memory fake, which
keeps the real ``apply_object`` / ``get_object`` path under test, and
``kopf.event`` / ``kopf.warn`` are recorded instead of posted.
"""

import base64
import copy
import itertools
import json
import logging
from datetime import datetime, timedelta, timezone

import kopf
import pytest
from kubernetes.client import ApiException
from kubernetes.dynamic.exceptions import ResourceNotFoundError
from prometheus_client import REGISTRY
from pydantic import ValidationError

from elpio import k8s
from elpio.k8s import ApplyFailed
from elpio.models.tenant import TenantSpec
from elpio.operator import (
    autoscalers,
    common,
    function_handlers,
    handlers,
    task_handlers,
    tenant_handlers,
)
from elpio.tenant import render_tenant

LOG = logging.getLogger("test")
NOW = "2026-01-02T03:04:05Z"
EARLIER = "2025-01-01T00:00:00Z"
BODY = {"metadata": {"name": "hello"}}
META = {"uid": "uid-1", "generation": 3}

SERVICE_SPEC = {"image": "ghcr.io/acme/hello:1"}
FUNCTION_SPEC = {
    "source": {"git": {"url": "https://example.test/repo.git"}},
    "runtime": "python",
    "image": "registry.test/fn:1",
}
TASK_SPEC = {
    "broker": {"type": "redis", "address": "redis:6379"},
    "queue": "jobs",
    "handlerService": "worker",
}


class _Found:
    def __init__(self, obj):
        self.obj = obj

    def to_dict(self):
        return self.obj


class FakeCluster:
    """Stands in for the dynamic client: records applies, serves seeded objects."""

    def __init__(self):
        self.applied = []
        self.patch_calls = []
        self.reads = []
        self.objects = {}
        self.apply_error = None
        self.merged = []
        self.deleted = []
        # The same, as ``namespace/name``.
        self.places = []
        # What someone else does between the read and the deletion.
        self.before_delete = lambda: None
        # The names whose deletion alone is refused, with the error.
        self.refused = {}
        self.errors = {}
        self.resources = self

    def get(self, api_version, kind):
        return _FakeResource(self, api_version, kind)

    def seed(self, api_version, kind, name, obj):
        """An object made by the resource under test, unless it says otherwise."""
        own = {"metadata": {"ownerReferences": [{"uid": META["uid"]}]}}
        self.objects[(api_version, kind, name)] = {**own, **obj}

    def replace(self, api_version, kind, name):
        """Someone deletes the object and makes another one of that name."""
        live = self.objects[(api_version, kind, name)]
        self.objects[(api_version, kind, name)] = {**live, "metadata": {**live["metadata"], "uid": "uid-of-another"}}


class _FakeResource:
    def __init__(self, cluster, api_version, kind):
        self.cluster = cluster
        self.key = (api_version, kind)

    def get(self, name=None, namespace=None, label_selector=None, field_selector=""):
        if name is None:
            return self._list(namespace, label_selector, field_selector.partition("metadata.name=")[2])
        self.cluster.reads.append((*self.key, name, namespace))
        self._raise("get")
        try:
            return _Found(self.cluster.objects[(*self.key, name)])
        except KeyError:
            raise ApiException(status=404) from None

    def _list(self, namespace, label_selector, name):
        self._raise("list")
        key, _, value = label_selector.partition("=")
        items = [
            obj
            for (api_version, kind, _name), obj in self.cluster.objects.items()
            if (api_version, kind) == self.key
            and (not key or obj.get("metadata", {}).get("labels", {}).get(key) == value)
            and name in ("", obj.get("metadata", {}).get("name"))
            and namespace in (None, obj.get("metadata", {}).get("namespace") or namespace)
        ]
        for (_, _, known), obj in self.cluster.objects.items():
            if obj in items:
                meta = obj.setdefault("metadata", {})
                for key, value in (("uid", "uid-of-it"), ("name", known), ("namespace", namespace)):
                    meta.setdefault(key, value)
        return _Found({"items": items})

    def _raise(self, verb):
        if verb in self.cluster.errors:
            raise self.cluster.errors[verb]

    def delete(self, name, namespace, body):
        self._raise("delete")
        self.cluster.before_delete()
        if name in self.cluster.refused:
            raise self.cluster.refused[name]
        key = (*self.key, f"{namespace}/{name}")
        key = key if key in self.cluster.objects else (*self.key, name)
        if key not in self.cluster.objects:
            raise ApiException(status=404)
        meta = self.cluster.objects[key].get("metadata", {})
        assert body["propagationPolicy"] == "Background"
        if body["preconditions"]["uid"] != meta["uid"]:
            raise ApiException(status=409)
        self.cluster.deleted.append(name)
        self.cluster.places.append(f"{namespace}/{name}")
        if meta.get("finalizers"):
            # Accepted, and still there.
            meta["deletionTimestamp"] = NOW
        else:
            del self.cluster.objects[key]

    def patch(self, body, **kwargs):
        if kwargs.get("content_type") == "application/merge-patch+json":
            self._raise("merge")
            self.cluster.merged.append((kwargs["name"], body))
            return
        raise AssertionError(f"unexpected patch: {kwargs}")

    def server_side_apply(self, body, **kwargs):
        if self.cluster.apply_error:
            raise self.cluster.apply_error
        assert self.key == (body["apiVersion"], body["kind"])
        if kwargs.get("dry_run"):
            return
        self.cluster.applied.append(body)
        self.cluster.patch_calls.append(kwargs)


class FakeEngine:
    replaceable = ()

    def __init__(self, name="knative", error=None):
        self.name = name
        self.error = error
        self.calls = []

    def render(self, name, namespace, spec, owner=None):
        self.calls.append((name, namespace, spec, owner))
        if self.error:
            raise self.error
        return [
            {
                "apiVersion": "v1",
                "kind": "ConfigMap",
                "metadata": {"name": name, "namespace": namespace, "ownerReferences": [owner]},
            }
        ]

    def url_for(self, name, namespace, spec):
        return f"http://{name}.{namespace}.test"

    def domain_refs(self, spec):
        return []


@pytest.fixture
def cluster(monkeypatch):
    fake = FakeCluster()
    monkeypatch.setattr(k8s, "client", lambda: fake)
    return fake


@pytest.fixture
def events(monkeypatch):
    recorded = []
    monkeypatch.setattr(kopf, "event", lambda body, **kw: recorded.append(kw))
    monkeypatch.setattr(kopf, "warn", lambda body, **kw: recorded.append({"type": "Warning", **kw}))
    return recorded


@pytest.fixture(autouse=True)
def frozen_now(monkeypatch):
    for module in (common, handlers, function_handlers, task_handlers, tenant_handlers):
        monkeypatch.setattr(module, "now_rfc3339", lambda: NOW)


def _use_engine(monkeypatch, engine):
    monkeypatch.setattr(handlers, "get_engine", lambda: engine)
    return engine


def _conditions(patch):
    return {c["type"]: c for c in patch.status["conditions"]}


def _owner(kind, name="hello"):
    return {
        "apiVersion": "elpio.io/v1alpha1",
        "kind": kind,
        "name": name,
        "uid": "uid-1",
        "controller": True,
        "blockOwnerDeletion": True,
    }


def _ready_child(status="True"):
    return {"status": {"conditions": [{"type": "Ready", "status": status}]}}


def _reconciles(result):
    labels = {"kind": "ElpioService", "result": result}
    return REGISTRY.get_sample_value("elpio_reconcile_total", labels) or 0.0


# -- ElpioService -------------------------------------------------------------


def _reconcile_service(patch, status=None, spec=SERVICE_SPEC):
    return handlers.reconcile(
        spec=spec,
        meta=META,
        name="hello",
        namespace="demo",
        patch=patch,
        logger=LOG,
        status=status or {},
        body=BODY,
    )


def _settle_service(patch, status, spec=SERVICE_SPEC):
    handlers.settle_service(
        spec=spec,
        status=status,
        name="hello",
        namespace="demo",
        patch=patch,
        logger=LOG,
        body=BODY,
    )


def test_service_reconcile_applies_rendered_objects_and_writes_status(
    monkeypatch, cluster, events
):
    engine = _use_engine(monkeypatch, FakeEngine())
    cluster.seed("serving.knative.dev/v1", "Service", "hello", _ready_child())
    patch = kopf.Patch()
    before = _reconciles("success")

    result = _reconcile_service(patch)

    (name, namespace, parsed, owner), = engine.calls
    assert (name, namespace, str(parsed.image)) == ("hello", "demo", SERVICE_SPEC["image"])
    assert owner == _owner("ElpioService")
    assert [o["kind"] for o in cluster.applied] == ["ConfigMap"]
    assert cluster.applied[0]["metadata"]["ownerReferences"] == [owner]
    assert cluster.patch_calls == [
        {
            "name": "hello",
            "namespace": "demo",
            "field_manager": "elpio",
            "force_conflicts": True,
        }
    ]
    assert patch.status["engine"] == "knative"
    assert patch.status["url"] == "http://hello.demo.test"
    assert patch.status["observedGeneration"] == 3
    assert patch.status["ready"] is True
    assert _conditions(patch)["Ready"] == {
        "type": "Ready",
        "status": "True",
        "reason": "Reconciled",
        "message": "served by the knative engine",
        "lastTransitionTime": NOW,
    }
    assert result == {"engine": "knative", "objects": 1, "ready": True}
    assert [e["reason"] for e in events] == ["Reconciled"]
    assert _reconciles("success") == before + 1


def test_service_reconcile_is_progressing_while_child_is_missing(monkeypatch, cluster, events):
    _use_engine(monkeypatch, FakeEngine())
    patch = kopf.Patch()

    result = _reconcile_service(patch)

    assert result["ready"] is False
    assert patch.status["ready"] is False
    assert _conditions(patch)["Ready"]["status"] == "False"
    assert _conditions(patch)["Ready"]["reason"] == "Progressing"


def test_service_reconcile_with_real_knative_engine(monkeypatch, cluster, events):
    monkeypatch.delenv("ELPIO_ENGINE", raising=False)
    patch = kopf.Patch()

    _reconcile_service(patch)

    (service,) = cluster.applied
    assert (service["apiVersion"], service["kind"]) == ("serving.knative.dev/v1", "Service")
    assert service["metadata"]["ownerReferences"] == [_owner("ElpioService")]
    assert service["spec"]["template"]["spec"]["containers"][0]["image"] == SERVICE_SPEC["image"]
    assert patch.status["engine"] == "knative"


@pytest.mark.parametrize(
    "engine_name, metric, api_version, kind",
    [
        ("knative", "concurrency", "serving.knative.dev/v1", "Service"),
        ("keda", "concurrency", "keda.sh/v1alpha1", "ScaledObject"),
        ("keda", "rps", "keda.sh/v1alpha1", "ScaledObject"),
        ("keda", "cpu", "keda.sh/v1alpha1", "ScaledObject"),
    ],
)
def test_service_readiness_reads_the_engine_primary_child(
    monkeypatch, cluster, events, engine_name, metric, api_version, kind
):
    _use_engine(monkeypatch, FakeEngine(engine_name))
    cluster.seed(api_version, kind, "hello", _ready_child())
    spec = {**SERVICE_SPEC, "scaling": {"metric": metric}}

    result = _reconcile_service(kopf.Patch(), spec=spec)

    assert (api_version, kind, "hello", "demo") in cluster.reads
    assert result["ready"] is True


@pytest.mark.parametrize("failing", ["render", "apply"])
def test_service_reconcile_error_is_counted_warned_and_reraised(
    monkeypatch, cluster, events, failing
):
    boom = RuntimeError("boom")
    _use_engine(monkeypatch, FakeEngine(error=boom if failing == "render" else None))
    if failing == "apply":
        cluster.apply_error = boom
    patch = kopf.Patch()
    errors, successes = _reconciles("error"), _reconciles("success")

    with pytest.raises(kopf.TemporaryError, match="^unexpected RuntimeError$"):
        _reconcile_service(patch)

    assert not patch.status
    assert events == [
        {"type": "Warning", "reason": "ReconcileFailed", "message": "reconcile failed: RuntimeError"}
    ]
    assert _reconciles("error") == errors + 1
    assert _reconciles("success") == successes


def test_service_reconcile_rejects_an_invalid_spec(cluster, events):
    patch = kopf.Patch()

    with pytest.raises(kopf.TemporaryError, match="^unexpected ValidationError on image$"):
        _reconcile_service(patch, spec={})

    assert not cluster.applied
    assert not patch.status
    assert [e["reason"] for e in events] == ["ReconcileFailed"]


@pytest.mark.parametrize(
    "child_status, previous, event_type, reason",
    [("True", False, "Normal", "Ready"), ("False", True, "Warning", "Progressing")],
)
def test_service_settle_writes_status_when_readiness_flips(
    monkeypatch, cluster, events, child_status, previous, event_type, reason
):
    _use_engine(monkeypatch, FakeEngine())
    cluster.seed("serving.knative.dev/v1", "Service", "hello", _ready_child(child_status))
    patch = kopf.Patch()

    _settle_service(patch, {"ready": previous})

    assert patch.status["ready"] is (child_status == "True")
    assert _conditions(patch)["Ready"]["status"] == child_status
    assert [(e["type"], e["reason"]) for e in events] == [(event_type, reason)]
    assert not cluster.applied


def test_service_settle_is_silent_when_readiness_is_unchanged(monkeypatch, cluster, events):
    _use_engine(monkeypatch, FakeEngine())
    patch = kopf.Patch()

    _settle_service(patch, {"ready": False, "url": "http://hello.demo.test"})

    assert not patch.status
    assert not events


HOST = "api.example.com"
MAPPING = ("serving.knative.dev/v1beta1", "DomainMapping", HOST)
CERTIFICATE = ("cert-manager.io/v1", "Certificate", HOST)
DOMAIN_SPEC = {**SERVICE_SPEC, "ingress": {"host": HOST, "tls": True}}
INSIDE = "http://hello.demo.svc.cluster.local"


def _ready(status, reason="", message=""):
    cond = {"type": "Ready", "status": status, "reason": reason, "message": message}
    return {"status": {"conditions": [cond]}}


CLAIMED = _ready("False", "DomainAlreadyClaimed", "the domain is claimed")
ISSUING = _ready("False", "DoesNotExist", "no secret yet")


@pytest.mark.parametrize(
    "mapping, certificate, status, reason, message",
    [
        (_ready("True"), _ready("True"), "True", "Ready", f"{HOST} is served"),
        (
            CLAIMED,
            _ready("True"),
            "False",
            "DomainAlreadyClaimed",
            f"DomainMapping {HOST}: the domain is claimed",
        ),
        (
            _ready("Unknown", "Uninitialized", "waiting"),
            ISSUING,
            "False",
            "DoesNotExist",
            f"DomainMapping {HOST}: waiting; Certificate {HOST}: no secret yet",
        ),
        (
            CLAIMED,
            ISSUING,
            "False",
            "DomainAlreadyClaimed",
            f"DomainMapping {HOST}: the domain is claimed; Certificate {HOST}: no secret yet",
        ),
        (
            {},
            {},
            "False",
            "Progressing",
            f"DomainMapping {HOST}: not ready yet; Certificate {HOST}: not ready yet",
        ),
    ],
)
def test_service_shows_the_state_of_its_domain(
    monkeypatch, cluster, events, mapping, certificate, status, reason, message
):
    monkeypatch.delenv("ELPIO_ENGINE", raising=False)
    cluster.seed("serving.knative.dev/v1", "Service", "hello", _ready_child())
    cluster.seed(*MAPPING, mapping)
    cluster.seed(*CERTIFICATE, certificate)
    patch = kopf.Patch()

    _reconcile_service(patch, spec=DOMAIN_SPEC)

    shown = _conditions(patch)
    assert shown["Ready"]["status"] == "True"
    assert patch.status["ready"] is True
    assert shown["DomainReady"] == {
        "type": "DomainReady",
        "status": status,
        "reason": reason,
        "message": message,
        "lastTransitionTime": NOW,
    }


def test_service_domain_without_tls_does_not_look_for_a_certificate(monkeypatch, cluster, events):
    monkeypatch.delenv("ELPIO_ENGINE", raising=False)
    cluster.seed(*MAPPING, _ready("True"))
    patch = kopf.Patch()

    _reconcile_service(patch, spec={**SERVICE_SPEC, "ingress": {"host": HOST}})

    assert _conditions(patch)["DomainReady"]["status"] == "True"
    assert "Certificate" not in {read[1] for read in cluster.reads}


IMAGE = "ghcr.io/acme/hello:1"


def _pods(cluster, *pods, total=None, updated=None, available=0, seen=1):
    """The Deployment of the service, and its pods as ``(image, waiting reason)``."""
    total = len(pods) if total is None else total
    container = {"name": "hello", "image": IMAGE}
    deployment = {
        "metadata": {"generation": 1, "ownerReferences": [{"uid": META["uid"]}]},
        "spec": {"template": {"spec": {"containers": [container]}}},
        "status": {
            "observedGeneration": seen,
            "replicas": total,
            "updatedReplicas": total if updated is None else updated,
            "availableReplicas": available,
        },
    }
    cluster.seed("apps/v1", "Deployment", "hello", deployment)
    for key in [key for key in cluster.objects if key[1] == "Pod"]:
        del cluster.objects[key]
    for number, (image, reason) in enumerate(pods):
        state = {"waiting": {"reason": reason}} if reason else {"running": {}}
        pod = {
            "metadata": {"labels": {"elpio.io/service": "hello"}},
            "spec": {"containers": [{"image": image}]},
            "status": {"containerStatuses": [{"state": state}]},
        }
        cluster.seed("v1", "Pod", f"hello-{number}", pod)


@pytest.fixture
def on_keda(monkeypatch, cluster, events):
    """Run the timer or the reconciliation, and keep the status as the cluster would."""
    monkeypatch.setenv("ELPIO_ENGINE", "keda")
    cluster.seed("keda.sh/v1alpha1", "ScaledObject", "hello", _ready_child())
    status = {}

    def run(handler=_settle_service):
        patch = kopf.Patch()
        handler(patch, status)
        status.update(patch.status)
        ready = next(c for c in status["conditions"] if c["type"] == "Ready")
        assert status["ready"] is (ready["status"] == "True")
        return ready["status"], ready["reason"], ready["message"]

    run.status = status
    return run


def test_keda_service_that_never_started_says_so_then_is_proved(on_keda, cluster):
    _pods(cluster)
    ready, reason, message = on_keda(_reconcile_service)
    assert (ready, reason) == ("True", "NotStarted")
    assert "no pod has started since the last change" in message

    _pods(cluster, (IMAGE, "ContainerCreating"))
    assert on_keda()[:2] == ("True", "NotStarted")
    _pods(cluster, (IMAGE, ""), available=1)
    assert on_keda()[:2] == ("True", "Reconciled")

    # Asleep, then the operator starts again: what was seen still holds.
    _pods(cluster)
    assert on_keda()[:2] == ("True", "Reconciled")
    assert on_keda(_reconcile_service)[:2] == ("True", "Reconciled")
    # On its way up again.
    _pods(cluster, (IMAGE, "ContainerCreating"))
    assert on_keda()[:2] == ("True", "Reconciled")


@pytest.mark.parametrize("why", ["ErrImagePull", "CrashLoopBackOff", "CreateContainerConfigError"])
def test_keda_service_whose_pod_does_not_start_is_not_ready(on_keda, cluster, events, why):
    _pods(cluster)
    on_keda(_reconcile_service)
    events.clear()

    _pods(cluster, (IMAGE, why))
    ready, reason, message = on_keda()
    assert (ready, reason) == ("False", "PodCannotStart")
    assert message == f"its pod does not start: {why}, image {IMAGE}"
    assert [(e["type"], e["reason"], e["message"]) for e in events] == [("Warning", "PodCannotStart", message)]

    # Kubernetes goes from one reason to another between two attempts, then KEDA gives up.
    for pods in ([(IMAGE, "ImagePullBackOff")], [(IMAGE, "")], []):
        _pods(cluster, *pods)
        assert on_keda() == (ready, reason, message)
    assert len(events) == 1


def test_keda_service_is_ready_again_once_a_pod_starts(on_keda, cluster):
    _pods(cluster, (IMAGE, "ErrImagePull"))
    assert on_keda(_reconcile_service)[0] == "False"
    _pods(cluster, (IMAGE, ""), available=1)
    assert on_keda()[:2] == ("True", "Reconciled")


def test_keda_service_forgets_a_failure_when_its_spec_changes(on_keda, cluster):
    _pods(cluster, (IMAGE, "ErrImagePull"))
    assert on_keda(_reconcile_service)[0] == "False"

    on_keda.status["observedGeneration"] = META["generation"] - 1
    # The controller of the Deployment has not seen the new version yet: its pods are those of before.
    _pods(cluster, (IMAGE, "ErrImagePull"), seen=0)
    assert on_keda(_reconcile_service)[:2] == ("True", "NotStarted")


def test_keda_service_says_when_only_the_version_before_answers(on_keda, cluster):
    _pods(cluster, ("ghcr.io/acme/hello:0", ""), (IMAGE, "ErrImagePull"), updated=1, available=1)
    ready, reason, message = on_keda(_reconcile_service)
    assert (ready, reason) == ("False", "PodCannotStart")
    assert message.endswith(f"image {IMAGE}. The version before still answers")


def test_keda_service_is_not_blamed_for_the_pods_of_the_version_before(on_keda, cluster):
    _pods(cluster, ("ghcr.io/acme/hello:0", "ErrImagePull"), (IMAGE, "ContainerCreating"), updated=1)
    assert on_keda(_reconcile_service)[:2] == ("True", "NotStarted")


def test_keda_service_with_a_pod_that_runs_is_ready_whatever_another_does(on_keda, cluster):
    _pods(cluster, (IMAGE, ""), (IMAGE, "CrashLoopBackOff"), available=1)
    assert on_keda(_reconcile_service)[:2] == ("True", "Reconciled")


def _slow_pod(cluster, *, started=None, scheduled=True, not_ready=0.0):
    """One pod that is not ready. The times are in minutes before now."""

    def ago(minutes):
        return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")

    _pods(cluster, (IMAGE, ""))
    status = {"conditions": [{"type": "Ready", "status": "False", "lastTransitionTime": ago(not_ready)}]}
    if scheduled is not True:
        unscheduled = {"type": "PodScheduled", "status": "False", "lastTransitionTime": ago(scheduled)}
        status["conditions"].append({**unscheduled, "message": "0/3 nodes are available: node-a is full"})
    if started is not None:
        status["containerStatuses"] = [{"state": {"running": {"startedAt": ago(started)}}}]
    pod = {
        "metadata": {"labels": {"elpio.io/service": "hello"}},
        "spec": {"containers": [{"image": IMAGE}]},
        "status": status,
    }
    cluster.seed("v1", "Pod", "hello-0", pod)


@pytest.mark.parametrize(
    "pod, why",
    [
        (
            {"scheduled": 4, "not_ready": 4},
            "its pod does not start: no node has taken it for more than 3 minutes",
        ),
        (
            {"started": 4, "not_ready": 5},
            "its pod is not ready: it has been running for more than 3 minutes, "
            "and its readiness probe does not pass",
        ),
    ],
)
def test_keda_service_whose_pod_waits_too_long_is_not_ready(on_keda, cluster, pod, why):
    _slow_pod(cluster, **pod)
    assert on_keda() == ("False", "PodCannotStart", f"{why}, image {IMAGE}")

    _pods(cluster, (IMAGE, ""), available=1)
    assert on_keda()[:2] == ("True", "Reconciled")


@pytest.mark.parametrize(
    "pod",
    [
        {"scheduled": 2, "not_ready": 2},
        {"started": 2, "not_ready": 2},
        # The pull of the image took ten minutes, and the container has just started.
        {"started": 1, "not_ready": 11},
        # It ran for an hour, and its probe has just failed.
        {"started": 60, "not_ready": 1},
        # The image is still being pulled.
        {"not_ready": 11},
    ],
)
def test_keda_service_gives_its_pod_the_time_to_start(on_keda, cluster, pod):
    _slow_pod(cluster, **pod)
    assert on_keda()[:2] == ("True", "NotStarted")


def test_keda_service_without_the_right_to_read_pods_is_as_before(on_keda, cluster):
    _pods(cluster, (IMAGE, "ErrImagePull"))
    cluster.errors["list"] = ApiException(status=403)
    assert on_keda()[:2] == ("True", "NotStarted")
    cluster.errors["list"] = ApiException(status=500)
    with pytest.raises(Exception):
        on_keda()


@pytest.mark.parametrize("engine_name", ["knative", "keda"])
def test_service_without_a_domain_object_has_no_domain_condition(
    monkeypatch, cluster, events, engine_name
):
    monkeypatch.setenv("ELPIO_ENGINE", engine_name)
    spec = SERVICE_SPEC if engine_name == "knative" else {**SERVICE_SPEC, "ingress": {"host": HOST}}
    old = {"type": "DomainReady", "status": "True", "lastTransitionTime": EARLIER}
    patch = kopf.Patch()

    _reconcile_service(patch, status={"conditions": [old]}, spec=spec)

    assert set(_conditions(patch)) == {"Ready", "SpecApplied"}


def test_keda_service_says_that_its_domain_is_not_in_https(monkeypatch, cluster, events):
    monkeypatch.setenv("ELPIO_ENGINE", "keda")
    patch = kopf.Patch()

    _reconcile_service(patch, spec=DOMAIN_SPEC)

    shown = _conditions(patch)["DomainReady"]
    assert (shown["status"], shown["reason"]) == ("False", "TlsNotSupported")
    assert HOST in shown["message"] and "keda" in shown["message"]


def test_keda_service_settle_tells_once_that_the_domain_is_not_in_https(monkeypatch, cluster, events):
    # A service of an earlier version has no condition: the timer adds it, without a change of the spec.
    monkeypatch.setenv("ELPIO_ENGINE", "keda")
    first = kopf.Patch()
    _settle_service(first, {"ready": False}, spec=DOMAIN_SPEC)
    assert _conditions(first)["DomainReady"]["reason"] == "TlsNotSupported"
    assert _conditions(first)["Ready"]["reason"] == "Progressing"
    assert "ready" not in first.status
    assert [(e["type"], e["reason"]) for e in events] == [("Warning", "DomainNotReady")]

    status = {"ready": False, "url": first.status["url"], "conditions": first.status["conditions"]}
    second = kopf.Patch()
    _settle_service(second, status, spec=DOMAIN_SPEC)
    assert not second.status
    assert len(events) == 1

    third = kopf.Patch()
    _settle_service(third, status, spec={**SERVICE_SPEC, "ingress": {"host": HOST}})
    assert set(_conditions(third)) == {"Ready"}
    assert len(events) == 1


def test_keda_service_that_runs_stays_ready_when_its_domain_is_not_in_https(monkeypatch, cluster, events):
    monkeypatch.setenv("ELPIO_ENGINE", "keda")
    monkeypatch.setattr(handlers, "_serves", lambda child: True)
    ready = {"type": "Ready", "status": "True", "reason": "Reconciled", "lastTransitionTime": EARLIER}
    monkeypatch.setattr(handlers, "start_condition", lambda *_: {k: ready[k] for k in ("type", "status", "reason")})
    patch = kopf.Patch()

    _settle_service(patch, {"ready": True, "conditions": [ready]}, spec=DOMAIN_SPEC)

    shown = _conditions(patch)
    assert shown["DomainReady"]["reason"] == "TlsNotSupported"
    assert (shown["Ready"]["status"], shown["Ready"]["lastTransitionTime"]) == ("True", EARLIER)
    assert "ready" not in patch.status
    assert [e["reason"] for e in events] == ["DomainNotReady"]


@pytest.mark.parametrize(
    "engine_name, ingress, mapping, certificate, metric, url",
    [
        ("knative", {}, None, None, "concurrency", INSIDE),
        ("knative", {"host": HOST}, "True", None, "concurrency", f"http://{HOST}"),
        ("knative", {"host": HOST}, "False", None, "concurrency", INSIDE),
        ("knative", {"host": HOST, "tls": True}, "True", "True", "concurrency", f"https://{HOST}"),
        # Never in HTTPS before the certificate is there.
        ("knative", {"host": HOST, "tls": True}, "True", "False", "concurrency", INSIDE),
        # Only the interceptor wakes the service up, and no URL alone can name it to the interceptor.
        ("keda", {}, None, None, "concurrency", None),
        ("keda", {}, None, None, "rps", None),
        ("keda", {"host": HOST}, None, None, "concurrency", f"http://{HOST}"),
        ("keda", {"host": HOST, "tls": True}, None, None, "concurrency", f"http://{HOST}"),
        # On cpu the service does not sleep, and the interceptor has no route to it.
        ("keda", {"host": HOST}, None, None, "cpu", f"{INSIDE}:8080"),
    ],
)
def test_service_shows_an_address_that_answers(
    monkeypatch, cluster, events, engine_name, ingress, mapping, certificate, metric, url
):
    monkeypatch.setenv("ELPIO_ENGINE", engine_name)
    if mapping:
        cluster.seed(*MAPPING, _ready(mapping))
    if certificate:
        cluster.seed(*CERTIFICATE, _ready(certificate))
    spec = {**SERVICE_SPEC, "ingress": ingress, "scaling": {"metric": metric}}
    patch = kopf.Patch()
    _reconcile_service(patch, spec=spec)
    assert patch.status["url"] == url

    # The timer corrects what an earlier version wrote, with nothing else to say.
    status = {**patch.status, "url": "http://wrong.example.com"}
    later = kopf.Patch()
    _settle_service(later, status, spec=spec)
    assert later.status == {"url": url}
    again = kopf.Patch()
    _settle_service(again, {**status, "url": url}, spec=spec)
    assert not again.status


def _settled_domain(monkeypatch, cluster, status=None):
    """Settle a ready service with a domain, from the status of the last time."""
    monkeypatch.delenv("ELPIO_ENGINE", raising=False)
    cluster.seed("serving.knative.dev/v1", "Service", "hello", _ready_child())
    patch = kopf.Patch()
    _settle_service(patch, status or {"ready": True}, spec=DOMAIN_SPEC)
    return patch


def test_service_settle_follows_the_domain_of_a_ready_service(monkeypatch, cluster, events):
    cluster.seed(*MAPPING, CLAIMED)
    cluster.seed(*CERTIFICATE, _ready("True"))
    first = _settled_domain(monkeypatch, cluster)
    assert _conditions(first)["DomainReady"]["reason"] == "DomainAlreadyClaimed"
    assert [(e["type"], e["reason"]) for e in events] == [("Warning", "DomainNotReady")]

    # Its domain does not answer: the address inside the cluster does.
    assert first.status["url"] == INSIDE
    status = {"ready": True, "url": INSIDE, "conditions": first.status["conditions"]}
    assert not _settled_domain(monkeypatch, cluster, status).status
    assert len(events) == 1

    # Another reason is shown, without an event for each step.
    cluster.seed(*MAPPING, _ready("Unknown", "Uninitialized", "waiting"))
    second = _settled_domain(monkeypatch, cluster, status)
    assert _conditions(second)["DomainReady"]["reason"] == "Uninitialized"
    assert "ready" not in second.status
    assert len(events) == 1

    cluster.seed(*MAPPING, _ready("True"))
    status = {"ready": True, "url": INSIDE, "conditions": second.status["conditions"]}
    last = _settled_domain(monkeypatch, cluster, status)
    assert last.status["url"] == f"https://{HOST}"
    assert _conditions(last)["DomainReady"]["status"] == "True"
    assert _conditions(last)["Ready"]["status"] == "True"
    assert [(e["type"], e["reason"]) for e in events[1:]] == [("Normal", "DomainReady")]


def _left(uid=META["uid"], **meta):
    labels = {"elpio.io/service": "hello"}
    return {"metadata": {"labels": labels, "ownerReferences": [{"uid": uid}], **meta}}


def _seed_left(cluster, api_version, kind, name, **kwargs):
    cluster.seed(api_version, kind, name, _left(name=name, **kwargs))


@pytest.mark.parametrize(
    "ingress, deleted",
    [
        ({"host": HOST, "tls": True}, ["old.example.com", "old.example.com"]),
        ({"host": HOST}, ["old.example.com", HOST, "old.example.com"]),
        ({}, [HOST, "old.example.com", HOST, "old.example.com"]),
    ],
)
def test_service_reconcile_removes_the_domain_of_an_earlier_spec(
    monkeypatch, cluster, events, ingress, deleted
):
    monkeypatch.delenv("ELPIO_ENGINE", raising=False)
    for api_version, kind, _ in (MAPPING, CERTIFICATE):
        for name in (HOST, "old.example.com"):
            _seed_left(cluster, api_version, kind, name)

    _reconcile_service(kopf.Patch(), spec={**SERVICE_SPEC, "ingress": ingress})

    assert sorted(cluster.deleted) == sorted(deleted)


HTTP = ("http.keda.sh/v1alpha1", "HTTPScaledObject", "hello")
SCALED = ("keda.sh/v1alpha1", "ScaledObject", "hello")
ROUTE = ("http.keda.sh/v1beta1", "InterceptorRoute", "hello")
SCALED_CRD = (
    "apiextensions.k8s.io/v1", "CustomResourceDefinition", "scaledobjects.keda.sh"
)
SCALER = "keda-add-ons-http-external-scaler.keda:9090"
CPU_SPEC = {
    **SERVICE_SPEC, "scaling": {"metric": "cpu"}, "resources": {"requests": {"cpu": "50m"}}
}


def _keda_crd(*behaviors):
    """The definition of ScaledObject, with what a fallback can do in this KEDA."""
    fallback = {"behavior": {"enum": list(behaviors)}} if behaviors else {"replicas": {}}
    spec = {"properties": {"fallback": {"properties": fallback}}}
    schema = {"openAPIV3Schema": {"properties": {"spec": spec}}}
    return {"spec": {"versions": [{"name": "v1alpha1", "schema": schema}]}}


def _on_route(metric, target=100, scaler=SCALER):
    return {"scalerAddress": scaler, "interceptorRoute": "hello",
            "elpioMetric": metric, "elpioTarget": str(target)}


def _merge(into, patch):
    for key, value in patch.items():
        if isinstance(value, dict):
            _merge(into.setdefault(key, {}), value)
        else:
            into[key] = value


class _Stop(BaseException):
    """The operator is stopped: nothing in it can catch that."""


class _Keda:
    """KEDA and its HTTP add-on, which act each time the operator sleeps.

    ``check`` runs after every write: the service always has an autoscaler that works.
    """

    def __init__(self, monkeypatch, cluster):
        self.cluster, self.now, self.drops = cluster, 0.0, []
        self.kind_removed = False
        self.steps, self.stop_after, self.stuck, self.metric = [], None, False, "rps"
        monkeypatch.setenv("ELPIO_ENGINE", "keda")
        monkeypatch.delenv("ELPIO_KEDA_HTTP_SCALER", raising=False)
        monkeypatch.setattr(autoscalers.time, "monotonic", lambda: self.now)
        monkeypatch.setattr(autoscalers.time, "sleep", self.sleep)
        for verb in ("patch", "server_side_apply", "delete"):
            monkeypatch.setattr(_FakeResource, verb, self._call(verb))

    def seed_old_service(self):
        """What Elpio 0.2.0 and the HTTP add-on made for a request metric."""
        http = _left(name="hello", namespace="demo", uid=META["uid"])
        http["metadata"].update(uid="uid-http")
        http["metadata"]["labels"]["app.kubernetes.io/managed-by"] = "elpio"
        self.cluster.objects[HTTP] = http
        self.cluster.objects[SCALED_CRD] = _keda_crd("static", "scalingModifiers")
        self.act()
        assert self.trigger == {"scalerAddress": SCALER, "httpScaledObject": "hello"}

    def _call(self, verb):
        keda = self

        def call(resource, body=None, name=None, **kwargs):
            if kwargs.get("dry_run"):
                return
            objects, kind = keda.cluster.objects, resource.key[1]
            key = (*resource.key, name)
            if verb == "delete":
                keda.finalize(key)
            elif verb == "patch":
                _merge(objects[key], json.loads(json.dumps(body)))
            else:
                live = objects.setdefault(key, {})
                _merge(live, json.loads(json.dumps(body)))
                live["metadata"].setdefault("uid", f"uid-{kind}")
            keda.check()
            keda.step(f"{verb} {kind}")

        return call

    def step(self, what):
        self.steps.append(what)
        if what == self.stop_after:
            self.stop_after = None
            raise _Stop

    def check(self):
        """The trigger of the ScaledObject always asks for an object that is there."""
        if SCALED in self.cluster.objects:
            asked = self.trigger
            if "interceptorRoute" in asked:
                assert ROUTE in self.cluster.objects
            if "httpScaledObject" in asked and not self.kind_removed:
                assert HTTP in self.cluster.objects

    def finalize(self, key):
        live = self.cluster.objects.pop(key)
        if key == SCALED:
            self.drops.append(live)

    def sleep(self, seconds):
        self.now += seconds
        if not self.stuck:
            self.act()

    def act(self):
        objects = self.cluster.objects
        http, scaled = objects.get(HTTP), objects.get(SCALED)
        if not http:
            # The garbage collector: what the add-on still held goes with its object.
            if any(ref["kind"] == HTTP[1] for ref in self.owners):
                self.finalize(SCALED)
        elif http["metadata"].get("annotations", {}).get(autoscalers.ORPHAN) == "true":
            if scaled:
                scaled["metadata"]["ownerReferences"] = [
                    ref for ref in self.owners if ref["kind"] != HTTP[1]
                ]
        else:
            owner = {"apiVersion": HTTP[0], "kind": HTTP[1], "name": "hello",
                     "uid": http["metadata"]["uid"], "controller": True}
            meta = {"name": "hello", "namespace": "demo", "ownerReferences": [owner],
                    "labels": http["metadata"]["labels"]}
            trigger = {"scalerAddress": SCALER, "httpScaledObject": "hello"}
            _merge(objects.setdefault(SCALED, {}), {"metadata": meta, "spec": {
                "advanced": {"restoreToOriginalReplicaCount": True},
                "scaleTargetRef": {"name": "hello", "kind": "Deployment"},
                "triggers": [{"type": "external-push", "metadata": trigger}],
            }})

    def scale_on(self, metric, status=None):
        patch = kopf.Patch()
        spec = {**CPU_SPEC, "scaling": {"metric": metric}}
        _reconcile_service(patch, status=status or {}, spec=spec)
        self.act()
        return patch

    @property
    def owners(self):
        scaled = self.cluster.objects.get(SCALED) or {"metadata": {}}
        return scaled["metadata"].get("ownerReferences", [])

    @property
    def trigger(self):
        [trigger] = self.cluster.objects[SCALED]["spec"]["triggers"]
        return trigger["metadata"]


@pytest.fixture
def keda(monkeypatch, cluster, events):
    made = _Keda(monkeypatch, cluster)
    made.seed_old_service()
    return made


def _is_on(keda, metric):
    """One autoscaler, ours, on this metric, and nothing left of the other one."""
    objects = keda.cluster.objects
    assert HTTP not in objects
    assert [ref["kind"] for ref in keda.owners] == ["ElpioService"]
    assert objects[SCALED]["spec"]["advanced"] == {"restoreToOriginalReplicaCount": False}
    if metric == "cpu":
        assert keda.trigger == {"value": "100"}
        assert ROUTE not in objects
    else:
        assert keda.trigger == _on_route(metric)
        assert ROUTE in objects
    assert not keda.drops


@pytest.mark.parametrize("metric", ["rps", "cpu"])
def test_service_takes_over_the_autoscaler_of_the_add_on(keda, metric):
    patch = keda.scale_on(metric)
    _is_on(keda, metric)
    assert _conditions(patch)["SpecApplied"]["status"] == "True"
    assert keda.steps[:2] == ["patch HTTPScaledObject", "patch ScaledObject"]
    assert keda.steps[-1] == "delete HTTPScaledObject"


def test_a_change_of_metric_keeps_the_same_autoscaler(keda):
    keda.scale_on("rps")
    for metric in ("cpu", "rps"):
        keda.steps.clear()
        keda.scale_on(metric)
        _is_on(keda, metric)
        assert not [step for step in keda.steps if step.startswith("patch")]


@pytest.mark.parametrize("then", ["cpu", "rps"])
@pytest.mark.parametrize(
    "metric, stop",
    [
        *itertools.product(
            ["cpu", "rps"],
            [
                "patch HTTPScaledObject",
                "patch ScaledObject",
                "server_side_apply Deployment",
                "server_side_apply ScaledObject",
                "delete HTTPScaledObject",
            ],
        ),
        ("rps", "server_side_apply InterceptorRoute"),
    ],
)
@pytest.mark.parametrize("acted", [True, False])
def test_a_take_over_goes_on_after_a_stop(keda, stop, metric, then, acted):
    keda.stop_after = stop
    with pytest.raises(_Stop):
        keda.scale_on(metric)
    if acted:
        keda.act()
    keda.scale_on(then)
    _is_on(keda, then)


def test_nothing_is_applied_while_the_add_on_holds_the_autoscaler(keda, events):
    events.clear()
    keda.stuck, status = True, {}
    for _ in range(2):
        with pytest.raises(kopf.TemporaryError) as failed:
            keda.scale_on("rps", status)
        assert failed.value.delay == 10
        status = {"conditions": [
            {"type": "SpecApplied", "status": "False", "message": str(failed.value)}
        ]}
    assert "still scales the service" in str(failed.value)
    assert {HTTP, SCALED, SCALED_CRD} == set(keda.cluster.objects)
    assert set(keda.steps) == {"patch HTTPScaledObject"}
    assert [e["reason"] for e in events] == ["AutoscalerLeaving"]

    keda.stuck = False
    keda.scale_on("rps")
    _is_on(keda, "rps")


def _nothing_touched(keda):
    assert {HTTP, SCALED, SCALED_CRD} == set(keda.cluster.objects)
    assert not keda.steps
    assert "annotations" not in keda.cluster.objects[HTTP]["metadata"]


def test_an_autoscaler_of_another_target_is_not_taken_over(keda):
    target = {"name": "other", "kind": "Deployment"}
    keda.cluster.objects[SCALED]["spec"]["scaleTargetRef"] = target
    with pytest.raises(kopf.TemporaryError, match="ScaledObject hello already exists"):
        keda.scale_on("cpu")
    _nothing_touched(keda)


def test_a_scaler_at_another_address_is_told_before_anything_is_touched(monkeypatch, keda):
    keda.trigger["scalerAddress"] = "scaler.other:9090"
    patch = kopf.Patch()
    with pytest.raises(kopf.TemporaryError):
        _reconcile_service(patch, spec={**CPU_SPEC, "scaling": {"metric": "rps"}})
    shown = _conditions(patch)["SpecApplied"]
    assert shown["reason"] == "ScalerAddress"
    assert "set ELPIO_KEDA_HTTP_SCALER to scaler.other:9090" in shown["message"]
    _nothing_touched(keda)

    # The cpu metric does not use it.
    before = copy.deepcopy(keda.cluster.objects)
    keda.scale_on("cpu")
    _is_on(keda, "cpu")
    keda.cluster.objects = before

    monkeypatch.setenv("ELPIO_KEDA_HTTP_SCALER", "scaler.other:9090")
    keda.scale_on("rps")
    assert keda.trigger == _on_route("rps", scaler="scaler.other:9090")


@pytest.mark.parametrize(
    "behaviors", [(), ("static", "currentReplicas")], ids=["before 2.17", "2.17 to 2.19"]
)
def test_a_keda_that_cannot_wake_on_a_route_is_told_before_anything_is_touched(keda, behaviors):
    objects = keda.cluster.objects
    objects[SCALED_CRD] = _keda_crd(*behaviors)
    objects[SCALED]["status"] = {
        **_ready_child()["status"], "externalMetricNames": ["s0-http-demo_002Fhello"]
    }
    patch, spec = kopf.Patch(), {**CPU_SPEC, "scaling": {"metric": "rps"}}
    with pytest.raises(kopf.TemporaryError):
        _reconcile_service(patch, spec=spec)
    shown = _conditions(patch)["SpecApplied"]
    assert shown["reason"] == "KedaVersion"
    assert "KEDA has to be 2.20 or later" in shown["message"]
    _nothing_touched(keda)
    # What runs still wakes up, and is shown so.
    _settle_service(patch, {"ready": False}, spec=spec)
    assert patch.status["ready"] is True

    # The cpu metric works with it.
    before = copy.deepcopy(objects)
    keda.scale_on("cpu")
    _is_on(keda, "cpu")
    # So a new service gets no object that would not work.
    keda.cluster.objects = {SCALED_CRD: before[SCALED_CRD]}
    with pytest.raises(kopf.TemporaryError):
        keda.scale_on("rps")
    assert set(keda.cluster.objects) == {SCALED_CRD}

    keda.cluster.objects = {**before, SCALED_CRD: _keda_crd("static", "scalingModifiers")}
    keda.scale_on("rps")
    _is_on(keda, "rps")


@pytest.mark.parametrize(
    "metric, names, ready",
    [
        ("rps", None, False),
        ("rps", [], False),
        # Of the previous autoscaler, and of the previous metric.
        ("rps", ["s0-http-demo_002Fhello"], False),
        ("rps", ["s0-http_hello_concurrency"], False),
        ("rps", ["s0-http_hello_rate"], True),
        ("concurrency", ["s0-http_hello_rate"], False),
        ("concurrency", ["s0-http_hello_concurrency"], True),
        ("cpu", None, True),
    ],
)
def test_a_service_is_ready_once_keda_measures_its_requests(keda, metric, names, ready):
    keda.scale_on(metric)
    status = _ready_child()["status"]
    keda.cluster.objects[SCALED]["status"] = {**status, "externalMetricNames": names}
    spec = {**CPU_SPEC, "scaling": {"metric": metric}}
    patch = kopf.Patch()
    _settle_service(patch, {"ready": not ready}, spec=spec)
    assert patch.status["ready"] is ready
    assert _reconcile_service(kopf.Patch(), spec=spec)["ready"] is ready


def test_a_new_metric_or_target_changes_the_autoscaler(keda):
    # KEDA does not see a change of the route alone.
    seen = []
    for metric, target in (("rps", 100), ("rps", 50), ("concurrency", 50)):
        spec = {**CPU_SPEC, "scaling": {"metric": metric, "target": target}}
        _reconcile_service(kopf.Patch(), spec=spec)
        seen.append(copy.deepcopy(keda.trigger))
    assert seen == [_on_route("rps"), _on_route("rps", 50), _on_route("concurrency", 50)]


@pytest.mark.parametrize(
    "refusal, told",
    [
        (ResourceNotFoundError("InterceptorRoute"), "HTTP add-on has to be 0.14 or later"),
        (ApiException(status=403), "apply its chart or its manifests"),
    ],
)
def test_an_old_add_on_or_a_missing_right_is_told_before_anything_is_touched(
    monkeypatch, keda, refusal, told
):
    apply = _FakeResource.server_side_apply

    def refuse_it(self, body, **kwargs):
        if body["kind"] == "InterceptorRoute":
            raise refusal
        return apply(self, body, **kwargs)

    monkeypatch.setattr(_FakeResource, "server_side_apply", refuse_it)
    patch = kopf.Patch()
    with pytest.raises(kopf.TemporaryError):
        _reconcile_service(patch, spec={**CPU_SPEC, "scaling": {"metric": "rps"}})
    assert told in _conditions(patch)["SpecApplied"]["message"]
    _nothing_touched(keda)


def test_a_route_of_someone_else_is_told_before_anything_is_touched(keda):
    keda.cluster.objects[ROUTE] = {"metadata": {"name": "hello"}}
    with pytest.raises(kopf.TemporaryError, match="InterceptorRoute hello already exists"):
        keda.scale_on("rps")
    del keda.cluster.objects[ROUTE]
    _nothing_touched(keda)


@pytest.mark.parametrize("known_at_start", [True, False])
@pytest.mark.parametrize("left", [True, False])
def test_an_add_on_without_the_previous_kind_is_no_error(monkeypatch, keda, known_at_start, left):
    # Version 1.0 removes the kind. Its ScaledObject can stay, with an owner that is gone.
    keda.kind_removed = True
    del keda.cluster.objects[HTTP]
    if not left:
        del keda.cluster.objects[SCALED]
    get = _FakeResource.get

    def removed(self, name=None, **kwargs):
        if self.key == HTTP[:2]:
            raise ApiException(status=404) if known_at_start else ResourceNotFoundError("gone")
        return get(self, name=name, **kwargs)

    monkeypatch.setattr(_FakeResource, "get", removed)
    for metric in ("rps", "cpu", "rps"):
        keda.scale_on(metric)
        _is_on(keda, metric)


def test_a_restored_service_removes_the_previous_object(keda):
    # A backup gives the objects back with the uid that their owner had.
    keda.cluster.objects[HTTP]["metadata"]["ownerReferences"] = [{"uid": "uid-before"}]
    keda.scale_on("rps")
    _is_on(keda, "rps")


def test_a_refused_metric_says_that_the_previous_one_goes_on(monkeypatch, keda):
    keda.scale_on("rps")
    apply = _FakeResource.server_side_apply

    def refuse_it(self, body, **kwargs):
        if body["kind"] == "ScaledObject":
            raise ApiException(status=403)
        return apply(self, body, **kwargs)

    monkeypatch.setattr(_FakeResource, "server_side_apply", refuse_it)
    with pytest.raises(kopf.TemporaryError, match="still follows the previous metric"):
        keda.scale_on("cpu")
    assert ROUTE in keda.cluster.objects


def _seed_http_autoscaler(cluster, uid):
    """The object of a request metric, and the one that the HTTP add-on makes from it."""
    http = _left(name="hello", uid=uid)
    http["metadata"]["uid"] = "uid-http"
    cluster.objects[HTTP] = http
    owner = {"apiVersion": HTTP[0], "kind": HTTP[1], "name": "hello", "uid": "uid-http",
             "controller": True}
    labels = {"app.kubernetes.io/managed-by": "elpio", "elpio.io/service": "hello"}
    cluster.objects[SCALED] = {"metadata": {
        "name": "hello", "namespace": "demo", "labels": labels, "ownerReferences": [owner]
    }}


def test_service_does_not_touch_the_http_autoscaler_of_someone_else(monkeypatch, cluster, events):
    monkeypatch.setenv("ELPIO_ENGINE", "keda")
    _seed_http_autoscaler(cluster, uid="uid-2")
    with pytest.raises(kopf.TemporaryError, match="ScaledObject hello already exists"):
        _reconcile_service(kopf.Patch(), spec=CPU_SPEC)
    assert not cluster.deleted
    assert not cluster.applied


@pytest.mark.parametrize(
    "resources, told",
    [
        ({}, True),
        ({"requests": {"memory": "1Mi"}}, True),
        ({"requests": {"cpu": "50m"}}, False),
        ({"limits": {"cpu": "50m"}}, False),
    ],
)
def test_service_whose_autoscaler_is_refused_says_it_has_none(
    monkeypatch, cluster, events, resources, told
):
    monkeypatch.setenv("ELPIO_ENGINE", "keda")
    apply = _FakeResource.server_side_apply

    def refuse_it(self, body, **kwargs):
        if body["kind"] == "ScaledObject":
            raise ApiException(status=403)
        return apply(self, body, **kwargs)

    monkeypatch.setattr(_FakeResource, "server_side_apply", refuse_it)
    patch = kopf.Patch()
    with pytest.raises(kopf.TemporaryError):
        _reconcile_service(patch, spec={**CPU_SPEC, "resources": resources})
    message = _conditions(patch)["SpecApplied"]["message"]
    assert "The service has no autoscaler" in message
    assert ("needs resources.requests.cpu" in message) is told


def test_service_does_not_say_it_has_no_autoscaler_without_knowing(monkeypatch, cluster, events):
    monkeypatch.setenv("ELPIO_ENGINE", "keda")
    cluster.objects[SCALED] = _left(name="hello")
    get = _FakeResource.get

    def refuse_to_read_it(self, name=None, **kwargs):
        if name and self.key[1] == "ScaledObject":
            raise ApiException(status=403)
        return get(self, name=name, **kwargs)

    monkeypatch.setattr(_FakeResource, "get", refuse_to_read_it)
    patch = kopf.Patch()
    with pytest.raises(kopf.TemporaryError):
        _reconcile_service(patch, spec=CPU_SPEC)
    message = _conditions(patch)["SpecApplied"]["message"]
    assert message.startswith("ScaledObject hello: HTTP403. ")
    assert "no autoscaler" not in message
    assert not cluster.deleted


def test_service_reconcile_leaves_what_it_does_not_own(monkeypatch, cluster, events):
    monkeypatch.delenv("ELPIO_ENGINE", raising=False)
    _seed_left(cluster, *MAPPING[:2], "other.example.com", uid="uid-2")
    _seed_left(cluster, *MAPPING[:2], "going.example.com", deletionTimestamp=NOW)

    _reconcile_service(kopf.Patch())

    assert not cluster.deleted


def _left_certificate(cluster, name="old.example.com", secret="hello-tls", **kwargs):
    left = {**_left(name=name, **kwargs), "spec": {"secretName": secret}}
    cluster.seed(*CERTIFICATE[:2], name, left)


def _steps(monkeypatch, fail_on=None):
    """The applies and deletions, in order; the apply of ``fail_on`` is refused once."""
    steps, refused = [], []

    def spy(verb, call):
        def run(self, *args, **kwargs):
            name = kwargs["body"]["metadata"]["name"] if verb == "apply" else kwargs["name"]
            step = (verb, self.key[1], name)
            steps.append(step)
            if step == fail_on and not refused:
                refused.append(step)
                raise ApiException(status=500)
            return call(self, *args, **kwargs)

        return run

    apply = spy("apply", _FakeResource.server_side_apply)
    monkeypatch.setattr(_FakeResource, "server_side_apply", apply)
    monkeypatch.setattr(_FakeResource, "delete", spy("delete", _FakeResource.delete))
    return steps


def test_service_new_certificate_waits_for_the_old_one_to_leave_its_secret(
    monkeypatch, cluster, events
):
    monkeypatch.delenv("ELPIO_ENGINE", raising=False)
    _left_certificate(cluster)
    _seed_left(cluster, *MAPPING[:2], "old.example.com")
    steps = _steps(monkeypatch)

    _reconcile_service(kopf.Patch(), spec=DOMAIN_SPEC)

    assert steps == [
        ("apply", "Service", "hello"),
        ("apply", "DomainMapping", HOST),
        ("delete", "Certificate", "old.example.com"),
        ("apply", "Certificate", HOST),
        ("delete", "DomainMapping", "old.example.com"),
    ]


def test_service_certificate_of_another_secret_leaves_after_the_new_one(
    monkeypatch, cluster, events
):
    monkeypatch.delenv("ELPIO_ENGINE", raising=False)
    _left_certificate(cluster, secret="other-tls")
    steps = _steps(monkeypatch)

    _reconcile_service(kopf.Patch(), spec=DOMAIN_SPEC)

    assert steps[-2:] == [
        ("apply", "Certificate", HOST),
        ("delete", "Certificate", "old.example.com"),
    ]


def test_service_new_certificate_refused_is_applied_on_the_next_try(monkeypatch, cluster, events):
    monkeypatch.delenv("ELPIO_ENGINE", raising=False)
    _left_certificate(cluster)
    new = ("apply", "Certificate", HOST)
    steps = _steps(monkeypatch, fail_on=new)

    with pytest.raises(kopf.TemporaryError):
        _reconcile_service(kopf.Patch(), spec=DOMAIN_SPEC)
    _reconcile_service(kopf.Patch(), spec=DOMAIN_SPEC)

    assert steps.count(new) == 2
    assert [obj["kind"] for obj in cluster.applied].count("Certificate") == 1
    assert cluster.deleted == ["old.example.com"]


def test_service_same_domain_keeps_its_certificate(monkeypatch, cluster, events):
    monkeypatch.delenv("ELPIO_ENGINE", raising=False)
    _left_certificate(cluster, name=HOST)
    _seed_left(cluster, *MAPPING)

    _reconcile_service(kopf.Patch(), spec=DOMAIN_SPEC)

    assert not cluster.deleted


def test_service_names_the_certificate_of_someone_else_on_its_secret(monkeypatch, cluster, events):
    monkeypatch.delenv("ELPIO_ENGINE", raising=False)
    # The label of the service does not make it one of its objects.
    _left_certificate(cluster, name="theirs", uid="uid-2")
    _left_certificate(cluster, name="elsewhere", secret="other-tls", uid="uid-2")
    cluster.seed(*MAPPING, _ready("True"))
    own = {**ISSUING, "spec": {"secretName": "hello-tls"}}
    cluster.seed(*CERTIFICATE, own)
    patch = kopf.Patch()

    _reconcile_service(patch, spec=DOMAIN_SPEC)

    shown = _conditions(patch)["DomainReady"]
    assert not cluster.deleted
    assert (shown["status"], shown["reason"]) == ("False", "SecretInUse")
    assert shown["message"].startswith(f"Certificate {HOST}: the Certificate theirs, which")
    assert "Secret hello-tls" in shown["message"]

    del cluster.objects[(*CERTIFICATE[:2], "theirs")]
    settled = _settled_domain(monkeypatch, cluster, {"ready": True, **patch.status})
    assert _conditions(settled)["DomainReady"]["reason"] == "DoesNotExist"


COMPANY = {"name": "company-ca", "kind": "ClusterIssuer", "group": "cert-manager.io"}
ISSUER = ("cert-manager.io/v1", "ClusterIssuer", "company-ca")
REFUSED = {"type": "Issuing", "status": "False", "reason": "Failed", "message": "the authority said no"}


@pytest.mark.parametrize(
    "issuer, issuing, reason, message",
    [
        (None, None, "IssuerNotFound", "the ClusterIssuer company-ca does not exist"),
        (_ready("False", "ErrGetKeyPair", "no key"), None, "IssuerNotReady", "company-ca is not ready: ErrGetKeyPair"),
        ({}, None, "IssuerNotReady", "company-ca is not ready: no status yet"),
        (_ready("True"), REFUSED, "Failed", "the authority said no"),
        (_ready("True"), {**REFUSED, "reason": "Issued"}, "DoesNotExist", "no secret yet"),
        (_ready("True"), None, "DoesNotExist", "no secret yet"),
    ],
)
def test_service_says_why_its_certificate_is_not_issued(
    monkeypatch, cluster, events, issuer, issuing, reason, message
):
    cluster.seed(*MAPPING, _ready("True"))
    conditions = ISSUING["status"]["conditions"] + ([issuing] if issuing else [])
    own = {"spec": {"secretName": "hello-tls", "issuerRef": COMPANY}, "status": {"conditions": conditions}}
    cluster.seed(*CERTIFICATE, own)
    if issuer is not None:
        cluster.seed(*ISSUER, issuer)

    patch = _settled_domain(monkeypatch, cluster)

    shown = _conditions(patch)["DomainReady"]
    assert (shown["status"], shown["reason"]) == ("False", reason)
    assert message in shown["message"]
    # The service itself still answers.
    assert _conditions(patch)["Ready"]["status"] == "True"

    # The domain comes back by itself.
    cluster.seed(*CERTIFICATE, {**own, **_ready("True")})
    settled = _settled_domain(monkeypatch, cluster, {"ready": True, **patch.status})
    assert _conditions(settled)["DomainReady"]["status"] == "True"


def test_service_does_not_show_the_message_of_the_issuer(monkeypatch, cluster, events):
    cluster.seed(*MAPPING, _ready("True"))
    cluster.seed(*CERTIFICATE, {**ISSUING, "spec": {"issuerRef": COMPANY}})
    cluster.seed(*ISSUER, _ready("False", "ErrGetKeyPair", 'secrets "platform-key" not found'))

    patch = _settled_domain(monkeypatch, cluster)

    message = _conditions(patch)["DomainReady"]["message"]
    assert "ErrGetKeyPair, see kubectl describe clusterissuer company-ca" in message
    assert "platform-key" not in f"{patch.status} {events}"


def test_service_with_a_role_that_does_not_read_the_issuers(monkeypatch, cluster, events):
    cluster.seed(*MAPPING, _ready("True"))
    cluster.seed(*CERTIFICATE, {**ISSUING, "spec": {"issuerRef": COMPANY}})
    read = handlers.read_object

    def refused(obj):
        if obj["kind"] == "ClusterIssuer":
            raise ApiException(status=403)
        return read(obj)

    monkeypatch.setattr(handlers, "read_object", refused)

    patch = _settled_domain(monkeypatch, cluster)

    assert _conditions(patch)["DomainReady"]["reason"] == "DoesNotExist"


def test_service_reconcile_without_the_optional_kinds(monkeypatch, cluster, events):
    monkeypatch.delenv("ELPIO_ENGINE", raising=False)
    cluster.errors["list"] = ResourceNotFoundError("no such kind")
    patch = kopf.Patch()

    _reconcile_service(patch)

    assert patch.status["engine"] == "knative"


def test_service_delete_only_logs(cluster, caplog):
    with caplog.at_level(logging.INFO, logger="test"):
        handlers.on_delete(name="hello", namespace="demo", logger=LOG)

    assert "deleting ElpioService demo/hello" in caplog.text
    assert not cluster.applied
    assert not cluster.reads


@pytest.mark.parametrize("started", [True, False])
def test_startup_logs_only_when_the_exporter_starts(monkeypatch, caplog, started):
    monkeypatch.setattr(handlers.metrics, "start_metrics_server", lambda: started)

    with caplog.at_level(logging.INFO, logger="test"):
        handlers.start_observability(logger=LOG)

    assert ("exporter started" in caplog.text) is started


# -- ElpioFunction ------------------------------------------------------------


def _reconcile_function(patch, spec=FUNCTION_SPEC, status=None, meta=META):
    return function_handlers.reconcile_function(
        spec=spec,
        meta=meta,
        name="hello",
        namespace="demo",
        patch=patch,
        logger=LOG,
        status=status or {},
        body=BODY,
    )


def _settle_function(patch, status, meta=META):
    function_handlers.settle_function(
        spec=FUNCTION_SPEC,
        status=status,
        meta=meta,
        name="hello",
        namespace="demo",
        patch=patch,
        logger=LOG,
        body=BODY,
    )


def _seed_build(cluster, succeeded, name="hello-build-3", digest=None):
    status = {"conditions": [{"type": "Succeeded", "status": succeeded}]}
    if digest:
        status["results"] = [{"name": "IMAGE_DIGEST", "value": digest}]
    cluster.seed("tekton.dev/v1", "PipelineRun", name, {"status": status})


def _built(**status):
    """Status as reconcile leaves it for the current generation."""
    return {"observedGeneration": 3, "build": "hello-build-3", **status}


def _generation(number):
    return {**META, "generation": number}


def _applied_names(cluster, kind="PipelineRun"):
    return [o["metadata"]["name"] for o in cluster.applied if o["kind"] == kind]


def test_function_reconcile_starts_the_build(cluster, events):
    patch = kopf.Patch()

    result = _reconcile_function(patch)

    (run,) = cluster.applied
    assert (run["apiVersion"], run["kind"]) == ("tekton.dev/v1", "PipelineRun")
    assert run["metadata"]["name"] == "hello-build-3"
    assert run["metadata"]["namespace"] == "demo"
    assert run["metadata"]["ownerReferences"] == [_owner("ElpioFunction")]
    assert {"name": "APP_IMAGE", "value": "registry.test/fn:1"} in run["spec"]["params"]
    assert patch.status["image"] == "registry.test/fn:1"
    assert patch.status["build"] == "hello-build-3"
    assert patch.status["phase"] == "Building"
    assert patch.status["observedGeneration"] == 3
    assert patch.status["serviceApplied"] is False
    assert patch.status["ready"] is False
    assert patch.status["failedBuild"] is None
    conditions = _conditions(patch)
    assert set(conditions) == {"Ready", "BuildReady", "SpecApplied"}
    assert {c["status"] for c in conditions.values()} == {"False"}
    assert {c["reason"] for c in conditions.values()} == {"Building"}
    assert [e["reason"] for e in events] == ["BuildStarted"]
    assert result == {"image": "registry.test/fn:1", "phase": "Building"}


@pytest.mark.parametrize("spec, error", [({}, ValidationError), (FUNCTION_SPEC, RuntimeError)])
def test_function_reconcile_error_leaves_status_unwritten(cluster, events, spec, error):
    cluster.apply_error = RuntimeError("boom")
    patch = kopf.Patch()

    with pytest.raises(kopf.TemporaryError, match=error.__name__):
        _reconcile_function(patch, spec=spec)

    assert not patch.status
    assert not events


def test_function_settle_publishes_the_service_after_a_successful_build(cluster, events):
    _seed_build(cluster, "True")
    patch = kopf.Patch()

    _settle_function(patch, _built())

    (service,) = cluster.applied
    assert (service["apiVersion"], service["kind"]) == ("elpio.io/v1alpha1", "ElpioService")
    assert service["metadata"]["ownerReferences"] == [_owner("ElpioFunction")]
    assert service["spec"]["image"] == {"repository": "registry.test/fn", "tag": "1"}
    assert patch.status["serviceApplied"] is True
    assert patch.status["publishedGeneration"] == 3
    assert patch.status["serviceName"] == "hello"
    assert patch.status["phase"] == "Ready"
    assert patch.status["ready"] is True
    assert {c["status"] for c in _conditions(patch).values()} == {"True"}
    assert [e["reason"] for e in events] == ["Reconciled"]


def test_function_update_with_the_same_tag_publishes_another_image(cluster, events):
    digests = {n: "sha256:" + str(n) * 64 for n in (3, 4)}
    for number, digest in digests.items():
        build = f"hello-build-{number}"
        _seed_build(cluster, "True", name=build, digest=digest)
        status = {"observedGeneration": number, "build": build}
        _settle_function(kopf.Patch(), status, meta=_generation(number))

    images = [o["spec"]["image"]["repository"] for o in cluster.applied]
    assert images == [f"registry.test/fn@{digests[3]}", f"registry.test/fn@{digests[4]}"]


def test_function_settle_publishes_the_tag_without_a_digest(cluster, events, caplog):
    # A pipeline installed by an earlier version reports no result.
    _seed_build(cluster, "True")
    patch = kopf.Patch()

    with caplog.at_level(logging.WARNING):
        _settle_function(patch, _built())

    (service,) = cluster.applied
    assert service["spec"]["image"] == {"repository": "registry.test/fn", "tag": "1"}
    assert patch.status["phase"] == "Ready"
    assert "reported no image digest" in caplog.text


def test_function_settle_shows_a_failed_publish_and_recovers(cluster, events):
    _seed_build(cluster, "True")
    cluster.apply_error = ApiException(status=500, reason="Internal Server Error")
    cluster.apply_error.body = '{"message": "s3cret", "reason": "InternalError"}'
    status = _built(phase="Building")
    for _ in range(2):
        patch = kopf.Patch()
        _settle_function(patch, status)
        status = {**status, **patch.status}

    assert status["phase"] == "PublishFailed"
    assert status["ready"] is False
    assert "publishedGeneration" not in status
    ready = _conditions(patch)["Ready"]
    assert (ready["status"], ready["reason"]) == ("False", "PublishFailed")
    assert ready["message"].endswith("was not published: ElpioService hello: InternalError")
    assert _conditions(patch)["SpecApplied"]["status"] == "False"
    assert _conditions(patch)["BuildReady"]["status"] == "True"
    assert [e["reason"] for e in events] == ["PublishFailed"]

    cluster.apply_error = None
    patch = kopf.Patch()
    _settle_function(patch, status)
    assert (patch.status["phase"], patch.status["publishedGeneration"]) == ("Ready", 3)


def test_function_settle_reports_a_failed_build(cluster, events):
    _seed_build(cluster, "False")
    patch = kopf.Patch()

    _settle_function(patch, _built())

    assert patch.status["phase"] == "BuildFailed"
    assert patch.status["ready"] is False
    assert _conditions(patch)["BuildReady"]["reason"] == "BuildFailed"
    assert events == [
        {"type": "Warning", "reason": "BuildFailed", "message": "build pipeline failed"}
    ]
    assert not cluster.applied


@pytest.mark.parametrize("succeeded", [None, "Unknown"])
def test_function_settle_waits_while_the_build_is_pending_or_running(cluster, events, succeeded):
    if succeeded:
        _seed_build(cluster, succeeded)
    patch = kopf.Patch()
    previous = {"type": "Ready", "status": "False", "lastTransitionTime": EARLIER}

    _settle_function(patch, _built(conditions=[previous]))

    assert patch.status["phase"] == "Building"
    assert _conditions(patch)["Ready"]["lastTransitionTime"] == EARLIER
    assert not cluster.applied
    assert not events


def test_function_settle_does_nothing_once_the_service_is_applied(cluster, events):
    patch = kopf.Patch()

    _settle_function(patch, _built(serviceApplied=True))

    assert not cluster.reads
    assert not cluster.applied
    assert not patch.status


@pytest.mark.parametrize(
    "status, run",
    [
        (_built(serviceApplied=True, phase="Ready"), None),
        (_built(serviceApplied=False, phase="Building"), "Unknown"),
        (_built(serviceApplied=False, phase="BuildFailed"), "False"),
        # Written before builds were numbered.
        ({"observedGeneration": 3, "build": "hello-build", "serviceApplied": True,
          "phase": "Ready"}, None),
        ({"observedGeneration": 3, "build": "hello-build", "phase": "Building"}, "Unknown"),
        ({"observedGeneration": 3, "build": "hello-build", "phase": "BuildFailed"}, "False"),
    ],
)
def test_function_reconcile_leaves_an_unchanged_generation_alone(cluster, events, status, run):
    if run:
        _seed_build(cluster, run, name=status["build"])
    patch = kopf.Patch()

    result = _reconcile_function(patch, status=status)

    assert result is None
    assert not cluster.applied
    if status.get("serviceApplied"):
        assert _conditions(patch)["SpecApplied"]["status"] == "True"
    else:
        assert not patch.status
    assert not events


@pytest.mark.parametrize(
    "status",
    [
        # The spec changed while the operator was down.
        {"observedGeneration": 2, "build": "hello-build-2", "serviceApplied": True,
         "phase": "Ready"},
        {"observedGeneration": 2, "build": "hello-build-2", "phase": "Building"},
        {"observedGeneration": 2, "build": "hello-build", "phase": "BuildFailed"},
        # Published, then sent back to Building by an earlier version.
        {"observedGeneration": 3, "build": "hello-build", "serviceApplied": True,
         "phase": "Building"},
        # The run of an unfinished build is gone.
        _built(serviceApplied=False, phase="Building"),
    ],
)
def test_function_reconcile_builds_when_the_status_cannot_settle(cluster, events, status):
    patch = kopf.Patch()

    _reconcile_function(patch, status=status)

    assert _applied_names(cluster) == ["hello-build-3"]
    assert patch.status["build"] == "hello-build-3"
    assert patch.status["serviceApplied"] is False
    assert patch.status["observedGeneration"] == 3


def test_function_update_publishes_only_after_its_own_build(cluster, events):
    status = {}

    def step(handler, meta):
        patch = kopf.Patch()
        handler(patch, status=status, meta=meta)
        status.update(patch.status)

    def reconcile(meta):
        step(_reconcile_function, meta)

    def settle(meta):
        step(_settle_function, meta)

    reconcile(_generation(1))
    _seed_build(cluster, "True", name="hello-build-1")
    settle(_generation(1))
    assert status["phase"] == "Ready"

    reconcile(_generation(2))
    settle(_generation(2))
    assert status["phase"] == "Building"
    assert status["serviceApplied"] is False

    # A second update lands while build 2 runs; its success must not publish 3.
    reconcile(_generation(3))
    _seed_build(cluster, "True", name="hello-build-2")
    settle(_generation(3))
    assert status["phase"] == "Building"
    assert _applied_names(cluster, "ElpioService") == ["hello"]

    _seed_build(cluster, "True", name="hello-build-3")
    settle(_generation(3))
    assert status["phase"] == "Ready"
    assert _applied_names(cluster, "ElpioService") == ["hello", "hello"]
    assert _applied_names(cluster) == ["hello-build-1", "hello-build-2", "hello-build-3"]


@pytest.mark.parametrize("status", [{}, _built(serviceApplied=False, phase="Building")])
def test_function_settle_waits_for_reconcile_to_see_the_generation(cluster, events, status):
    _seed_build(cluster, "True")
    patch = kopf.Patch()

    _settle_function(patch, status, meta=_generation(4))

    assert not cluster.reads
    assert not cluster.applied
    assert not patch.status


@pytest.mark.parametrize("succeeded, phase", [("True", "Ready"), ("Unknown", "Building")])
def test_function_settle_ignores_a_publish_of_an_older_generation(
    cluster, events, succeeded, phase
):
    # What a tick started before the update leaves behind once reconcile ran.
    stale = _built(serviceApplied=True, publishedGeneration=2, phase="Ready", ready=True)
    _seed_build(cluster, succeeded)
    patch = kopf.Patch()

    _settle_function(patch, stale)

    assert patch.status["phase"] == phase
    assert patch.status["ready"] is (phase == "Ready")
    assert _applied_names(cluster, "ElpioService") == (["hello"] if phase == "Ready" else [])


def test_function_settle_reads_the_build_recorded_by_an_earlier_version(cluster, events):
    _seed_build(cluster, "True", name="hello-build")
    patch = kopf.Patch()

    _settle_function(patch, {"observedGeneration": 3, "build": "hello-build"})

    assert _applied_names(cluster, "ElpioService") == ["hello"]
    assert patch.status["phase"] == "Ready"


def _seed_run(cluster, name, succeeded="True", uid="uid-1", function="hello", spec=None):
    run = {
        "metadata": {
            "name": name,
            "labels": {"elpio.io/function": function},
            "ownerReferences": [{"uid": uid}],
        },
        "spec": spec or {},
    }
    if succeeded:
        run["status"] = {"conditions": [{"type": "Succeeded", "status": succeeded}]}
    cluster.seed("tekton.dev/v1", "PipelineRun", name, run)


def test_function_reconcile_deletes_old_runs_and_keeps_the_newest(cluster, events):
    for name in ("hello-build", "hello-build-1", "hello-build-2", "hello-build-9"):
        _seed_run(cluster, name)
    _seed_run(cluster, "hello-build-10", succeeded="False")

    _reconcile_function(kopf.Patch(), meta=_generation(11))

    # Ordered by number, not by name; the run of an earlier version is oldest.
    assert sorted(cluster.deleted) == ["hello-build", "hello-build-1", "hello-build-2"]
    assert not cluster.merged


def test_function_reconcile_keeps_an_earlier_version_run_within_the_limit(cluster, events):
    _seed_run(cluster, "hello-build")
    _seed_run(cluster, "hello-build-2")

    _reconcile_function(kopf.Patch())

    assert not cluster.deleted


@pytest.mark.parametrize("succeeded", [None, "Unknown"])
def test_function_reconcile_cancels_a_superseded_build(cluster, events, succeeded):
    _seed_run(cluster, "hello-build-2", succeeded=succeeded)

    _reconcile_function(kopf.Patch())

    assert cluster.merged == [
        (
            "hello-build-2",
            {
                "metadata": {"annotations": {"elpio.io/superseded": "true"}},
                "spec": {"status": "Cancelled"},
            },
        )
    ]
    assert not cluster.deleted


def test_function_reconcile_does_not_cancel_a_run_twice(cluster, events):
    _seed_run(cluster, "hello-build-2", succeeded="Unknown", spec={"status": "Cancelled"})

    _reconcile_function(kopf.Patch())

    assert not cluster.merged


def test_function_reconcile_leaves_runs_it_does_not_own(cluster, events):
    for number in (1, 2, 3, 4):
        _seed_run(cluster, f"other-{number}-build-1", succeeded="Unknown", function="other")
    for number in (0, 1, 2):
        _seed_run(cluster, f"manual-{number}-build-1", succeeded="Unknown", uid="someone-else")

    _reconcile_function(kopf.Patch())

    assert not cluster.deleted
    assert not cluster.merged


def test_function_resume_tidies_without_building_again(cluster, events):
    for name in ("hello-build", "hello-build-1", "hello-build-2", "hello-build-3"):
        _seed_run(cluster, name)

    result = _reconcile_function(kopf.Patch(), status=_built(serviceApplied=True, phase="Ready"))

    assert result is None
    assert not cluster.applied
    assert cluster.deleted == ["hello-build"]


def test_function_leaves_a_run_that_took_the_name_of_an_old_one(cluster, events):
    _seed_run(cluster, "hello-build")
    _seed_run(cluster, "hello-build-1")
    _seed_run(cluster, "hello-build-2")
    cluster.before_delete = lambda: cluster.replace("tekton.dev/v1", "PipelineRun", "hello-build")
    _reconcile_function(kopf.Patch())
    assert cluster.deleted == []
    assert ("tekton.dev/v1", "PipelineRun", "hello-build") in cluster.objects


@pytest.mark.parametrize("verb", ["list", "merge", "delete"])
def test_function_reconcile_records_the_build_when_cleanup_fails(cluster, events, caplog, verb):
    _seed_run(cluster, "hello-build")
    _seed_run(cluster, "hello-build-1")
    _seed_run(cluster, "hello-build-2", succeeded="Unknown")
    cluster.errors[verb] = RuntimeError("forbidden")
    patch = kopf.Patch()

    with caplog.at_level(logging.WARNING):
        _reconcile_function(patch)

    assert patch.status["build"] == "hello-build-3"
    assert "RuntimeError" in caplog.text


def test_function_settle_reports_a_failure_once(cluster, events):
    _seed_build(cluster, "False")
    status = _built()

    for _tick in range(3):
        patch = kopf.Patch()
        _settle_function(patch, status)
        status.update(patch.status)

    assert [e["reason"] for e in events] == ["BuildFailed"]
    assert status["failedBuild"] == "hello-build-3"


def test_function_settle_recovers_from_a_failure_written_late(cluster, events):
    # A tick started before the update wrote the older run's failure afterwards.
    _seed_build(cluster, "Unknown")
    patch = kopf.Patch()

    _settle_function(patch, _built(phase="BuildFailed", failedBuild="hello-build-2"))

    assert patch.status["phase"] == "Building"


def test_function_settle_ignores_a_cancelled_superseded_run(cluster, events):
    _seed_run(cluster, "hello-build-3", succeeded="False")
    run = cluster.objects[("tekton.dev/v1", "PipelineRun", "hello-build-3")]
    run["metadata"]["annotations"] = {"elpio.io/superseded": "true"}
    patch = kopf.Patch()

    _settle_function(patch, _built(phase="Building"))

    assert not patch.status
    assert not events


# -- ElpioTask ----------------------------------------------------------------


def _reconcile_task(patch, spec=TASK_SPEC, status=None):
    return task_handlers.reconcile_task(
        spec=spec,
        meta=META,
        name="hello",
        namespace="demo",
        patch=patch,
        logger=LOG,
        status=status or {},
        body=BODY,
    )


@pytest.mark.parametrize(
    "schedule, kinds",
    [
        (None, ["Deployment", "ScaledObject"]),
        ("*/5 * * * *", ["Deployment", "ScaledObject", "CronJob"]),
    ],
)
def test_task_reconcile_applies_children_and_writes_status(cluster, schedule, kinds):
    _seed_task(cluster)
    patch = kopf.Patch()

    result = _reconcile_task(patch, spec={**TASK_SPEC, "schedule": schedule})

    assert [o["kind"] for o in cluster.applied] == kinds
    for obj in cluster.applied:
        assert obj["metadata"]["namespace"] == "demo"
        assert obj["metadata"]["ownerReferences"] == [_owner("ElpioTask")]
    assert patch.status["queue"] == "jobs"
    assert patch.status["scheduled"] is bool(schedule)
    assert patch.status["observedGeneration"] == 3
    assert patch.status["ready"] is True
    assert _conditions(patch)["Ready"]["message"] == "dispatcher on queue jobs"
    assert "dispatcherImage" not in patch.status, "at zero, its image has not run yet"
    assert result == {"queue": "jobs", "objects": len(kinds)}


def test_task_reconcile_replaces_the_pull_policy_left_by_latest(monkeypatch, cluster):
    """Kubernetes chose Always for latest, and keeps it for as long as nobody writes the field."""
    image = "ghcr.io/altikva/elpio-dispatcher"
    monkeypatch.setattr("elpio.task.__version__", "0.3.0")
    old = {"name": "dispatcher", "image": f"{image}:latest", "imagePullPolicy": "Always"}
    pod = {"spec": {"containers": [old]}}
    cluster.seed("apps/v1", "Deployment", "hello", {"spec": {"replicas": 1, "template": pod}})

    _reconcile_task(kopf.Patch(), spec={**TASK_SPEC, "dispatcherImage": f"{image}:latest"})

    # Both in one write: two would replace the pod twice.
    (deployment,) = [obj for obj in cluster.applied if obj["kind"] == "Deployment"]
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    assert (container["image"], container["imagePullPolicy"]) == (f"{image}:0.3.0", "IfNotPresent")


MQ_SPEC = {
    **TASK_SPEC,
    "broker": {
        "type": "rabbitmq",
        "address": "rabbitmq:5672",
        "auth": {"secretName": "mq", "usernameEnv": "USER", "passwordEnv": "PASS"},
    },
}


DISPATCHER_LABELS = {"app.kubernetes.io/managed-by": "elpio", "elpio.io/task": "hello"}


def _seed_task(cluster, watched="True", replicas=0, available=0, since=EARLIER, image="dispatcher:1"):
    cluster.seed(
        "keda.sh/v1alpha1",
        "ScaledObject",
        "hello",
        {"status": {"conditions": [{"type": "Ready", "status": watched}]}},
    )
    cluster.seed(
        "apps/v1",
        "Deployment",
        "hello",
        {
            "metadata": {"labels": DISPATCHER_LABELS, "generation": 1},
            "spec": {"replicas": replicas, "template": {"spec": {"containers": [{"image": image}]}}},
            "status": {
                "observedGeneration": 1,
                "replicas": replicas,
                "updatedReplicas": replicas,
                "availableReplicas": available,
                "conditions": [{"type": "Available", "status": "False", "lastTransitionTime": since}],
            },
        },
    )


def _seed_secret(cluster, **values):
    data = {k: base64.b64encode(v.encode()).decode() for k, v in values.items()}
    cluster.seed("v1", "Secret", "mq", {"data": data})


def _settle_task(patch, spec=TASK_SPEC, status=None):
    task_handlers.settle_task(
        spec=spec,
        status=status or {},
        name="hello",
        namespace="demo",
        patch=patch,
        logger=LOG,
        body=BODY,
    )


def _ready_reason(patch):
    ready = _conditions(patch)["Ready"]
    assert patch.status["ready"] is (ready["status"] == "True")
    return ready["reason"]


def test_task_that_keda_cannot_watch_says_what_to_change(cluster, events):
    _seed_task(cluster, watched="False")
    patch = kopf.Patch()
    _settle_task(patch)
    assert _ready_reason(patch) == "QueueNotWatched"
    assert "minReplicas" in _conditions(patch)["Ready"]["message"]
    assert events[0]["reason"] == "QueueNotWatched"


NATS_SPEC = {**TASK_SPEC, "broker": {"type": "nats", "address": "nats:4222"}}


def _settle_twice(spec=NATS_SPEC):
    """Two passes of the timer: the second one finds the state that the first one wrote."""
    patch = kopf.Patch()
    _settle_task(patch, spec=spec)
    _settle_task(kopf.Patch(), spec=spec, status=dict(patch.status))
    return patch


def test_a_nats_task_that_keda_cannot_watch_gets_one_dispatcher(cluster, events):
    _seed_task(cluster, watched="False")
    cluster.objects[("apps/v1", "Deployment", "hello")]["metadata"]["resourceVersion"] = "7"
    patch = kopf.Patch()
    _settle_task(patch, spec=NATS_SPEC)
    assert _ready_reason(patch) == "QueueNotWatched"
    assert "one dispatcher is started" in _conditions(patch)["Ready"]["message"]
    assert not cluster.merged
    _settle_task(kopf.Patch(), spec=NATS_SPEC, status=dict(patch.status))
    assert cluster.merged == [("hello", {"metadata": {"resourceVersion": "7"}, "spec": {"replicas": 1}})]


@pytest.mark.parametrize("watched", ["True", "Unknown"])
def test_a_nats_task_waits_for_the_answer_of_keda(cluster, events, watched):
    _seed_task(cluster, watched=watched)
    _settle_twice()
    assert not cluster.merged


def test_a_nats_task_whose_dispatcher_runs_keeps_its_size(cluster, events):
    _seed_task(cluster, watched="False", replicas=1)
    _settle_twice()
    assert not cluster.merged


def test_a_nats_task_leaves_alone_the_deployment_of_someone_else(cluster, events):
    _seed_task(cluster, watched="False")
    cluster.objects[("apps/v1", "Deployment", "hello")]["metadata"]["labels"] = {}
    _settle_twice()
    assert not cluster.merged


@pytest.mark.parametrize(
    "spec",
    [
        TASK_SPEC,
        {**NATS_SPEC, "minReplicas": 1},
        {**NATS_SPEC, "broker": {**NATS_SPEC["broker"], "auth": {"secretName": "gone", "passwordEnv": "P"}}},
    ],
)
def test_no_dispatcher_is_started_when_it_would_not_help(cluster, events, spec):
    _seed_task(cluster, watched="False")
    _settle_twice(spec)
    assert not cluster.merged


def test_a_size_that_keda_changed_meanwhile_is_kept(cluster, events):
    _seed_task(cluster, watched="False")
    cluster.errors["merge"] = ApiException(status=409)
    _settle_twice()
    cluster.errors["merge"] = ApiException(status=403)
    with pytest.raises(kopf.TemporaryError):
        _settle_twice()


def _roll(cluster, image="dispatcher:2", old=1, new=1, available=1, stuck=False, seen=True):
    """The Deployment of the task while Kubernetes replaces its pods."""
    progress = {"type": "Progressing", "status": "False" if stuck else "True"}
    progress["reason"] = "ProgressDeadlineExceeded" if stuck else "ReplicaSetUpdated"
    obj = {
        "metadata": {"labels": DISPATCHER_LABELS, "generation": 2},
        "spec": {"replicas": 1, "template": {"spec": {"containers": [{"image": image}]}}},
        "status": {
            "observedGeneration": 2 if seen else 1,
            "replicas": old + new,
            "updatedReplicas": new,
            "availableReplicas": available,
            "conditions": [{"type": "Available", "status": "True", "lastTransitionTime": EARLIER}, progress],
        },
    }
    cluster.seed("apps/v1", "Deployment", "hello", obj)


class _Task:
    """A task whose status goes from one look of the operator to the next."""

    def __init__(self, cluster, image="dispatcher:1"):
        _seed_task(cluster, replicas=1, available=1, image=image)
        self.status = {}
        self.look()

    def look(self, act=None):
        patch = kopf.Patch()
        (act or _settle_task)(patch, status=self.status)
        self.status = {**self.status, **patch.status}
        return bool(patch.status)

    @property
    def rollout(self):
        return next(c for c in self.status["conditions"] if c["type"] == "DispatcherUpdated")

    def says(self):
        return self.status["ready"], self.status.get("dispatcherImage"), self.rollout["reason"]


def test_task_follows_a_replacement_until_the_new_dispatcher_runs(cluster, events):
    task = _Task(cluster)
    assert task.says() == (True, "dispatcher:1", "Updated")
    events.clear()

    # Applied, and Kubernetes has not looked at it yet: its counts are the old ones.
    _roll(cluster, old=0, new=1, seen=False)
    task.look(_reconcile_task)
    assert task.says() == (True, "dispatcher:1", "Replacing")
    since = task.rollout["lastTransitionTime"]
    assert since in task.rollout["message"]
    assert "dispatcher:1" in task.rollout["message"] and "dispatcher:2" in task.rollout["message"]

    _roll(cluster)
    assert not task.look(), "nothing changed, nothing is written"
    assert not events

    _roll(cluster, old=0)
    task.look()
    assert task.says() == (True, "dispatcher:2", "Updated")
    assert [(e["type"], e["reason"]) for e in events] == [("Normal", "DispatcherUpdated")]


def test_task_says_why_to_look_when_the_new_dispatcher_does_not_start(cluster, events):
    task = _Task(cluster)
    _roll(cluster)
    task.look()
    since = task.rollout["lastTransitionTime"]
    events.clear()

    _roll(cluster, stuck=True)
    task.look()
    assert task.says() == (True, "dispatcher:1", "ReplacementStuck")
    message = task.rollout["message"]
    assert "kubectl describe pods -n demo -l elpio.io/task=hello --show-events=true" in message
    assert since in message and "still serves" in message
    assert not task.look()
    assert [(e["type"], e["reason"]) for e in events] == [("Warning", "ReplacementStuck")]

    # The image is there after all.
    _roll(cluster, old=0)
    task.look()
    assert task.says() == (True, "dispatcher:2", "Updated")


def test_task_that_goes_back_to_its_previous_dispatcher(cluster, events):
    task = _Task(cluster)
    _roll(cluster, stuck=True)
    task.look()
    # The pod that never started is still counted, then goes.
    _roll(cluster, image="dispatcher:1")
    task.look()
    assert task.says() == (True, "dispatcher:1", "Replacing")
    _roll(cluster, image="dispatcher:1", old=0)
    task.look()
    assert task.says() == (True, "dispatcher:1", "Updated")


def test_task_loses_its_previous_dispatcher_before_the_new_one_runs(cluster, events):
    task = _Task(cluster)
    _roll(cluster, stuck=True, available=0)
    task.look()
    assert task.says() == (False, "dispatcher:1", "ReplacementStuck")
    assert "still serves" not in task.rollout["message"]


def test_a_new_task_has_nothing_to_replace(cluster, events):
    _seed_task(cluster, replicas=1, image="dispatcher:2")
    patch = kopf.Patch()
    _reconcile_task(patch)
    assert _conditions(patch)["DispatcherUpdated"]["reason"] == "Starting"
    assert "dispatcherImage" not in patch.status

    _roll(cluster, old=0, available=0, stuck=True)
    stuck = kopf.Patch()
    _settle_task(stuck, status=dict(patch.status))
    assert _conditions(stuck)["DispatcherUpdated"]["reason"] == "StartStuck"
    assert "dispatcherImage" not in stuck.status

    _roll(cluster, old=0)
    up = kopf.Patch()
    _settle_task(up, status=dict(patch.status))
    assert _conditions(up)["DispatcherUpdated"]["reason"] == "Updated"
    assert up.status["dispatcherImage"] == "dispatcher:2"


def _at(monkeypatch, now):
    monkeypatch.setattr(task_handlers, "now_rfc3339", lambda: now)


def test_a_task_at_rest_wakes_without_an_event(cluster, events):
    task = _Task(cluster)
    _seed_task(cluster, replicas=0)
    task.look()
    assert task.says() == (True, "dispatcher:1", "Idle")
    assert task.rollout["status"] == "True"
    assert "no dispatcher runs" in task.rollout["message"]
    assert not task.look()
    events.clear()

    for available in (0, 1):
        _roll(cluster, image="dispatcher:1", old=0, available=available, seen=bool(available))
        task.look()
        assert task.says()[1:] == ("dispatcher:1", "Updated")
    # Only Ready may speak, about a start that lasts.
    assert not {e["reason"] for e in events} - {"Ready", "DispatcherNotRunning"}


def test_a_task_at_rest_does_not_vouch_for_an_image_that_never_ran(monkeypatch, cluster, events):
    task = _Task(cluster)
    _seed_task(cluster, replicas=0, image="dispatcher:2")
    task.look()
    assert task.says() == (True, "dispatcher:1", "Idle")
    assert task.rollout["status"] == "Unknown"
    assert "the next one will use dispatcher:2, which has not run" in task.rollout["message"]
    events.clear()

    # Woken. Kubernetes holds the Deployment for complete, and never says that it is late.
    _at(monkeypatch, "2026-01-02T04:00:00Z")
    _roll(cluster, old=0, available=0)
    task.look()
    assert task.says()[1:] == ("dispatcher:1", "Replacing")
    _at(monkeypatch, "2026-01-02T04:02:59Z")
    task.look()
    assert task.says()[1:] == ("dispatcher:1", "Replacing")
    _at(monkeypatch, "2026-01-02T04:03:00Z")
    task.look()
    assert task.says()[1:] == ("dispatcher:1", "ReplacementStuck")
    assert "since 2026-01-02T04:00:00Z" in task.rollout["message"]
    assert "still serves" not in task.rollout["message"]

    # Its messages expired: back to zero is not a success.
    _seed_task(cluster, replicas=0, image="dispatcher:2")
    task.look()
    assert task.says()[1:] == ("dispatcher:1", "Idle")
    assert "DispatcherUpdated" not in {e["reason"] for e in events}

    _roll(cluster, old=0)
    task.look()
    assert task.says()[1:] == ("dispatcher:2", "Updated")
    assert [e["type"] for e in events if e["reason"] == "DispatcherUpdated"] == ["Normal"]


def test_a_new_task_woken_with_an_image_that_does_not_start(monkeypatch, cluster, events):
    _seed_task(cluster, image="dispatcher:2")
    first = kopf.Patch()
    _reconcile_task(first)
    rollout = _conditions(first)["DispatcherUpdated"]
    assert (rollout["status"], rollout["reason"]) == ("Unknown", "Idle")

    _roll(cluster, old=0, available=0)
    woken = kopf.Patch()
    _settle_task(woken, status=dict(first.status))
    assert _conditions(woken)["DispatcherUpdated"]["reason"] == "Starting"

    _at(monkeypatch, "2026-01-02T03:07:05Z")
    late = kopf.Patch()
    _settle_task(late, status={**first.status, **woken.status})
    assert _conditions(late)["DispatcherUpdated"]["reason"] == "StartStuck"
    assert "dispatcherImage" not in late.status


def test_task_changed_again_while_stuck_counts_from_the_last_change(monkeypatch, cluster, events):
    task = _Task(cluster)
    _roll(cluster, old=0, available=0, stuck=True)
    task.look()
    assert task.says()[1:] == ("dispatcher:1", "ReplacementStuck")

    later = "2026-01-02T05:00:00Z"
    _at(monkeypatch, later)
    third = lambda *args: _roll(cluster, image="dispatcher:3", old=1, available=0, seen=False)  # noqa: E731
    monkeypatch.setattr(task_handlers, "apply_all", third)
    task.look(_reconcile_task)
    assert task.says()[1:] == ("dispatcher:1", "Replacing")
    assert task.rollout["lastTransitionTime"] == later
    assert f"to dispatcher:3 since {later}" in task.rollout["message"]


def test_a_task_of_an_operator_that_did_not_say_shows_what_runs(cluster, events):
    """0.2.0 wrote no image in the status: it is read before the new one is applied."""
    _seed_task(cluster, replicas=1, available=1, image="dispatcher:latest")
    patch = kopf.Patch()
    seen = cluster.patch_calls
    _reconcile_task(patch)
    assert seen and patch.status["dispatcherImage"] == "dispatcher:latest"


def test_task_with_a_replica_at_rest_does_not_depend_on_keda(cluster, events):
    _seed_task(cluster, watched="False", replicas=1, available=1)
    patch = kopf.Patch()
    _settle_task(patch, spec={**TASK_SPEC, "minReplicas": 1})
    assert _ready_reason(patch) == "Reconciled"


@pytest.mark.parametrize(
    "values, reason, named",
    [
        (None, "SecretNotFound", "mq"),
        ({"USER": "app"}, "SecretKeyMissing", "PASS"),
        ({"USER": "app", "PASS": ""}, "SecretKeyMissing", "PASS"),
        ({"USER": "app", "PASS": "s3cr3t@/"}, "UnsupportedCredentials", "PASS"),
    ],
)
def test_task_names_what_its_secret_lacks_and_no_value(cluster, events, values, reason, named):
    _seed_task(cluster)
    if values:
        _seed_secret(cluster, **values)
    patch = kopf.Patch()
    _settle_task(patch, spec=MQ_SPEC)
    assert _ready_reason(patch) == reason
    message = _conditions(patch)["Ready"]["message"]
    assert named in message
    assert "s3cr3t" not in message + str(events)
    assert {r[3] for r in cluster.reads if r[1] == "Secret"} == {"demo"}


def test_task_password_of_any_shape_is_fine_with_a_replica_at_rest(cluster, events):
    _seed_task(cluster, replicas=1, available=1)
    _seed_secret(cluster, USER="app", PASS="s3cr3t@/")
    patch = kopf.Patch()
    _settle_task(patch, spec={**MQ_SPEC, "minReplicas": 1})
    assert _ready_reason(patch) == "Reconciled"


def test_task_credentials_without_a_secret_name_are_refused(cluster, events):
    _seed_task(cluster)
    broker = {**TASK_SPEC["broker"], "auth": {"passwordEnv": "PASS"}}
    patch = kopf.Patch()
    _settle_task(patch, spec={**TASK_SPEC, "broker": broker})
    assert _ready_reason(patch) == "SecretNotNamed"


def test_task_whose_dispatcher_does_not_stay_up_is_not_ready(cluster, events):
    _seed_task(cluster, replicas=1)
    patch = kopf.Patch()
    _settle_task(patch, status={"ready": True})
    assert _ready_reason(patch) == "DispatcherNotRunning"


def test_task_stays_ready_while_a_woken_dispatcher_starts(cluster, events):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _seed_task(cluster, replicas=1, since=now)
    ready = {
        "ready": True,
        "dispatcherImage": "dispatcher:1",
        "conditions": [
            {
                "type": "Ready",
                "status": "True",
                "reason": "Reconciled",
                "message": "dispatcher on queue jobs",
            },
            {
                "type": "DispatcherUpdated",
                "status": "True",
                "reason": "Updated",
                "message": "a dispatcher starts with dispatcher:1, which ran before",
            },
        ],
    }
    patch = kopf.Patch()
    _settle_task(patch, status=ready)
    assert not patch.status
    assert not events


@pytest.mark.parametrize("live, floor, applied", [(4, 0, 4), (0, 0, 0), (0, 1, 1), (3, 1, 3)])
def test_reconcile_keeps_the_size_the_autoscaler_gave(cluster, live, floor, applied):
    _seed_task(cluster, replicas=live, available=live)
    _reconcile_task(kopf.Patch(), spec={**TASK_SPEC, "minReplicas": floor})
    deployment = next(o for o in cluster.applied if o["kind"] == "Deployment")
    assert deployment["spec"]["replicas"] == applied


def test_task_without_children_yet_is_not_ready(cluster):
    patch = kopf.Patch()
    _reconcile_task(patch)
    assert _ready_reason(patch) == "QueueNotWatched"


@pytest.mark.parametrize("spec, error", [({}, ValidationError), (TASK_SPEC, RuntimeError)])
def test_task_reconcile_error_leaves_status_unwritten(cluster, spec, error):
    cluster.apply_error = RuntimeError("boom")
    patch = kopf.Patch()

    with pytest.raises(kopf.TemporaryError, match=error.__name__):
        _reconcile_task(patch, spec=spec)

    assert not patch.status


FOREIGN = {"metadata": {"name": "hello", "labels": {"app": "hello"}}}


def _assert_name_taken(cluster, events, reconcile, taken):
    """Refused, told once, and tried again: ``reconcile`` takes a patch and a status."""
    status = {"ready": True}
    for _ in range(2):
        patch = kopf.Patch()
        with pytest.raises(kopf.TemporaryError, match=taken):
            reconcile(patch, status)
        assert _ready_reason(patch) == "NameTaken"
        assert taken in _conditions(patch)["Ready"]["message"]
        assert _conditions(patch)["SpecApplied"]["reason"] == "NameTaken"
        status = {**status, **patch.status}
    assert cluster.applied == []
    assert [e["reason"] for e in events] == ["NameTaken"]
    return status


def test_task_leaves_an_object_of_the_same_name_alone(cluster, events):
    cluster.seed("apps/v1", "Deployment", "hello", FOREIGN)
    status = _assert_name_taken(
        cluster, events, lambda p, s: _reconcile_task(p, status=s), "Deployment hello"
    )
    # The other Deployment is up, and says nothing of the task.
    patch = kopf.Patch()
    _settle_task(patch, status=status)
    assert not patch.status

    cluster.objects.clear()
    _reconcile_task(kopf.Patch(), status=status)
    assert "Deployment" in [o["kind"] for o in cluster.applied]


def test_service_leaves_an_object_of_the_same_name_alone(cluster, events):
    child = {**_ready_child(), **FOREIGN}
    cluster.seed("serving.knative.dev/v1", "Service", "hello", child)
    status = _assert_name_taken(cluster, events, _reconcile_service, "Service hello")
    patch = kopf.Patch()
    _settle_service(patch, status)
    assert not patch.status


def test_tenant_leaves_a_namespace_of_the_same_name_alone(cluster, events):
    cluster.seed("v1", "Namespace", "acme", {"metadata": {"name": "acme"}})
    _assert_name_taken(
        cluster, events, lambda p, s: _reconcile_tenant(p, {}, s), "Namespace acme already exists and"
    )


def test_function_leaves_a_service_of_the_same_name_alone(cluster, events):
    _seed_build(cluster, "True")
    cluster.seed("elpio.io/v1alpha1", "ElpioService", "hello", FOREIGN)
    patch = kopf.Patch()
    _settle_function(patch, _built(phase="Building"))
    assert _ready_reason(patch) == "PublishFailed"
    assert "ElpioService hello already exists" in _conditions(patch)["Ready"]["message"]
    assert not cluster.applied


@pytest.mark.parametrize(
    "kind, address, valid",
    [
        ("redis", "redis:6379", True),
        ("redis", "redis", False),
        ("rabbitmq", "mq.infra", False),
        ("redis", "[fd00::1]:6379", False),
        ("redis", "redis:6379/0", False),
        ("redis", "redis://redis:6379", False),
        ("rabbitmq", "mq.infra:5672/other", False),
        ("rabbitmq", "user:secret@mq.infra:5672", False),
        # The dispatcher of 0.1.0 already ran with these.
        ("nats", "nats://user:p,w@a.infra:4222", True),
        ("nats", "nats", True),
        ("nats", "nats:4222/path?x=y", True),
        ("nats", "ws://a.infra:80/nats", True),
        # And never with these.
        ("nats", "nats://a:4222,nats://b:4222", False),
        ("nats", "nats://[fd00::1]:4222", False),
        ("nats", "", False),
    ],
)
def test_task_with_an_address_that_is_more_than_a_server(cluster, kind, address, valid):
    patch = kopf.Patch()
    _reconcile_task(patch, spec={**TASK_SPEC, "broker": {"type": kind, "address": address}})
    assert (_ready_reason(patch) != "InvalidAddress") is valid
    assert bool(cluster.applied) is valid
    assert "secret" not in _conditions(patch)["Ready"]["message"]


@pytest.mark.parametrize("labels, told", [({"elpio.io/task": "hello"}, True), ({}, False), (None, False)])
def test_task_with_a_wrong_address_says_that_its_dispatcher_goes_on(cluster, labels, told):
    """It keeps the address it had, and the state must not hide it."""
    if labels is not None:
        pod = {"containers": [{"image": "dispatcher:previous"}]}
        cluster.seed(
            "apps/v1",
            "Deployment",
            "hello",
            {
                "metadata": {"labels": labels},
                "spec": {"replicas": 1, "template": {"spec": pod}},
                "status": {"replicas": 1, "updatedReplicas": 1, "availableReplicas": 1},
            },
        )
    patch = kopf.Patch()
    _reconcile_task(patch, spec={**TASK_SPEC, "broker": {"type": "redis", "address": "redis:6379/1"}})
    assert patch.status.get("dispatcherImage") == ("dispatcher:previous" if told else None)
    assert _ready_reason(patch) == "InvalidAddress"
    message = _conditions(patch)["Ready"]["message"]
    assert "no change to this task is applied" in message
    assert ("previous address" in message) is told
    assert not cluster.applied and not cluster.deleted


def test_task_says_that_rabbitmq_gets_its_default_account(cluster):
    broker = {"type": "rabbitmq", "address": "mq:5672"}
    for auth, told in (({}, True), ({"username": "app"}, False)):
        cluster.seed("keda.sh/v1alpha1", "ScaledObject", "hello", _ready_child())
        cluster.seed("apps/v1", "Deployment", "hello", {"spec": {"replicas": 0}})
        patch = kopf.Patch()
        _reconcile_task(patch, spec={**TASK_SPEC, "broker": {**broker, "auth": auth}})
        assert _ready_reason(patch) == "Reconciled"
        assert ("default account" in _conditions(patch)["Ready"]["message"]) is told


def test_task_says_that_the_broker_is_not_verified(cluster, events):
    """Told once, kept by the timer, and gone when the setting is."""
    broker = {**TASK_SPEC["broker"], "tls": {"enabled": True, "insecureSkipVerify": True}}
    spec, status = {**TASK_SPEC, "broker": broker}, {}
    for _ in range(2):
        patch = kopf.Patch()
        _reconcile_task(patch, spec=spec, status=status)
        status = {**status, **patch.status}
    told = _conditions(patch)["BrokerVerified"]
    assert (told["status"], told["reason"]) == ("False", "InsecureSkipVerify")
    assert [e["reason"] for e in events] == ["InsecureSkipVerify"]

    patch = kopf.Patch()
    _settle_task(patch, spec=spec, status={**status, "ready": not status["ready"]})
    assert set(_conditions(patch)) == {"Ready", "BrokerVerified", "SpecApplied"}

    patch = kopf.Patch()
    _reconcile_task(patch, status=status)
    assert set(_conditions(patch)) == {"Ready", "SpecApplied"}


def test_nothing_is_applied_when_the_cluster_cannot_say_what_is_there(cluster, events):
    cluster.errors["get"] = ApiException(status=500)
    with pytest.raises(kopf.TemporaryError, match="HTTP500"):
        _reconcile_task(kopf.Patch())
    assert not cluster.applied


@pytest.mark.parametrize(
    "reconcile, told",
    [
        (lambda p, s: _reconcile_service(p, status=s), "ConfigMap hello"),
        (lambda p, s: _reconcile_task(p, status=s), "Deployment hello"),
        (lambda p, s: _reconcile_function(p, status=s), "PipelineRun hello-build-3"),
        (lambda p, s: _reconcile_tenant(p, {}, s), "Namespace acme"),
    ],
)
def test_a_refused_object_is_shown_without_the_answer(
    monkeypatch, cluster, events, reconcile, told
):
    _use_engine(monkeypatch, FakeEngine())
    refusal = ApiException(status=422)
    causes = [{"field": "spec.size", "message": "Invalid value: s3cret"}]
    answer = {"message": "s3cret", "reason": "Invalid", "details": {"causes": causes}}
    refusal.body = json.dumps(answer)
    cluster.apply_error = refusal
    ready = {"type": "Ready", "status": "True", "reason": "Reconciled", "message": ""}
    status = {"ready": True, "conditions": [{**ready, "lastTransitionTime": EARLIER}]}
    for _ in range(2):
        patch = kopf.Patch()
        with pytest.raises(kopf.TemporaryError):
            reconcile(patch, status)
        status = {**status, **patch.status}

    shown = _conditions(patch)["SpecApplied"]
    assert (shown["status"], shown["reason"]) == ("False", "ApplyFailed")
    assert shown["message"].startswith(f"{told}: Invalid on spec.size. ")
    # What an earlier spec made still runs.
    assert status["ready"] is True
    assert _conditions(patch)["Ready"]["status"] == "True"
    assert [e["reason"] for e in events] == ["ApplyFailed"]
    assert "s3cret" not in json.dumps([dict(patch), events])

    cluster.apply_error = None
    patch = kopf.Patch()
    reconcile(patch, status)
    # A function applies its service once the image is built.
    applied = "False" if told.startswith("PipelineRun") else "True"
    assert _conditions(patch)["SpecApplied"]["status"] == applied


def test_a_task_with_a_wrong_address_is_not_applied(cluster, events):
    broker = {**TASK_SPEC["broker"], "address": "redis"}
    patch = kopf.Patch()
    _reconcile_task(patch, spec={**TASK_SPEC, "broker": broker})
    shown = _conditions(patch)["SpecApplied"]
    assert (shown["status"], shown["reason"]) == ("False", "InvalidAddress")


# -- ElpioTenant --------------------------------------------------------------


def _reconcile_tenant(patch, spec, status=None, meta=META, old=None):
    """``old``: the last spec that was applied, as kopf keeps it on the resource."""
    return tenant_handlers.reconcile_tenant(
        spec=spec, meta=meta, name="acme", patch=patch, logger=LOG, status=status or {}, body=BODY,
        old=None if old is None else {"spec": old},
    )


@pytest.mark.parametrize(
    "created, managers, kept",
    [
        ("2026-01-02T03:04:04Z", [{"manager": "elpio"}], True),
        ("2026-01-02T03:04:06Z", [{"manager": "kubectl-edit"}], False),
        (NOW, [{"manager": "elpio"}, {"manager": "kubectl-create"}], True),
        (NOW, [{"manager": "elpio"}, {"manager": "k3s", "subresource": "status"}], False),
    ],
)
def test_tenant_does_not_own_a_namespace_older_than_itself(cluster, created, managers, kept):
    """0.1.0 took it over: it is released, so it is not deleted with the tenant."""
    owned = {"ownerReferences": [{"uid": "uid-1"}], "labels": {
        "app.kubernetes.io/managed-by": "elpio", "elpio.io/tenant": "acme"}}
    meta = {**owned, "name": "acme", "creationTimestamp": created, "managedFields": managers}
    cluster.seed("v1", "Namespace", "acme", {"metadata": meta})
    patch = kopf.Patch()

    _reconcile_tenant(patch, {}, meta={**META, "creationTimestamp": NOW})

    owners = {o["kind"]: "ownerReferences" in o["metadata"] for o in cluster.applied}
    assert owners.pop("Namespace") is not kept
    assert all(owners.values())
    assert patch.status["ready"] is True
    assert ("stays when" in _conditions(patch)["Ready"]["message"]) is kept


@pytest.mark.parametrize("spec, namespace", [({}, "acme"), ({"namespace": "team-a"}, "team-a")])
def test_tenant_reconcile_applies_guardrails_and_writes_status(cluster, spec, namespace):
    patch = kopf.Patch()

    result = _reconcile_tenant(patch, spec)

    assert [o["kind"] for o in cluster.applied] == [
        "Namespace",
        "ServiceAccount",
        "NetworkPolicy",
        "RoleBinding",
    ]
    assert cluster.applied[0]["metadata"]["name"] == namespace
    assert all(o["metadata"]["namespace"] == namespace for o in cluster.applied[1:])
    for obj in cluster.applied:
        assert obj["metadata"]["ownerReferences"] == [_owner("ElpioTenant", "acme")]
    assert patch.status["namespace"] == namespace
    assert patch.status["observedGeneration"] == 3
    assert patch.status["ready"] is True
    assert _conditions(patch)["Ready"]["message"] == f"namespace {namespace} provisioned"
    assert result == {"namespace": namespace, "objects": 4}


def test_an_isolated_tenant_lets_the_gateway_of_the_engine_in(cluster, monkeypatch):
    monkeypatch.setenv("ELPIO_ENGINE", "keda")
    monkeypatch.setenv("ELPIO_KEDA_HTTP_SCALER", "scaler.http-add-on:9090")

    _reconcile_tenant(kopf.Patch(), {})

    (policy,) = [o for o in cluster.applied if o["kind"] == "NetworkPolicy"]
    itself, others = policy["spec"]["ingress"][0]["from"]
    assert itself == {"podSelector": {}}
    assert others["namespaceSelector"]["matchExpressions"][0]["values"] == ["http-add-on", "keda"]


@pytest.mark.parametrize("live", [None, {"metadata": {"name": "team-a"}}])
def test_a_tenant_cannot_take_a_namespace_of_the_platform(cluster, events, monkeypatch, live):
    monkeypatch.setenv("ELPIO_TENANT_ALLOWED_NAMESPACES", "team-a")
    if live:
        cluster.seed("v1", "Namespace", "team-a", live)
    patch = kopf.Patch()

    with pytest.raises(kopf.TemporaryError, match="team-a has a part in the platform"):
        _reconcile_tenant(patch, {"namespace": "team-a"})

    assert cluster.applied == []
    assert patch.status["ready"] is False
    assert _ready_reason(patch) == "NameReserved"
    assert [e["reason"] for e in events] == ["NameReserved"]
    # Tried again, it is not told again.
    with pytest.raises(kopf.TemporaryError):
        _reconcile_tenant(kopf.Patch(), {"namespace": "team-a"}, status=dict(patch.status))
    assert len(events) == 1


def test_a_tenant_cannot_move_to_a_namespace_of_the_platform(cluster, events, monkeypatch):
    first = kopf.Patch()
    _reconcile_tenant(first, {})
    before = list(cluster.applied)
    monkeypatch.setenv("ELPIO_TENANT_ALLOWED_NAMESPACES", "team-a")
    patch = kopf.Patch()

    with pytest.raises(kopf.TemporaryError, match="team-a has a part in the platform"):
        _reconcile_tenant(patch, {"namespace": "team-a"}, status=dict(first.status))

    # The namespace that it had stays as it was, and nothing goes to the other.
    assert cluster.applied == before
    assert _ready_reason(patch) == "NameReserved"
    assert "namespace" not in patch.status
    assert [e["reason"] for e in events] == ["NameReserved"]


@pytest.mark.parametrize(
    "mark",
    [
        {"ownerReferences": [{"uid": "uid-1"}]},
        {"labels": {"app.kubernetes.io/managed-by": "elpio", "elpio.io/tenant": "acme"}},
    ],
)
def test_a_tenant_that_has_such_a_namespace_goes_on(cluster, events, monkeypatch, mark):
    monkeypatch.setenv("ELPIO_TENANT_ALLOWED_NAMESPACES", "acme")
    cluster.seed("v1", "Namespace", "acme", {"metadata": {"name": "acme", **mark}})
    patch = kopf.Patch()

    _reconcile_tenant(patch, {})

    assert [o["kind"] for o in cluster.applied][0] == "Namespace"
    assert patch.status["ready"] is True
    assert patch.status["observedGeneration"] == 3
    assert "move this tenant" in _conditions(patch)["Ready"]["message"]
    assert [e["reason"] for e in events] == ["NameReserved"]
    _reconcile_tenant(kopf.Patch(), {}, status=dict(patch.status))
    assert len(events) == 1


@pytest.mark.parametrize(
    "spec, error", [({"rbac": {"role": "root"}}, ValidationError), ({}, RuntimeError)]
)
def test_tenant_reconcile_error_leaves_status_unwritten(cluster, spec, error):
    cluster.apply_error = RuntimeError("boom")
    patch = kopf.Patch()

    with pytest.raises(kopf.TemporaryError, match=error.__name__):
        _reconcile_tenant(patch, spec)

    assert not patch.status


# -- Errors -------------------------------------------------------------------

CANARY = "c4nary-value"


def _refusal():
    refusal = ApiException(status=422, reason=f"bad {CANARY}")
    causes = [{"field": "data.token", "message": f"Invalid value: {CANARY}"}]
    refusal.body = json.dumps(
        {"message": CANARY, "reason": "Invalid", "details": {"causes": causes}}
    )
    return refusal


@pytest.mark.parametrize(
    "error, data, told",
    [
        (_refusal(), CANARY, "Secret registry: Invalid on data.token"),
        (ValueError(f"cannot send {CANARY}"), CANARY, "unexpected ValueError"),
        # Refused by the model.
        (None, {"nested": CANARY}, "unexpected ValidationError on secrets.0.data.token"),
    ],
)
def test_an_error_on_a_tenant_never_quotes_the_spec_or_the_answer(
    monkeypatch, cluster, events, caplog, error, data, told
):
    apply = _FakeResource.server_side_apply

    def refuse_the_secret(self, body, **kwargs):
        if body["kind"] == "Secret":
            raise error from KeyError(CANARY)
        return apply(self, body, **kwargs)

    monkeypatch.setattr(_FakeResource, "server_side_apply", refuse_the_secret)
    patch = kopf.Patch()
    spec = {"secrets": [{"name": "registry", "data": {"token": data}}]}
    with pytest.raises(kopf.TemporaryError) as failed:
        _reconcile_tenant(patch, spec)
    # What kopf does with it: the log, with the trace, and an annotation with its text.
    LOG.error("failed: %s", failed.value, exc_info=failed.value)
    assert told in str(failed.value)
    assert told in caplog.text
    assert "Traceback" in caplog.text
    if told.startswith("unexpected"):
        assert " in reconcile_tenant\n" in caplog.text
    if isinstance(error, ValueError):
        assert "ValueError\n" in caplog.text and "KeyError" in caplog.text
        assert " in refuse_the_secret\n" in caplog.text
    for shown in (str(failed.value), caplog.text, json.dumps([dict(patch), events])):
        assert CANARY not in shown


FULL = {
    "resourceQuota": {"pods": 5},
    "limits": {},
    "networkIsolation": True,
    "secrets": [{"name": "registry", "data": {"a": "1"}}, {"name": "kept", "data": {}}],
}
BARE = {"networkIsolation": False, "secrets": [{"name": "kept", "data": {}}]}
TAKEN_OFF = ["LimitRange elpio-limits", "NetworkPolicy elpio-isolation", "ResourceQuota elpio-quota", "Secret registry"]


def _made(cluster, spec=FULL, uid=META["uid"]):
    """The objects that a tenant of this spec has in the cluster."""
    owner = {"kind": "ElpioTenant", "name": "acme", "uid": uid}
    for obj in render_tenant("acme", TenantSpec.from_cr(spec), owner=owner):
        cluster.objects[(obj["apiVersion"], obj["kind"], obj["metadata"]["name"])] = obj


def _there(cluster):
    """What ``FULL`` asks for and ``BARE`` does not, as it is in the cluster."""
    return sorted(f"{kind} {name}" for _, kind, name in cluster.objects if f"{kind} {name}" in TAKEN_OFF)


def test_a_change_of_the_spec_deletes_what_it_takes_off_and_nothing_else(cluster):
    _made(cluster)
    patch = kopf.Patch()
    _reconcile_tenant(patch, BARE, old=FULL)
    assert _there(cluster) == []
    assert sorted(cluster.deleted) == ["elpio-isolation", "elpio-limits", "elpio-quota", "registry"]
    assert patch.status["ready"] is True
    assert _message(patch) == "namespace acme provisioned"


@pytest.mark.parametrize(
    "old",
    [
        # The operator starts again, or it is another version.
        BARE,
        # This change takes off something else.
        {**BARE, "labels": {"team": "a"}},
        # It comes back from another namespace: that one had them, and this one from before.
        {**FULL, "namespace": "other"},
        # Nothing tells what it takes off.
        None,
        {**FULL, "rbac": {"role": "root"}},
    ],
)
def test_what_an_earlier_version_left_stays_and_is_named(cluster, old):
    _made(cluster)
    patch = kopf.Patch()
    _reconcile_tenant(patch, BARE, old=old)
    assert cluster.deleted == []
    assert _there(cluster) == TAKEN_OFF
    assert patch.status["ready"] is True
    assert ", ".join(TAKEN_OFF) in _message(patch)
    assert "Without the NetworkPolicy, the other namespaces reach the pods" in _message(patch)


def test_a_tenant_does_not_delete_an_object_of_someone_else(cluster):
    _made(cluster, uid="someone-else")
    for key in [key for key in cluster.objects if key[2] not in ("registry", "elpio-quota", "elpio-limits")]:
        del cluster.objects[key]
    patch = kopf.Patch()
    _reconcile_tenant(patch, BARE, old=FULL)
    assert cluster.deleted == []
    assert _message(patch) == "namespace acme provisioned"


def test_a_refused_deletion_is_told_and_comes_back(cluster, events):
    _made(cluster)
    cluster.refused["registry"] = ApiException(status=403)
    patch = kopf.Patch()
    # An error: kopf keeps the spec of before, and calls again with it.
    with pytest.raises(kopf.TemporaryError):
        _reconcile_tenant(patch, BARE, old=FULL)
    assert _there(cluster) == ["Secret registry"]
    applied = _conditions(patch)["SpecApplied"]
    assert applied["status"] == "False"
    assert "Secret registry, still there" in applied["message"]

    cluster.refused.clear()
    again = kopf.Patch()
    _reconcile_tenant(again, BARE, status=dict(patch.status), old=FULL)
    assert _there(cluster) == []
    assert _conditions(again)["SpecApplied"]["status"] == "True"


def test_an_object_that_a_finalizer_holds_is_not_gone(cluster, events):
    _made(cluster)
    cluster.objects[("v1", "Secret", "registry")]["metadata"]["finalizers"] = ["example.com/hold"]
    patch = kopf.Patch()
    with pytest.raises(kopf.TemporaryError):
        _reconcile_tenant(patch, BARE, old=FULL)
    assert "Secret registry, still there" in _conditions(patch)["SpecApplied"]["message"]


def test_a_service_account_of_before_stays_without_the_role(cluster):
    _made(cluster, {"serviceAccount": "first"})
    patch = kopf.Patch()
    _reconcile_tenant(patch, {"serviceAccount": "second"}, old={"serviceAccount": "first"})
    assert cluster.deleted == []
    binding = next(o for o in cluster.applied if o["kind"] == "RoleBinding")
    assert [s["name"] for s in binding["subjects"]] == ["second"]
    assert "without the role of the tenant: ServiceAccount first" in _message(patch)

    still = {"serviceAccount": "second", "rbac": {"serviceAccounts": ["first"]}}
    _reconcile_tenant(patch, still, old={"serviceAccount": "second"})
    assert _message(patch) == "namespace acme provisioned"


def test_a_tenant_that_moves_leaves_its_first_namespace_as_it_is(cluster):
    _made(cluster)
    _reconcile_tenant(kopf.Patch(), {**BARE, "namespace": "other"}, old=FULL)
    assert cluster.deleted == ["elpio-tenant-edit"]
    assert _there(cluster) == TAKEN_OFF


def test_kopf_keeps_the_spec_of_before_until_the_handler_succeeds():
    """What the deletions rest on: written on the resource, and compared when the operator starts."""
    stored = kopf.OperatorSettings().persistence.diffbase_storage
    patch = kopf.Patch()
    stored.store(body=kopf.Body({"metadata": {}, "spec": FULL}), patch=patch, essence={"spec": FULL})
    assert stored.fetch(body=kopf.Body({**patch, "spec": BARE}))["spec"] == FULL


BINDING, SPACE = ("rbac.authorization.k8s.io/v1", "RoleBinding"), ("v1", "Namespace")
VIEW = {"rbac": {"role": "view"}}


def _bound(cluster, role, namespace="acme", uid=META["uid"], writer="elpio", labels=None, **more):
    """A binding in the cluster, with the name that Elpio gives to the one of ``role``."""
    home = {"name": "acme", "ownerReferences": [{"uid": META["uid"]}]}
    cluster.objects.setdefault((*SPACE, "acme"), {"metadata": home})
    name = f"elpio-tenant-{role}"
    meta = {"name": name, "namespace": namespace, "labels": labels or {}, **more}
    meta["managedFields"] = [{"manager": writer}]
    if uid:
        meta["ownerReferences"] = [{"uid": uid}]
    cluster.objects[(*BINDING, name if namespace == "acme" else f"{namespace}/{name}")] = {"metadata": meta}


@pytest.fixture
def deleted(cluster):
    """What the tenant deletes, as ``namespace/name``."""
    return cluster.places


def _message(patch):
    return _conditions(patch)["Ready"]["message"]


@pytest.mark.parametrize("before, after", [("admin", "view"), ("edit", "view"), ("view", "admin")])
def test_a_tenant_only_keeps_the_binding_of_its_role(cluster, before, after):
    _bound(cluster, before)
    _bound(cluster, after)
    patch = kopf.Patch()
    _reconcile_tenant(patch, {"rbac": {"role": after}})
    assert cluster.deleted == [f"elpio-tenant-{before}"]
    assert [o["roleRef"]["name"] for o in cluster.applied if o["kind"] == "RoleBinding"] == [after]
    assert patch.status["ready"] is True
    assert _message(patch) == "namespace acme provisioned"


def test_the_labels_of_an_earlier_binding_do_not_count(cluster, deleted):
    """``spec.labels`` can replace those of Elpio, and a member can take them off."""
    _bound(cluster, "admin", labels={"elpio.io/tenant": "blue", "app.kubernetes.io/managed-by": "helm"})
    _reconcile_tenant(kopf.Patch(), VIEW)
    assert deleted == ["acme/elpio-tenant-admin"]


@pytest.mark.parametrize("uid, writer", [("someone-else", "elpio"), (None, "kubectl-create")])
def test_a_binding_that_the_tenant_did_not_make_stays_and_is_named(cluster, deleted, uid, writer):
    ours = {"elpio.io/tenant": "acme", "app.kubernetes.io/managed-by": "elpio"}
    _bound(cluster, "admin", uid=uid, writer=writer, labels=ours)
    patch = kopf.Patch()
    _reconcile_tenant(patch, VIEW)
    assert deleted == []
    assert "the RoleBinding acme/elpio-tenant-admin has the name of an earlier role" in _message(patch)


def test_a_binding_that_lost_its_owner_is_known_by_its_writer(cluster, deleted):
    _bound(cluster, "admin", uid=None)
    _reconcile_tenant(kopf.Patch(), VIEW)
    assert deleted == ["acme/elpio-tenant-admin"]


def test_a_tenant_leaves_the_bindings_of_the_others_alone(cluster, deleted):
    _bound(cluster, "admin", namespace="blue", uid="uid-of-blue")
    _bound(cluster, "edit", namespace="green", uid=None)
    cluster.seed(*BINDING, "by-hand", {"metadata": {"name": "by-hand", "namespace": "acme"}})
    patch = kopf.Patch()
    _reconcile_tenant(patch, VIEW)
    assert deleted == []
    assert _message(patch) == "namespace acme provisioned"


@pytest.mark.parametrize("refused", ["Secret", "ResourceQuota", "RoleBinding"])
def test_an_earlier_role_goes_whatever_else_is_refused(cluster, events, monkeypatch, refused):
    _bound(cluster, "admin")
    real = common._apply

    def apply(obj, live):
        if obj["kind"] == refused:
            raise ApplyFailed(obj, ApiException(status=403))
        real(obj, live)

    monkeypatch.setattr(common, "_apply", apply)
    with pytest.raises(kopf.TemporaryError):
        spec = {**VIEW, "resourceQuota": {"pods": 3}, "secrets": [{"name": "registry", "data": {"a": "1"}}]}
        _reconcile_tenant(kopf.Patch(), spec)
    assert cluster.deleted == ["elpio-tenant-admin"]


def test_an_earlier_role_goes_when_a_secret_has_a_name_that_is_taken(cluster, deleted, events):
    _bound(cluster, "admin")
    cluster.objects[("v1", "Secret", "registry")] = {"metadata": {"name": "registry", "namespace": "acme"}}
    patch = kopf.Patch()
    with pytest.raises(kopf.TemporaryError):
        _reconcile_tenant(patch, {**VIEW, "secrets": [{"name": "registry", "data": {"a": "1"}}]})
    assert deleted == ["acme/elpio-tenant-admin"]
    assert patch.status["ready"] is False


@pytest.mark.parametrize("secrets", [[], [{"name": "registry", "data": {"a": "1"}}]])
def test_the_new_binding_is_there_before_the_earlier_one_goes_and_the_secrets_come_last(
    cluster, monkeypatch, secrets
):
    _bound(cluster, "admin")
    there, real = [], tenant_handlers.delete_stale

    def look(*args):
        there.extend(o["kind"] for o in cluster.applied)
        real(*args)

    monkeypatch.setattr(tenant_handlers, "delete_stale", look)
    _reconcile_tenant(kopf.Patch(), {**VIEW, "secrets": secrets})
    assert "RoleBinding" in there
    assert "Secret" not in there


def test_a_tenant_is_not_ready_with_an_earlier_role_and_tries_again(cluster, events):
    _bound(cluster, "admin")
    cluster.errors["delete"] = ApiException(status=403)
    patch = kopf.Patch()
    with pytest.raises(kopf.TemporaryError):
        _reconcile_tenant(patch, VIEW)
    assert patch.status["ready"] is False
    assert "acme/elpio-tenant-admin" in _message(patch)
    assert _conditions(patch)["SpecApplied"]["status"] == "False"

    del cluster.errors["delete"]
    again = kopf.Patch()
    _reconcile_tenant(again, VIEW, status=dict(patch.status))
    assert again.status["ready"] is True
    assert cluster.deleted == ["elpio-tenant-admin"]


def test_a_tenant_is_not_ready_when_its_bindings_cannot_be_read(cluster, events):
    cluster.errors["list"] = ApiException(status=403)
    patch = kopf.Patch()
    with pytest.raises(kopf.TemporaryError):
        _reconcile_tenant(patch, {})
    assert patch.status["ready"] is False
    assert "Elpio cannot tell" in _message(patch)


def test_a_role_that_goes_down_and_up_again_leaves_one_binding(cluster):
    for role, other in (("view", "edit"), ("edit", "view")):
        _bound(cluster, "edit")
        _bound(cluster, "view")
        cluster.deleted.clear()
        _reconcile_tenant(kopf.Patch(), {"rbac": {"role": role}})
        assert cluster.deleted == [f"elpio-tenant-{other}"]


def test_an_operator_stopped_in_the_middle_finishes_when_it_starts_again(cluster, monkeypatch):
    _bound(cluster, "admin")
    _bound(cluster, "edit")
    real = tenant_handlers.delete_stale

    def stop_after_one(*args):
        real(*args)
        raise SystemExit

    monkeypatch.setattr(tenant_handlers, "delete_stale", stop_after_one)
    with pytest.raises(SystemExit):
        _reconcile_tenant(kopf.Patch(), VIEW)
    assert len(cluster.deleted) == 1

    monkeypatch.setattr(tenant_handlers, "delete_stale", real)
    patch = kopf.Patch()
    _reconcile_tenant(patch, VIEW)
    assert sorted(cluster.deleted) == ["elpio-tenant-admin", "elpio-tenant-edit"]
    assert patch.status["ready"] is True


def test_a_tenant_that_moves_keeps_no_binding_in_the_namespaces_before(cluster, deleted):
    # Of the same role too: the name is the same, the place is not.
    _bound(cluster, "edit", namespace="before")
    _bound(cluster, "admin", namespace="long-before")
    _bound(cluster, "edit")
    _reconcile_tenant(kopf.Patch(), {})
    assert sorted(deleted) == ["before/elpio-tenant-edit", "long-before/elpio-tenant-admin"]


def test_a_tenant_that_cannot_move_keeps_its_rights_where_it_is(cluster, deleted, events):
    _bound(cluster, "edit", namespace="before")
    cluster.objects[(*SPACE, "taken")] = {"metadata": {"name": "taken"}}
    with pytest.raises(kopf.TemporaryError):
        _reconcile_tenant(kopf.Patch(), {"namespace": "taken"})
    assert deleted == []


@pytest.mark.parametrize("target, reason", [("taken", "NameTaken"), ("keda", "NameReserved")])
def test_a_refused_move_says_that_the_earlier_role_is_still_given(cluster, deleted, events, target, reason):
    """The role goes down in the same change: the namespace before still gives the earlier one."""
    _bound(cluster, "admin", namespace="before")
    cluster.objects[(*SPACE, target)] = {"metadata": {"name": target}}
    patch = kopf.Patch()
    with pytest.raises(kopf.TemporaryError):
        _reconcile_tenant(patch, {"namespace": target, **VIEW})
    assert deleted == []
    assert patch.status["ready"] is False
    assert _ready_reason(patch) == reason
    assert "give their role: before/elpio-tenant-admin" in _message(patch)
    assert _conditions(patch)["SpecApplied"]["status"] == "False"


def test_a_refused_move_deletes_nothing_in_the_namespace_of_another(cluster, deleted, events):
    """A binding without an owner, that Elpio wrote: another tenant may have left it there."""
    cluster.objects[(*SPACE, "taken")] = {"metadata": {"name": "taken", "labels": {"elpio.io/tenant": "blue"}}}
    _bound(cluster, "admin", namespace="taken", uid=None)
    with pytest.raises(kopf.TemporaryError):
        _reconcile_tenant(kopf.Patch(), {"namespace": "taken", **VIEW})
    assert deleted == []


@pytest.mark.parametrize("going", [True, False])
def test_a_tenant_is_not_ready_while_a_finalizer_holds_an_earlier_binding(cluster, events, going):
    """Kubernetes gives the role of a binding as long as it is there, even on its way out."""
    more = {"deletionTimestamp": NOW} if going else {}
    _bound(cluster, "admin", finalizers=["example.com/hold"], **more)
    patch = kopf.Patch()
    with pytest.raises(kopf.TemporaryError):
        _reconcile_tenant(patch, VIEW)
    assert patch.status["ready"] is False
    assert _ready_reason(patch) == "EarlierRoleBinding"
    assert "acme/elpio-tenant-admin" in _message(patch)
    # It is left to who put it there.
    held = cluster.objects[(*BINDING, "elpio-tenant-admin")]["metadata"]
    assert held["finalizers"] == ["example.com/hold"]

    del cluster.objects[(*BINDING, "elpio-tenant-admin")]
    again = kopf.Patch()
    _reconcile_tenant(again, VIEW, status=dict(patch.status))
    assert again.status["ready"] is True


@pytest.mark.parametrize("home", ["acme", "before"])
@pytest.mark.parametrize("how", ["refused", "held"])
def test_an_earlier_binding_that_resists_does_not_keep_the_others(cluster, deleted, events, how, home):
    _bound(cluster, "admin", namespace=home, **({"finalizers": ["example.com/hold"]} if how == "held" else {}))
    _bound(cluster, "edit")
    if how == "refused":
        cluster.refused["elpio-tenant-admin"] = ApiException(status=403)
    patch = kopf.Patch()
    with pytest.raises(kopf.TemporaryError) as failed:
        _reconcile_tenant(patch, VIEW)
    assert "acme/elpio-tenant-edit" in deleted
    assert patch.status["ready"] is False
    for told in (str(failed.value), _message(patch)):
        assert f"{home}/elpio-tenant-admin" in told
        assert "elpio-tenant-edit" not in told


def test_every_earlier_binding_that_resists_is_named(cluster, events):
    for role in ("admin", "edit"):
        _bound(cluster, role, finalizers=["example.com/hold"])
    patch = kopf.Patch()
    with pytest.raises(kopf.TemporaryError):
        _reconcile_tenant(patch, VIEW)
    assert "acme/elpio-tenant-admin, acme/elpio-tenant-edit" in _message(patch)


def test_a_binding_that_took_the_name_of_an_earlier_one_stays(cluster, events):
    _bound(cluster, "admin")
    cluster.before_delete = lambda: cluster.replace(*BINDING, "elpio-tenant-admin")
    patch = kopf.Patch()
    # It still has the owner of the one before: read again, it is not gone.
    with pytest.raises(kopf.TemporaryError):
        _reconcile_tenant(patch, VIEW)
    assert cluster.deleted == []
    assert cluster.objects[(*BINDING, "elpio-tenant-admin")]["metadata"]["uid"] == "uid-of-another"
    assert patch.status["ready"] is False


def test_an_earlier_binding_that_went_in_the_meantime_is_gone(cluster, monkeypatch):
    _bound(cluster, "admin")

    def gone(*_args):
        del cluster.objects[(*BINDING, "elpio-tenant-admin")]
        raise ApplyFailed({"kind": "RoleBinding", "metadata": {"name": "elpio-tenant-admin"}}, ApiException(status=404))

    monkeypatch.setattr(tenant_handlers, "delete_stale", gone)
    patch = kopf.Patch()
    _reconcile_tenant(patch, VIEW)
    assert patch.status["ready"] is True


def test_a_name_that_is_taken_is_told_with_the_binding_that_stays(cluster, events):
    _bound(cluster, "admin", finalizers=["example.com/hold"])
    cluster.objects[("v1", "Secret", "registry")] = {"metadata": {"name": "registry", "namespace": "acme"}}
    patch = kopf.Patch()
    with pytest.raises(kopf.TemporaryError) as failed:
        _reconcile_tenant(patch, {**VIEW, "secrets": [{"name": "registry", "data": {"a": "1"}}]})
    assert "registry already exists" in str(failed.value)
    assert _ready_reason(patch) == "NameTaken"
    assert "registry already exists" in _message(patch) and "acme/elpio-tenant-admin" in _message(patch)


def test_a_tenant_whose_move_is_refused_half_way_is_not_ready(cluster, deleted, events):
    _bound(cluster, "admin", namespace="before")
    cluster.apply_error = ApiException(status=500)
    patch = kopf.Patch()
    with pytest.raises(kopf.TemporaryError):
        _reconcile_tenant(patch, {})
    assert deleted == []
    assert patch.status["ready"] is False
    assert "before/elpio-tenant-admin" in _message(patch)


@pytest.mark.parametrize("owned", [True, False])
def test_a_tenant_says_that_its_namespace_before_is_still_there(cluster, deleted, owned):
    meta = {"name": "before", "labels": {} if owned else {"elpio.io/tenant": "acme"}}
    meta["ownerReferences"] = [{"uid": META["uid"]}] if owned else []
    cluster.objects[(*SPACE, "before")] = {"metadata": meta}
    cluster.objects[(*SPACE, "other")] = {"metadata": {"name": "other"}}
    first, second = kopf.Patch(), kopf.Patch()
    _reconcile_tenant(first, {})
    # As long as it is there, not only the first time.
    _reconcile_tenant(second, {}, status=dict(first.status))
    for patch in (first, second):
        assert patch.status["ready"] is True
        assert "the namespace before of an earlier spec is still there" in _message(patch)
        assert ("Deleting the tenant deletes it too" in _message(patch)) is owned
        assert "other" not in _message(patch)

    del cluster.objects[(*SPACE, "before")]
    third = kopf.Patch()
    _reconcile_tenant(third, {}, status=dict(second.status))
    assert _message(third) == "namespace acme provisioned"


ROOT = 'container has runAsNonRoot and image will run as root (pod: "hello-1_demo(5f0c)", container: hello)'


def _revision(cluster, *states, last="hello-00002", serving="hello-00001", seen=1, ready="False"):
    """A Knative service, and the pod of its last revision as ``(container, state)``."""
    for key in [key for key in cluster.objects if key[1] == "Pod"]:
        del cluster.objects[key]
    child = {
        "metadata": {"generation": 1, "ownerReferences": [{"uid": META["uid"]}]},
        "status": {
            "observedGeneration": seen,
            "latestCreatedRevisionName": last,
            "latestReadyRevisionName": serving,
            "conditions": [{"type": "Ready", "status": ready}],
        },
    }
    cluster.seed("serving.knative.dev/v1", "Service", "hello", child)
    if states:
        pod = {
            "metadata": {"labels": {"serving.knative.dev/revision": last}},
            # Knative writes the digest of the image in the pod.
            "spec": {"containers": [{"image": "ghcr.io/acme/hello@sha256:" + "a" * 64}]},
            "status": {
                "conditions": [
                    {"type": "Ready", "status": "False", "lastTransitionTime": "2026-12-01T10:00:00Z"}
                ],
                "containerStatuses": [{"name": name, "state": state} for name, state in states],
            },
        }
        cluster.seed("v1", "Pod", "hello-1", pod)


PROXY = ("queue-proxy", {"running": {"startedAt": "2026-12-01T10:00:00Z"}})
REFUSED = ("user-container", {"waiting": {"reason": "CreateContainerConfigError", "message": ROOT}})


@pytest.fixture
def on_knative(on_keda, monkeypatch):
    monkeypatch.setenv("ELPIO_ENGINE", "knative")
    return on_keda


@pytest.mark.parametrize("serving, more", [(None, ""), ("hello-00001", ". The version before still answers")])
def test_knative_service_says_why_its_last_revision_does_not_start(on_knative, cluster, events, serving, more):
    _revision(cluster, serving=serving)
    assert on_knative(_reconcile_service)[:2] == ("False", "Progressing")
    events.clear()

    _revision(cluster, PROXY, REFUSED, serving=serving)
    shown = on_knative()
    assert shown == (
        "False",
        "PodCannotStart",
        "its pod does not start: CreateContainerConfigError "
        f"(container has runAsNonRoot and image will run as root), image {IMAGE}{more}",
    )
    assert [(e["type"], e["reason"], e["message"]) for e in events] == [("Warning", "PodCannotStart", shown[2])]

    # Knative gives up, and takes the pod away.
    _revision(cluster, serving=serving)
    assert on_knative() == shown
    assert len(events) == 1

    _revision(cluster, serving="hello-00002", ready="True")
    assert on_knative()[:2] == ("True", "Reconciled")


@pytest.mark.parametrize(
    "child",
    [
        # Knative has not seen the change yet: its last revision is the one of before.
        {"seen": 0},
        # The revision works: something else is late, such as the route.
        {"serving": "hello-00002"},
        {"last": None},
    ],
)
def test_knative_service_does_not_blame_a_pod_for_something_else(on_knative, cluster, child):
    _revision(cluster, PROXY, REFUSED, **child)
    assert on_knative(_reconcile_service)[:2] == ("False", "Progressing")


def test_knative_service_forgets_a_failure_when_its_spec_changes(on_knative, cluster):
    _revision(cluster, PROXY, REFUSED)
    assert on_knative(_reconcile_service)[1] == "PodCannotStart"

    on_knative.status["observedGeneration"] = META["generation"] - 1
    _revision(cluster, last="hello-00003")
    assert on_knative(_reconcile_service)[:2] == ("False", "Progressing")
    assert on_knative()[:2] == ("False", "Progressing")

    _revision(cluster, last="hello-00003", serving="hello-00003", ready="True")
    assert on_knative()[:2] == ("True", "Reconciled")


def test_keda_service_repeats_why_kubernetes_refuses_its_container(on_keda, cluster):
    _pods(cluster, (IMAGE, "CreateContainerConfigError"))
    pod = cluster.objects[("v1", "Pod", "hello-0")]
    pod["status"]["containerStatuses"][0]["state"]["waiting"]["message"] = ROOT
    message = on_keda(_reconcile_service)[2]
    assert message == (
        "its pod does not start: CreateContainerConfigError "
        f"(container has runAsNonRoot and image will run as root), image {IMAGE}"
    )
