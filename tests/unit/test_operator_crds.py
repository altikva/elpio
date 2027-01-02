# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-30
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Unit tests for the end of the deletion of the CRDs of Elpio.

import asyncio
import logging

import pytest
from kubernetes.client import ApiException

from elpio.operator import crds

LOG = logging.getLogger("test")
OTHER = "example.com/keep"


def _crd(group="elpio.io", deleted=True, uid="crd-1"):
    meta = {"name": f"elpioservices.{group}", "uid": uid}
    if deleted:
        meta["deletionTimestamp"] = "2026-01-01T00:00:00Z"
    return {
        "metadata": meta,
        "spec": {"group": group, "names": {"kind": "ElpioService"}, "versions": [{"name": "v1alpha1"}]},
    }


class Cluster:
    """The objects of a kind: one without any finalizer left goes away, as in a cluster."""

    def __init__(self, **finalizers):
        self.objects = {name: list(each) for name, each in finalizers.items()}
        self.errors = []
        self.lists = 0
        self.crd = _crd()
        self.alive = set()

    def read(self, obj):
        assert obj["metadata"]["name"] == "elpioservices.elpio.io"
        return self.crd

    def list(self, api_version, kind, namespace, selector):
        assert (api_version, kind, namespace) == ("elpio.io/v1alpha1", "ElpioService", None)
        self.lists += 1
        if not self.objects:
            raise ApiException(status=404)
        found = []
        for name, each in self.objects.items():
            meta = {"name": name, "namespace": "team", "resourceVersion": "7", "finalizers": list(each)}
            if name not in self.alive:
                meta["deletionTimestamp"] = "2026-01-01T00:00:00Z"
            found.append({"metadata": meta})
        return found

    def merge(self, api_version, kind, name, namespace, body):
        assert namespace == "team" and body["metadata"]["resourceVersion"] == "7"
        if self.errors:
            raise ApiException(status=self.errors.pop())
        self.objects[name] = body["metadata"]["finalizers"]
        if not self.objects[name]:
            del self.objects[name]


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setattr(crds, "_PAUSE", 0)
    monkeypatch.setattr(crds, "_TURNS", 4)

    def play(cluster, crd):
        monkeypatch.setattr(crds, "list_objects", cluster.list)
        monkeypatch.setattr(crds, "merge_object", cluster.merge)
        monkeypatch.setattr(crds, "read_object", cluster.read)
        asyncio.run(crds.end_the_deletion(body=crd, logger=LOG))

    return play


def test_the_objects_of_a_crd_being_deleted_lose_the_finalizer_of_kopf(run):
    cluster = Cluster(one=[crds.FINALIZER], two=[crds.FINALIZER])
    run(cluster, _crd())
    assert cluster.objects == {}


@pytest.mark.parametrize("status", [404, 409, 500])
def test_a_refused_change_is_tried_again(run, status):
    cluster = Cluster(one=[crds.FINALIZER])
    cluster.errors = [status]
    run(cluster, _crd())
    assert cluster.objects == {}


def test_the_finalizer_of_another_controller_stays_and_the_wait_has_an_end(run, caplog):
    cluster = Cluster(one=[OTHER, crds.FINALIZER])
    run(cluster, _crd())
    assert cluster.objects == {"one": [OTHER]}
    assert cluster.lists == 4
    assert "objects are left" in caplog.text


def test_an_object_that_is_not_being_deleted_keeps_its_finalizer(run):
    cluster = Cluster(one=[crds.FINALIZER], new=[crds.FINALIZER])
    cluster.alive = {"new"}
    run(cluster, _crd())
    assert cluster.objects == {"new": [crds.FINALIZER]}


@pytest.mark.parametrize("now", [None, _crd(uid="crd-2", deleted=False), _crd(uid="crd-2"), _crd(deleted=False)])
def test_the_work_ends_when_the_crd_is_gone_or_was_put_back(run, now):
    cluster = Cluster(one=[crds.FINALIZER])
    cluster.crd = now
    run(cluster, _crd())
    assert cluster.objects == {"one": [crds.FINALIZER]}
    assert cluster.lists == 0


@pytest.mark.parametrize("crd", [_crd(deleted=False), _crd(group="example.com")])
def test_the_other_crds_are_left_alone(run, crd):
    cluster = Cluster(one=[crds.FINALIZER])
    run(cluster, crd)
    assert cluster.lists == 0
