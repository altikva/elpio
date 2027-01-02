# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-30
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Ends the deletion of the CRDs of Elpio when objects are left.

"""End the deletion of the CRDs of Elpio when objects are left.

kopf puts a finalizer on each object that has a timer. Once a CRD is being deleted, the API no
longer lists ``patch`` among the verbs of its objects. kopf then leaves them alone, finalizer
included, and the deletion waits for ever. The API still accepts the change, so it is made here.

The deletion of a CRD cannot be undone, and only objects that are themselves being deleted are
changed: no object loses its finalizer that would have stayed. What the objects made goes with
them, by the owner references.
"""

from __future__ import annotations

import asyncio
from typing import Any, Dict

import kopf
from kubernetes.dynamic.exceptions import ResourceNotFoundError

from elpio.k8s import list_objects, merge_object, read_object

CRD = ("apiextensions.k8s.io/v1", "CustomResourceDefinition")
FINALIZER = kopf.OperatorSettings().persistence.finalizer

# The objects are marked for deletion after the CRD, and kopf can still be writing to them.
_PAUSE, _TURNS = 5.0, 120


def _release(crd: Dict[str, Any], api_version: str, kind: str, logger: Any) -> int:
    """Take the finalizer of kopf off the objects of a CRD, and count the objects that were there.

    The CRD is read each time: it can be gone, and another one of the same name can have come,
    with objects that live.
    """
    now = read_object({"apiVersion": CRD[0], "kind": CRD[1], "metadata": {"name": crd["metadata"]["name"]}})
    meta = (now or {}).get("metadata") or {}
    if meta.get("uid") != crd["metadata"]["uid"] or not meta.get("deletionTimestamp"):
        return 0
    objects = list_objects(api_version, kind, None, "")
    for obj in objects:
        meta = obj["metadata"]
        finalizers = meta.get("finalizers") or []
        if FINALIZER not in finalizers or not meta.get("deletionTimestamp"):
            continue
        kept = [each for each in finalizers if each != FINALIZER]
        # With the version that was read, a finalizer that another controller adds meanwhile is not lost.
        body = {"metadata": {"finalizers": kept, "resourceVersion": meta["resourceVersion"]}}
        try:
            merge_object(api_version, kind, meta["name"], meta.get("namespace"), body)
        except Exception as exc:
            if getattr(exc, "status", None) not in (404, 409):
                raise
            continue
        logger.info("%s %s/%s: finalizer removed, its CRD is being deleted", kind, meta.get("namespace"), meta["name"])
    return len(objects)


@kopf.on.event("apiextensions.k8s.io", "v1", "customresourcedefinitions")
async def end_the_deletion(body, logger, **_):
    """Also called for each CRD when the operator starts: one that is put back ends the deletion."""
    spec = body.get("spec") or {}
    if spec.get("group") != "elpio.io" or not body["metadata"].get("deletionTimestamp"):
        return
    api_version, kind = f"elpio.io/{spec['versions'][0]['name']}", spec["names"]["kind"]
    for _turn in range(_TURNS):
        try:
            # In a thread, so that the operator goes on meanwhile.
            left = await asyncio.to_thread(_release, body, api_version, kind, logger)
        except Exception as exc:
            if getattr(exc, "status", None) == 404 or isinstance(exc, ResourceNotFoundError):
                return  # The CRD is gone.
            logger.warning("%s: the finalizers could not be removed, trying again: %s", kind, exc)
            left = 1
        if not left:
            return
        await asyncio.sleep(_PAUSE)
    logger.warning("%s: objects are left while their CRD is being deleted", kind)
