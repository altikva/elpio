# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Take over the autoscaler that the HTTP add-on made for a service.

"""Take over the autoscaler that the HTTP add-on made for a service.

Elpio 0.2.0 made an ``HTTPScaledObject`` for a request metric, from which the HTTP add-on
made a ``ScaledObject`` with the name of the service. Elpio now makes that ``ScaledObject``
itself. Deleting the one of the add-on makes KEDA put the Deployment back to the number of
pods it had at first, so it changes hands instead:

1. check all that can be refused, KEDA itself included, before anything is touched;
2. ask the add-on to let go of the ``ScaledObject``, and wait until it has;
3. make it ours, and turn that option of KEDA off.

The caller then applies the objects of the spec, and last deletes the ``HTTPScaledObject``.
Until then the previous objects do their work. Each step can be the last of a pass: the
next pass goes on from there.
"""

from __future__ import annotations

import time
from typing import Any, Dict, Iterable, Optional, Tuple

import kopf

from elpio.engines.keda import KEDA, SCALER_SETTING, http_scaler
from elpio.k8s import apply_object, merge_object, read_object
from elpio.operator.common import (
    NameTaken,
    belongs,
    owner_uids,
    refusals_of,
    show_spec,
    warn_once,
)

# How long a pass waits for the HTTP add-on, before the next pass does.
STEP_SECONDS = 20.0
# On an HTTPScaledObject, "true" makes the HTTP add-on let go of the ScaledObject it made.
ORPHAN = "httpscaledobject.keda.sh/orphan-scaledobject"
_HTTP = ("http.keda.sh/v1alpha1", "HTTPScaledObject")
_SCALED = ("keda.sh/v1alpha1", "ScaledObject")
_SCALED_CRD = {
    "apiVersion": "apiextensions.k8s.io/v1",
    "kind": "CustomResourceDefinition",
    "metadata": {"name": "scaledobjects.keda.sh"},
}


