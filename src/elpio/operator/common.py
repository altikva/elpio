# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-07
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Shared helpers for the kopf handlers.

"""Shared helpers for the kopf handlers.

Every Elpio CRD handler builds the same controller ``ownerReference`` (so the
rendered children are garbage-collected with their owner) and runs the same
"apply each rendered object and log it" loop. Factor both out here so the
per-CRD handlers only carry their own status/condition logic.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, Iterator, Optional, Tuple

import kopf
from kubernetes.dynamic.exceptions import ResourceNotFoundError

from elpio.k8s import apply_object, delete_object, list_objects, read_object
from elpio.models.service import GROUP, VERSION
from elpio.status import condition, merge_conditions, now_rfc3339

# Reason of a resource whose objects cannot be made under their name.
NAME_TAKEN = "NameTaken"


def owner_reference(kind: str, name: str, uid: str) -> Dict[str, Any]:
    """Return the standard controller ownerReference for an Elpio CRD object."""
    return {
        "apiVersion": f"{GROUP}/{VERSION}",
        "kind": kind,
        "name": name,
        "uid": uid,
        "controller": True,
        "blockOwnerDeletion": True,
    }


class NameTaken(Exception):
    """An object to render exists already, and belongs to someone else."""

    def __init__(self, obj: Dict[str, Any]) -> None:
        meta = obj["metadata"]
        where = f" in the namespace {meta['namespace']}" if meta.get("namespace") else ""
        super().__init__(
            f"{obj['kind']} {meta['name']} already exists{where} and was not made by this resource. "
            "It is left as it is: use another name, or remove it"
        )


def _belongs(live: Dict[str, Any], obj: Dict[str, Any]) -> bool:
    """Whether ``live`` was rendered for the same resource as ``obj``.

    The owner reference says so. The labels do too, for an object restored from a
    backup, whose owner has a new uid; they are also the way to hand one over.
    """
    if obj["kind"] == "ServiceAccount" and obj["metadata"]["name"] == "default":
        # Kubernetes makes this one in every namespace.
        return True
    meta, wanted = live.get("metadata") or {}, obj["metadata"]
    uids = {ref.get("uid") for ref in meta.get("ownerReferences") or []}
    if uids & {ref["uid"] for ref in wanted.get("ownerReferences") or []}:
        return True
    labels = meta.get("labels") or {}
    marks = {
        key: value
        for key, value in (wanted.get("labels") or {}).items()
        if key == "app.kubernetes.io/managed-by" or key.startswith("elpio.io/")
    }
    return bool(marks) and all(labels.get(key) == value for key, value in marks.items())


def _live(obj: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    live = read_object(obj)
    if live and not _belongs(live, obj):
        raise NameTaken(obj)
    return live


def _keep_replicas(obj: Dict[str, Any], live: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Leave a running Deployment at the size its autoscaler gave it.

    The rendered count is the floor, zero by default: applying it again on every
    change, or when the operator restarts, would stop pods that are serving.
    """
    if obj["kind"] != "Deployment":
        return obj
    current = ((live or {}).get("spec") or {}).get("replicas") or 0
    if current <= obj["spec"]["replicas"]:
        return obj
    return {**obj, "spec": {**obj["spec"], "replicas": current}}


def apply_owned(obj: Dict[str, Any]) -> None:
    """Server-side apply an object, unless it exists and belongs to someone else."""
    apply_object(_keep_replicas(obj, _live(obj)))


