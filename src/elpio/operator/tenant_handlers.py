# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: kopf handlers for ``ElpioTenant``.

"""kopf handlers for ``ElpioTenant``.

Same declarative model as the ElpioService handler: render the guardrail objects,
set the (cluster-scoped) Tenant as their owner so deleting the Tenant GCs the
namespace and its contents, server-side apply, and write ``.status``. A namespace
that is older than the Tenant is not owned: it stays when the Tenant is deleted.
"""

from __future__ import annotations

from typing import Any

import kopf

from elpio.k8s import ApplyFailed, read_object
from elpio.models.tenant import GROUP, PLURAL, VERSION, TenantSpec
from elpio.operator.common import (
    NameReserved,
    NameTaken,
    apply_all,
    belongs,
    brief_errors,
    owner_reference,
    refuse,
    show_applied,
    show_not_applied,
)
from elpio.status import condition, merge_conditions, now_rfc3339
from elpio.tenant import platform_namespaces, render_tenant


def _was_there_before(namespace: Any, tenant_created: Any) -> bool:
    """Whether a namespace existed before its Tenant, which then did not make it.

    0.1.0 took such a namespace over, and deleted it with the Tenant. Times are to
    the second: in the same one, a namespace that somebody else wrote to is kept.
    """
    meta = (namespace or {}).get("metadata") or {}
    created = meta.get("creationTimestamp")
    if not created or not tenant_created:
        return False
    if created != tenant_created:
        # RFC 3339 in UTC: the order of the text is the order of time.
        return created < tenant_created
    return any(
        entry.get("manager") != "elpio" and not entry.get("subresource")
        for entry in meta.get("managedFields") or []
    )


@kopf.on.create(GROUP, VERSION, PLURAL)
@kopf.on.update(GROUP, VERSION, PLURAL)
@kopf.on.resume(GROUP, VERSION, PLURAL)
@brief_errors
def reconcile_tenant(spec, meta, name, patch, logger, status, body, **_):
    parsed = TenantSpec.from_cr(dict(spec))
    owner = owner_reference("ElpioTenant", name, meta["uid"])

    ns, allowed = parsed.namespace_for(name), platform_namespaces()
    objects = render_tenant(name, parsed, owner=owner, allowed=allowed)
    namespace = next(obj for obj in objects if obj["kind"] == "Namespace")
    live = read_object(namespace)
    reserved = ns in allowed
    # A tenant that has such a namespace already goes on with it: only the status tells.
    if reserved and not (live and belongs(live, namespace)):
        exc = NameReserved(ns)
        raise refuse(exc, status, patch, body) from exc
    kept = _was_there_before(live, meta.get("creationTimestamp"))
    if kept:
        # Applied without its owner, it loses the one an earlier version gave it.
        namespace["metadata"].pop("ownerReferences", None)
    try:
        apply_all(objects, logger, "tenant child")
    except NameTaken as exc:
        raise refuse(exc, status, patch, body) from exc
    except ApplyFailed as exc:
        raise show_not_applied(exc, status, patch, body) from exc

    message = f"namespace {ns} provisioned"
    if kept:
        message += "; it was there before the tenant, and stays when the tenant is deleted"
    if reserved:
        message += (
            "; it has a part in the platform, and every isolated tenant lets it in: "
            "move this tenant to another name"
        )
        if message not in [c.get("message") for c in status.get("conditions") or []]:
            kopf.warn(body, reason=NameReserved.reason, message=message)
    patch.status["namespace"] = ns
    patch.status["observedGeneration"] = meta.get("generation")
    patch.status["ready"] = True
    patch.status["conditions"] = merge_conditions(
        status.get("conditions"),
        [condition("Ready", True, reason="Reconciled", message=message)],
        now_rfc3339(),
    )
    show_applied(patch, status)
    return {"namespace": ns, "objects": len(objects)}