class AutoscalerHeld(Exception):
    """The autoscaler of the add-on cannot be taken over yet. The text says why."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _read(ref: Tuple[str, str], name: str, namespace: str) -> Optional[Dict[str, Any]]:
    meta = {"name": name, "namespace": namespace}
    with refusals_of(ref[1], name):
        return read_object({"apiVersion": ref[0], "kind": ref[1], "metadata": meta})


def _check_keda() -> None:
    """Refuse a KEDA that cannot scale on an ``InterceptorRoute``.

    Before 2.17 it does not read the numbers that the add-on sends for a route: a service at
    zero never wakes up. From 2.17 to 2.19 it can be ``Ready`` without a measure of the
    requests, when it asks before the add-on knows the route, and it does not ask again.
    Its version is written nowhere for sure, so look for a value that 2.20 added.
    """
    with refusals_of(_SCALED_CRD["kind"], _SCALED_CRD["metadata"]["name"]):
        crd = read_object(_SCALED_CRD)
    if not crd:
        # Without KEDA, applying the ScaledObject says so.
        return
    for version in crd["spec"]["versions"]:
        found: Any = version.get("schema") or {}
        for key in ("openAPIV3Schema", "properties", "spec", "properties", "fallback", "properties", "behavior"):
            found = found.get(key) or {}
        if "scalingModifiers" in (found.get("enum") or []):
            return
    raise AutoscalerHeld(
        "KedaVersion",
        f"KEDA has to be {KEDA} or later for a request metric: with the one of this cluster, a "
        "request may not wake the service. What runs goes on with its previous objects, and "
        "nothing of the spec is applied",
    )


def _made_by_add_on(scaled: Optional[Dict[str, Any]], name: str) -> bool:
    """Whether an ``HTTPScaledObject`` of this name controls the ``ScaledObject``."""
    owners = scaled["metadata"].get("ownerReferences") or [] if scaled else []
    return any(ref.get("kind") == _HTTP[1] and ref.get("name") == name for ref in owners)


def _without_owners(live: Dict[str, Any]) -> Dict[str, Any]:
    return {**live, "metadata": {**live["metadata"], "ownerReferences": []}}


def _check_address(scaled: Dict[str, Any], wanted: Dict[str, Any]) -> None:
    """The add-on wrote its own address on what it made: the setting has to be the same."""
    if wanted["spec"]["triggers"][0]["type"] == "cpu":
        return
    for trigger in (scaled.get("spec") or {}).get("triggers") or []:
        meta = trigger.get("metadata") or {}
        found = meta.get("scalerAddress")
        if "httpScaledObject" in meta and found != http_scaler():
            raise AutoscalerHeld(
                "ScalerAddress",
                f"KEDA reaches the HTTP add-on at {found}, and the operator would write "
                f"{http_scaler()}: set {SCALER_SETTING} to {found} on the operator. Until then "
                "the previous objects go on, and nothing of the spec is applied",
            )


def _release(http: Dict[str, Any], name: str, namespace: str, owners: Any) -> None:
    """Make the add-on let go of its ScaledObject."""
    # The owner as well: an object restored from a backup has the one of before.
    body = {"metadata": {"annotations": {ORPHAN: "true"}, "ownerReferences": owners}}
    if (http["metadata"].get("annotations") or {}).get(ORPHAN) != "true":
        with refusals_of(_HTTP[1], name):
            merge_object(*_HTTP, name, namespace, body)
    deadline = time.monotonic() + STEP_SECONDS
    while _made_by_add_on(_read(_SCALED, name, namespace), name):
        if time.monotonic() >= deadline:
            raise AutoscalerHeld(
                "AutoscalerLeaving",
                "the previous autoscaler still scales the service: the HTTP add-on has not let "
                f"go of ScaledObject {name} yet",
            )
        time.sleep(1)


def take_over_autoscaler(objects: Iterable[Dict[str, Any]], logger: Any) -> None:
    """Before ``objects`` are applied, make the ScaledObject of the HTTP add-on ours.

    Nothing is touched when one of ``objects`` cannot be made or would not work: a KEDA too
    old, an add-on without ``InterceptorRoute``, a missing right, a name that someone else has.
    """
    objects = list(objects)
    for obj in objects:
        if obj["kind"] == "InterceptorRoute":
            _check_keda()
            # The first write of a service is its Deployment, too late to find out.
            apply_object(obj, force=True, dry_run=True)
    wanted = next((o for o in objects if (o["apiVersion"], o["kind"]) == _SCALED), None)
    if not wanted:
        return
    name, namespace = wanted["metadata"]["name"], wanted["metadata"]["namespace"]
    owners = wanted["metadata"]["ownerReferences"]

    http, live = _read(_HTTP, name, namespace), _read(_SCALED, name, namespace)
    if http and not belongs(http, {**wanted, "kind": _HTTP[1]}):
        # Of someone else: so is the ScaledObject made from it, which is then refused.
        return
    if not http and not _made_by_add_on(live, name):
        return
    for obj in objects:
        same = (obj["apiVersion"], obj["kind"]) == _SCALED
        found = live if same else _read((obj["apiVersion"], obj["kind"]), obj["metadata"]["name"], namespace)
        if found and same and _made_by_add_on(found, name):
            found = _without_owners(found)
        if found and not belongs(found, obj):
            raise NameTaken(obj)
    if live:
        # Only its labels are left to tell whose it is: look at what it scales as well.
        target = (live.get("spec") or {}).get("scaleTargetRef") or {}
        if target.get("name") != name or target.get("kind") not in (None, "Deployment"):
            raise NameTaken(wanted)
        _check_address(live, wanted)

    if http:
        _release(http, name, namespace, owners)
        live = _read(_SCALED, name, namespace)
    if not live or owners[0]["uid"] in owner_uids(live):
        return
    # At once: with no owner, it would outlive a service deleted from here on.
    body = {
        "metadata": {"ownerReferences": owners},
        "spec": {"advanced": {"restoreToOriginalReplicaCount": False}},
    }
    with refusals_of(_SCALED[1], name):
        merge_object(*_SCALED, name, namespace, body)
    logger.info("took over ScaledObject %s/%s from the HTTP add-on", namespace, name)


def show_held(exc: AutoscalerHeld, status: Any, patch: Any, body: Any) -> kopf.TemporaryError:
    """Show that the autoscaler has yet to change hands, and give the error that tries again."""
    message = f"{exc}. The operator tries again every 10 seconds"
    warn_once(status, body, exc.reason, message)
    show_spec(patch, status, False, exc.reason, message)
    return kopf.TemporaryError(message, delay=10)
