# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-07
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Unit tests for the shared operator helpers.

"""Unit tests for the shared operator helpers."""

import logging

import pytest

from elpio.models.service import GROUP, VERSION
from elpio.operator import common


def test_owner_reference_shape_service():
    ref = common.owner_reference("ElpioService", "hello", "uid-123")
    assert ref == {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": "ElpioService",
        "name": "hello",
        "uid": "uid-123",
        "controller": True,
        "blockOwnerDeletion": True,
    }


def test_owner_reference_shape_task():
    ref = common.owner_reference("ElpioTask", "worker", "uid-456")
    assert ref["apiVersion"] == "elpio.io/v1alpha1"
    assert ref["kind"] == "ElpioTask"
    assert ref["name"] == "worker"
    assert ref["uid"] == "uid-456"
    assert ref["controller"] is True
    assert ref["blockOwnerDeletion"] is True


def test_apply_all_applies_each_object(monkeypatch):
    applied = []
    monkeypatch.setattr(common, "read_object", lambda obj: None)
    monkeypatch.setattr(common, "apply_object", lambda obj, force: applied.append(obj))

    objects = [
        {"kind": "Service", "metadata": {"name": "a"}},
        {"kind": "ConfigMap", "metadata": {"name": "b"}},
    ]
    count = common.apply_all(objects, logging.getLogger("test"), "child")

    assert count == 2
    assert applied == objects


def test_apply_all_empty(monkeypatch):
    monkeypatch.setattr(common, "apply_object", lambda obj, force: None)
    assert common.apply_all([], logging.getLogger("test"), "child") == 0


MARKS = {"app.kubernetes.io/managed-by": "elpio", "elpio.io/task": "a"}
OWNER = {"kind": "ElpioTask", "name": "a", "uid": "u1", "controller": True}


def _controlled(kind, name):
    """Our labels, on an object with a controller of an unknown uid."""
    owner = {"kind": kind, "name": name, "uid": "u0", "controller": True}
    return {"ownerReferences": [owner], "labels": MARKS}


@pytest.mark.parametrize(
    "kind, live, ours",
    [
        ("Deployment", {"ownerReferences": [{"uid": "u1"}]}, True),
        ("Deployment", {"ownerReferences": [{"uid": "u0"}], "labels": {**MARKS, "x": "y"}}, True),
        ("Deployment", {}, False),
        ("Deployment", {"ownerReferences": [{"uid": "u2"}], "labels": {"app": "a"}}, False),
        ("Deployment", {"labels": {**MARKS, "elpio.io/task": "b"}}, False),
        ("Deployment", {"labels": {"app.kubernetes.io/managed-by": "elpio"}}, False),
        ("ServiceAccount", {}, False),
        # The autoscaler that another controller makes and names like ours.
        ("ScaledObject", _controlled("HTTPScaledObject", "a"), False),
        # Restored from a backup, or made for a resource of the same name since recreated.
        ("Deployment", _controlled("ElpioTask", "a"), True),
        ("Deployment", _controlled("ElpioTask", "b"), False),
    ],
)
def test_an_object_of_someone_else_stops_everything(monkeypatch, kind, live, ours):
    applied = []
    monkeypatch.setattr(common, "apply_object", lambda obj, force: applied.append(obj))
    monkeypatch.setattr(
        common, "read_object", lambda obj: {"metadata": live} if obj["kind"] == kind else None
    )
    meta = {"name": "a", "namespace": "demo", "labels": MARKS, "ownerReferences": [OWNER]}
    objects = [
        {"kind": "ConfigMap", "metadata": meta},
        {"kind": kind, "metadata": meta, "spec": {"replicas": 0}},
    ]

    if ours:
        assert common.apply_all(objects, logging.getLogger("test"), "child") == 2
        return
    with pytest.raises(common.NameTaken, match=f"{kind} a already exists in the namespace demo"):
        common.apply_all(objects, logging.getLogger("test"), "child")
    assert applied == []


def test_the_default_service_account_can_be_used(monkeypatch):
    applied = []
    monkeypatch.setattr(common, "apply_object", lambda obj, force: applied.append(obj))
    monkeypatch.setattr(common, "read_object", lambda obj: {"metadata": {"name": "default"}})
    account = {"kind": "ServiceAccount", "metadata": {"name": "default", "namespace": "demo"}}
    common.apply_owned(account)
    assert applied == [account]


def test_the_objects_of_the_spec_are_forced(monkeypatch):
    forced = {}
    monkeypatch.setattr(common, "read_object", lambda obj: None)
    monkeypatch.setattr(
        common, "apply_object", lambda obj, force: forced.update({obj["kind"]: force})
    )
    for kind in ("ConfigMap", "Secret"):
        common.apply_owned({"kind": kind, "metadata": {"name": "a"}})
    assert forced == {"ConfigMap": True, "Secret": False}


def _with_conditions(conditions):
    return {"status": {"conditions": conditions}}


def test_child_ready_none_is_false():
    assert common.child_ready(None) is False


def test_child_ready_empty_dict_is_false():
    assert common.child_ready({}) is False


def test_child_ready_missing_status_is_false():
    assert common.child_ready({"metadata": {"name": "hello"}}) is False


def test_child_ready_no_conditions_is_false():
    assert common.child_ready({"status": {}}) is False
    assert common.child_ready({"status": {"conditions": []}}) is False
    assert common.child_ready({"status": {"conditions": None}}) is False


def test_child_ready_knative_true():
    # Knative Service exposes a Ready condition alongside sub-conditions.
    child = _with_conditions(
        [
            {"type": "ConfigurationsReady", "status": "True"},
            {"type": "RoutesReady", "status": "True"},
            {"type": "Ready", "status": "True"},
        ]
    )
    assert common.child_ready(child) is True


def test_child_ready_false_status():
    child = _with_conditions([{"type": "Ready", "status": "False", "reason": "Deploying"}])
    assert common.child_ready(child) is False


def test_child_ready_unknown_status():
    child = _with_conditions([{"type": "Ready", "status": "Unknown"}])
    assert common.child_ready(child) is False


def test_child_ready_keda_scaledobject_true():
    child = _with_conditions(
        [
            {"type": "Active", "status": "False"},
            {"type": "Ready", "status": "True"},
        ]
    )
    assert common.child_ready(child) is True


def test_child_ready_ignores_non_dict_conditions():
    child = _with_conditions(["nonsense", {"type": "Ready", "status": "True"}])
    assert common.child_ready(child) is True


def test_child_ready_no_ready_condition_is_false():
    child = _with_conditions([{"type": "Active", "status": "True"}])
    assert common.child_ready(child) is False
