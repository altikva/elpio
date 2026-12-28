# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Change the autoscaler of a service without losing its pods.

"""Change the autoscaler of a service without losing its pods.

A request metric is an ``HTTPScaledObject``, from which the HTTP add-on makes a
``ScaledObject`` with the name of the service. The cpu metric is a ``ScaledObject`` of
ours, with that same name. Deleting the one of the add-on makes KEDA put the Deployment
back to the number of pods it had at first, so it is taken over instead:

1. ask the add-on to let go of it, and wait until it has;
2. make it ours, and turn that option of KEDA off;
3. only then delete the ``HTTPScaledObject``, and wait until it is gone.

The caller then applies the next autoscaler. Each step can be the last of a pass: the
next pass goes on from there, whatever metric the spec has by then.
"""

from __future__ import annotations

import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import kopf

from elpio.engines.keda import ORPHAN
from elpio.k8s import merge_object, read_object
from elpio.operator.common import (
    NameTaken,
    belongs,
    delete_stale,
    made_by,
    owner_uids,
    refusals_of,
    show_spec,
    warn_once,
)

# How long a pass waits for each step, before the next pass does.
STEP_SECONDS = 20.0
_HTTP = ("http.keda.sh/v1alpha1", "HTTPScaledObject")
_SCALED = ("keda.sh/v1alpha1", "ScaledObject")


class AutoscalerLeaving(Exception):
    """The previous autoscaler is not out of the way yet. The text says what it does."""


def _read(ref: Tuple[str, str], name: str, namespace: str) -> Optional[Dict[str, Any]]:
    meta = {"name": name, "namespace": namespace}
    with refusals_of(ref[1], name):
        return read_object({"apiVersion": ref[0], "kind": ref[1], "metadata": meta})


def _wait(done: Callable[[], bool], message: str) -> None:
    deadline = time.monotonic() + STEP_SECONDS
    while not done():
        if time.monotonic() >= deadline:
            raise AutoscalerLeaving(message)
        time.sleep(1)


def _is_leaving(live: Dict[str, Any], kinds: Iterable[Tuple[str, str]]) -> bool:
    """Whether an object is being deleted, or is about to be with the one that made it."""
    meta = live["metadata"]
    if meta.get("deletionTimestamp"):
        return True
    for ref in meta.get("ownerReferences") or []:
        maker = (ref.get("apiVersion"), ref.get("kind"))
        if ref.get("controller") and maker in kinds:
            found = (_read(maker, ref["name"], meta["namespace"]) or {}).get("metadata") or {}
            return found.get("uid") != ref["uid"] or bool(found.get("deletionTimestamp"))
    return False


def _take_over(http: Dict[str, Any], wanted: Dict[str, Any], logger: Any) -> None:
    """Make the ScaledObject that the add-on made from ``http`` the one of the service."""
    name, namespace = wanted["metadata"]["name"], wanted["metadata"]["namespace"]
    owners = wanted["metadata"]["ownerReferences"]
    if (http["metadata"].get("annotations") or {}).get(ORPHAN) != "true":
        body = {"metadata": {"annotations": {ORPHAN: "true"}}}
        with refusals_of(_HTTP[1], name):
            merge_object(*_HTTP, http["metadata"]["name"], namespace, body)

    def released() -> bool:
        live = _read(_SCALED, name, namespace)
        return not live or http["metadata"]["uid"] not in owner_uids(live)

    _wait(
        released,
        "the previous autoscaler still scales the service: the HTTP add-on has not let go of "
        f"ScaledObject {name} yet",
    )
    live = _read(_SCALED, name, namespace)
    if not live or owners[0]["uid"] in owner_uids(live):
        return
    # Only its labels are left to tell whose it is: look at what it scales as well.
    target = (live.get("spec") or {}).get("scaleTargetRef") or {}
    same = target.get("name") == name and target.get("kind") in (None, "Deployment")
    if not same or not belongs(live, wanted):
        raise NameTaken(wanted)
    body = {
        "metadata": {"ownerReferences": owners},
        "spec": {"advanced": {"restoreToOriginalReplicaCount": False}},
    }
    with refusals_of(_SCALED[1], name):
        merge_object(*_SCALED, name, namespace, body)
    logger.info("took over ScaledObject %s/%s from the HTTP add-on", namespace, name)


def change_autoscaler(
    kinds: Iterable[Tuple[str, str]],
    objects: Iterable[Dict[str, Any]],
    namespace: str,
    label_selector: str,
    uid: str,
    logger: Any,
) -> None:
    """Before ``objects`` are applied, get the autoscaler of the other kind out of the way.

    Only one that the resource ``uid`` made is deleted, and only when nothing else keeps
    the objects from being applied.
    """
    objects, kinds = list(objects), tuple(kinds)
    if not kinds:
        return
    wanted = {(o["apiVersion"], o["kind"], o["metadata"]["name"]): o for o in objects}
    stale: List[Tuple[Tuple[str, str], Dict[str, Any]]] = [
        (ref, live)
        for ref in kinds
        for live in made_by(*ref, namespace, label_selector, uid)
        if (*ref, live["metadata"]["name"]) not in wanted
    ]
    if stale:
        going = {live["metadata"].get("uid") for _, live in stale}
        for obj in objects:
            live = _read((obj["apiVersion"], obj["kind"]), obj["metadata"]["name"], namespace)
            if not live or belongs(live, obj) or owner_uids(live) & going:
                continue
            if not _is_leaving(live, kinds):
                raise NameTaken(obj)
    for ref, live in stale:
        name = live["metadata"]["name"]
        scaled = wanted.get((*_SCALED, name))
        if ref == _HTTP and scaled:
            _take_over(live, scaled, logger)
        delete_stale(*ref, name, namespace, logger)

    names = {name for *ref, name in wanted if tuple(ref) in kinds}
    for ref in kinds:
        for name in sorted(names | {live["metadata"]["name"] for _, live in stale}):

            def gone(ref: Tuple[str, str] = ref, name: str = name) -> bool:
                live = _read(ref, name, namespace)
                return not live or not _is_leaving(live, kinds)

            _wait(
                gone,
                f"the next autoscaler is not in place: the previous {ref[1]} {name} is not gone "
                "yet. Until then the number of pods may not follow the load",
            )


def show_leaving(
    exc: AutoscalerLeaving, status: Any, patch: Any, body: Any
) -> kopf.TemporaryError:
    """Show that a service waits for its next autoscaler, and give the error that tries again."""
    message = f"{exc}. The operator tries again every 10 seconds"
    warn_once(status, body, "AutoscalerLeaving", message)
    show_spec(patch, status, False, "AutoscalerLeaving", message)
    return kopf.TemporaryError(message, delay=10)