def apply_all(
    objects: Iterable[Dict[str, Any]],
    logger: Any,
    label: str,
    before: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> int:
    """Server-side apply each rendered object, log it, and return the count.

    Nothing is applied when one of them belongs to someone else. ``before`` is
    called with each object just before it is applied.
    """
    pairs = [(obj, _live(obj)) for obj in objects]
    for obj, live in pairs:
        if before:
            before(obj)
        apply_object(_keep_replicas(obj, live))
        logger.info(
            "reconciled %s %s/%s",
            label,
            obj["kind"],
            obj["metadata"]["name"],
        )
    return len(pairs)


def owner_uids(live: Dict[str, Any]) -> set:
    """The uids of the owners of an object."""
    return {ref.get("uid") for ref in live["metadata"].get("ownerReferences") or []}


def _made_by(
    api_version: str, kind: str, namespace: str, label_selector: str, uid: str
) -> Iterator[Dict[str, Any]]:
    """The objects of a kind that the resource ``uid`` made, without those that are going.

    The owner reference decides: a label alone is not enough to delete. A kind that
    the cluster does not know has none.
    """
    try:
        found = list_objects(api_version, kind, namespace, label_selector)
    except ResourceNotFoundError:
        return
    for live in found:
        if uid in owner_uids(live) and not live["metadata"].get("deletionTimestamp"):
            yield live


def _delete_stale(api_version: str, kind: str, name: str, namespace: str, logger: Any) -> None:
    delete_object(api_version, kind, name, namespace)
    logger.info("deleted %s %s/%s, no longer in the spec", kind, namespace, name)


def release_secret(
    obj: Dict[str, Any], namespace: str, label_selector: str, uid: str, logger: Any
) -> None:
    """Before a ``Certificate`` is applied, delete the earlier one that writes to its Secret.

    cert-manager does not issue a certificate while another one has the same Secret,
    and looks again only minutes later: the two must never exist together. The Secret
    itself stays. Only a Certificate that the resource ``uid`` made is deleted.
    """
    if obj["kind"] != "Certificate":
        return
    api_version, kind = obj["apiVersion"], obj["kind"]
    for live in _made_by(api_version, kind, namespace, label_selector, uid):
        name = live["metadata"]["name"]
        same_secret = (live.get("spec") or {}).get("secretName") == obj["spec"]["secretName"]
        if same_secret and name != obj["metadata"]["name"]:
            _delete_stale(api_version, kind, name, namespace, logger)


def remove_stale(
    kinds: Iterable[Tuple[str, str]],
    objects: Iterable[Dict[str, Any]],
    namespace: str,
    label_selector: str,
    uid: str,
    logger: Any,
) -> None:
    """Delete the objects of ``kinds`` that an earlier spec made and this one does not."""
    wanted = {(obj["apiVersion"], obj["kind"], obj["metadata"]["name"]) for obj in objects}
    for api_version, kind in kinds:
        for live in _made_by(api_version, kind, namespace, label_selector, uid):
            name = live["metadata"]["name"]
            if (api_version, kind, name) not in wanted:
                _delete_stale(api_version, kind, name, namespace, logger)


def refuse(exc: NameTaken, status: Any, patch: Any, body: Any) -> kopf.TemporaryError:
    """Show the refusal on the resource, and give the error that tries again."""
    if ready_reason(status) != NAME_TAKEN:
        kopf.warn(body, reason=NAME_TAKEN, message=str(exc))
    patch.status["ready"] = False
    patch.status["conditions"] = merge_conditions(
        status.get("conditions"),
        [condition("Ready", False, reason=NAME_TAKEN, message=str(exc))],
        now_rfc3339(),
    )
    return kopf.TemporaryError(str(exc), delay=30)


def ready_reason(status: Any) -> Optional[str]:
    """The reason of the ``Ready`` condition of a status, if it has one."""
    for cond in status.get("conditions") or []:
        if cond.get("type") == "Ready":
            return cond.get("reason")
    return None


def child_ready(child: Optional[Dict[str, Any]]) -> bool:
    """True when a child object reports a ``Ready`` condition of ``"True"``.

    Knative Services and KEDA ScaledObject/HTTPScaledObject all expose a
    ``status.conditions[]`` array with a ``Ready`` condition, so the same read
    works across engines. Returns ``False`` when the child is missing, has no
    status yet, or has no ``Ready`` condition (i.e. it is still progressing).
    """
    return ready_condition(child).get("status") == "True"


def ready_condition(child: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The ``Ready`` condition of a child object, empty when it has none."""
    for cond in ((child or {}).get("status") or {}).get("conditions") or []:
        if isinstance(cond, dict) and cond.get("type") == "Ready":
            return cond
    return {}
