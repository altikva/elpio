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


def _crd(group="elpio.io", deleted=True):
    meta = {"name": f"elpioservices.{group}"}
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

    def list(self, api_version, kind, namespace, selector):
        assert (api_version, kind, namespace) == ("elpio.io/v1alpha1", "ElpioService", None)
        self.lists += 1
        if not self.objects:
            raise ApiException(status=404)
        return [
            {"metadata": {"name": name, "namespace": "team", "resourceVersion": "7", "finalizers": list(each)}}
            for name, each in self.objects.items()
        ]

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


@pytest.mark.parametrize("crd", [_crd(deleted=False), _crd(group="example.com")])
def test_the_other_crds_are_left_alone(run, crd):
    cluster = Cluster(one=[crds.FINALIZER])
    run(cluster, crd)
    assert cluster.lists == 0
