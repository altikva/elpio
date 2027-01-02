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

from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import kopf
from pydantic import ValidationError

from elpio.k8s import ApplyFailed, list_objects, read_object
from elpio.models.tenant import GROUP, PLURAL, ROLES, VERSION, TenantSpec
from elpio.operator.common import (
    NameReserved,
    NameTaken,
    apply_all,
    belongs,
    brief_errors,
    delete_stale,
    owner_reference,
    owner_uids,
    refusals_of,
    refuse,
    show_applied,
    show_not_applied,
)
from elpio.status import condition, merge_conditions, now_rfc3339
from elpio.tenant import binding_name, platform_namespaces, render_tenant

_RBAC = "rbac.authorization.k8s.io/v1"
# A namespace, and a name in it.
Place = Tuple[str, str]
# A kind, and a name in the namespace of the tenant.
Thing = Tuple[str, str]
# What a tenant makes in its namespace, next to its binding.
_GUARDRAILS = (
    ("v1", "ServiceAccount"),
    ("v1", "ResourceQuota"),
    ("v1", "LimitRange"),
    ("networking.k8s.io/v1", "NetworkPolicy"),
    ("v1", "Secret"),
)


def _list(api_version: str, kind: str, namespace: Optional[str] = None, name: Optional[str] = None) -> List[Dict]:
    with refusals_of(kind, name or "(all)"):
        return list_objects(api_version, kind, namespace, name=name)


def _wrote(binding: Dict[str, Any]) -> bool:
    """Whether Elpio wrote a binding that has no owner any more."""
    meta = binding["metadata"]
    writers = {entry.get("manager") for entry in meta.get("managedFields") or []}
    return not meta.get("ownerReferences") and "elpio" in writers


def _earlier_bindings(uid: str, namespace: str, role: str, mine: bool) -> Tuple[Dict[Place, Dict], List[Place]]:
    """The bindings of the earlier specs of a tenant: those that it made, as read, and those that it may not have.

    One that is being deleted is still there: it gives its role as long as a finalizer holds it.

    There is one for each role, and the spec can have named another namespace before. They are
    looked for by their names, and the owner is the proof: the labels are not one, since
    ``spec.labels`` can replace them, and the name alone is not one either. One without an owner only
    counts in a namespace that is the tenant's (``mine``): elsewhere, another tenant may have left it.
    """
    made, unknown = {}, []
    for other in ROLES:
        for live in _list(_RBAC, "RoleBinding", name=binding_name(other)):
            place = live["metadata"]["namespace"], live["metadata"]["name"]
            if place == (namespace, binding_name(role)):
                continue
            here = mine and place[0] == namespace
            if uid in owner_uids(live) or (here and _wrote(live)):
                made[place] = live
            elif here:
                unknown.append(place)
    return made, unknown


def _names(places: Iterable[Place]) -> str:
    return ", ".join("/".join(place) for place in places)


def _still_there(left: Optional[Iterable[Place]]) -> str:
    if left is None:
        return "Elpio cannot tell whether a RoleBinding of an earlier spec is still there"
    return f"RoleBindings of an earlier spec are still there, and give their role: {_names(left)}"


class EarlierRightsLeft(ApplyFailed):
    """Bindings of an earlier spec that do not go: the cluster refuses, or a finalizer holds them."""

    def __init__(self, left: List[Place], refusals: List[ApplyFailed]) -> None:
        why = f" ({', '.join(map(str, refusals))})" if refusals else ""
        Exception.__init__(self, f"{_still_there(left)}{why}. One that is being deleted waits for its finalizers")


def _show_rights_left(patch: Any, status: Any, left: Optional[Iterable[Place]], refused: Optional[NameTaken]) -> None:
    """Not ready as long as a binding of an earlier spec still gives its role."""
    reason, message = "EarlierRoleBinding", _still_there(left)
    if refused:
        reason, message = refused.reason, f"{refused}. {message}"
    shown = condition("Ready", False, reason=reason, message=message)
    known = patch.status["conditions"] if "conditions" in patch.status else status.get("conditions")
    patch.status["ready"] = False
    patch.status["conditions"] = merge_conditions(known, [shown], now_rfc3339())


def _earlier_namespaces(tenant: str, uid: str, namespace: str) -> str:
    """What to say of the namespaces that the spec named before. They hold data: they stay."""
    said = ""
    for live in _list("v1", "Namespace"):
        meta = live["metadata"]
        mine = uid in owner_uids(live)
        named = (meta.get("labels") or {}).get("elpio.io/tenant") == tenant
        if meta["name"] == namespace or meta.get("deletionTimestamp") or not (mine or named):
            continue
        said += (
            f"; the namespace {meta['name']} of an earlier spec is still there with all it holds: Elpio does "
            "not delete it, an administrator of the cluster has to, once its data is moved"
        )
        if mine:
            said += ". Deleting the tenant deletes it too"
    return said


class EarlierObjectsLeft(ApplyFailed):
    """Objects that this change of the spec takes off, and that do not go."""

    def __init__(self, left: Iterable[Thing], refusals: List[ApplyFailed]) -> None:
        why = f" ({', '.join(map(str, refusals))})" if refusals else ""
        Exception.__init__(
            self, f"the spec no longer asks for {_things(left)}, still there{why}. Elpio tries again to delete it"
        )


def _things(things: Iterable[Thing]) -> str:
    return ", ".join(" ".join(thing) for thing in sorted(things))


def _taken_off(old: Any, name: str, namespace: str, asked: Set[Thing]) -> Set[Thing]:
    """What the last spec that was applied asked for in this namespace, and this one does not.

    kopf writes that spec on the resource, and replaces it once the handler has succeeded: a
    change that came while the operator was down is seen, and a refused deletion comes back.
    """
    try:
        before = TenantSpec.from_cr(dict((old or {}).get("spec") or {}))
    except ValidationError:
        # Of a version that accepted something else: nothing proves what this change takes off.
        return set()
    if not old or before.namespace_for(name) != namespace:
        return set()
    return {(obj["kind"], obj["metadata"]["name"]) for obj in render_tenant(name, before)} - asked


def _earlier_objects(uid: str, namespace: str, asked: Set[Thing]) -> Dict[Thing, Tuple[str, Dict]]:
    """What the tenant made in its namespace and its spec does not ask for, with its API version.

    The owner is the proof. One that is being deleted is still there.
    """
    return {
        (kind, live["metadata"]["name"]): (api_version, live)
        for api_version, kind in _GUARDRAILS
        for live in _list(api_version, kind, namespace)
        if uid in owner_uids(live) and (kind, live["metadata"]["name"]) not in asked
    }


def _drop_taken_off(uid: str, namespace: str, asked: Set[Thing], taken_off: Set[Thing], logger: Any) -> Set[Thing]:
    """Delete what this change of the spec takes off, and give what is left of the specs before.

    The rest was there before the change, such as what a version up to 0.3.6 left. An upgrade must not
    open a network or take a ``Secret`` from a pod: it stays, and the state names it. An earlier
    service account always stays, since a pod can still run with it.
    """
    left = _earlier_objects(uid, namespace, asked)
    going = {thing for thing in left if thing in taken_off and thing[0] != "ServiceAccount"}
    refusals = {}
    for thing in sorted(going):
        api_version, live = left[thing]
        try:
            delete_stale(api_version, thing[0], live, logger)
        except ApplyFailed as exc:
            refusals[thing] = exc
    if going:
        # The answer to a deletion does not tell: a finalizer can hold what was accepted.
        left = _earlier_objects(uid, namespace, asked)
        held = going & set(left)
        if held:
            raise EarlierObjectsLeft(held, [refusals[thing] for thing in sorted(held) if thing in refusals])
    return set(left)


def _say_left(left: Set[Thing], spec: TenantSpec) -> str:
    """What to say of the objects of the earlier specs that stay."""
    said = ""
    # Kubernetes makes "default" in every namespace, and the spec can still give rights to another.
    known = {"default", *spec.rbac.serviceAccounts}
    accounts = {thing for thing in left if thing[0] == "ServiceAccount"}
    others = left - accounts
    accounts = {thing for thing in accounts if thing[1] not in known}
    if others:
        said += f"; of an earlier spec, still there and in force: {_things(others)}. Delete what should not be there"
        if any(kind == "NetworkPolicy" for kind, _ in others):
            said += ". Without the NetworkPolicy, the other namespaces reach the pods of the tenant"
    if accounts:
        said += f"; of an earlier spec, without the role of the tenant: {_things(accounts)}. It stays for the pods that use it"
    return said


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
def reconcile_tenant(spec, meta, name, patch, logger, status, body, old=None, **_):
    parsed = TenantSpec.from_cr(dict(spec))
    owner = owner_reference("ElpioTenant", name, meta["uid"])

    ns, allowed = parsed.namespace_for(name), platform_namespaces()
    objects = render_tenant(name, parsed, owner=owner, allowed=allowed)
    namespace = next(obj for obj in objects if obj["kind"] == "Namespace")
    live = read_object(namespace)
    reserved = ns in allowed
    mine = bool(live) and belongs(live, namespace)
    kept = _was_there_before(live, meta.get("creationTimestamp"))
    if kept:
        # Applied without its owner, it loses the one an earlier version gave it.
        namespace["metadata"].pop("ownerReferences", None)
    # None: not known yet.
    left: Optional[Dict[Place, Dict]] = None
    unknown: List[Place] = []

    def drop_earlier_bindings(everywhere: bool) -> None:
        nonlocal left, unknown

        def to_drop(found: Iterable[Place]) -> List[Place]:
            return [place for place in found if everywhere or place[0] == ns]

        left, unknown = _earlier_bindings(meta["uid"], ns, parsed.rbac.role, mine)
        made, found, refusals = left, to_drop(left), {}
        if not found:
            return
        # Each one is tried: one that resists does not keep the others.
        for place in found:
            try:
                delete_stale(_RBAC, "RoleBinding", made[place], logger)
            except ApplyFailed as exc:
                logger.warning("RoleBinding %s/%s is not deleted: %s", *place, exc)
                refusals[place] = exc
        # The answer to a deletion does not tell: a finalizer can hold what was accepted.
        left = None
        left, unknown = _earlier_bindings(meta["uid"], ns, parsed.rbac.role, mine)
        if to_drop(left):
            held = to_drop(left)
            raise EarlierRightsLeft(held, [refusals[place] for place in held if place in refusals])

    def before(obj: Dict[str, Any]) -> None:
        # The new binding is there by now, and the cluster can refuse a Secret.
        if obj["kind"] == "Secret" and left is None:
            drop_earlier_bindings(everywhere=True)

    try:
        try:
            # A tenant that has such a namespace already goes on with it: only the status tells.
            if reserved and not mine:
                raise NameReserved(ns)
            apply_all(objects, logger, "tenant child", before=before)
        except (ApplyFailed, NameTaken):
            # A role that was taken away goes all the same. Not in the namespace before: the
            # tenant may still be there, when it is its move that was refused.
            if left is None:
                try:
                    drop_earlier_bindings(everywhere=False)
                except ApplyFailed as exc:
                    # The first refusal is the one to tell. What is left is told next to it.
                    logger.warning("the bindings of an earlier spec: %s", exc)
            raise
        if left is None:
            drop_earlier_bindings(everywhere=True)
        asked = {(obj["kind"], obj["metadata"]["name"]) for obj in objects}
        rest = _drop_taken_off(meta["uid"], ns, asked, _taken_off(old, name, ns, asked), logger)
        said = _say_left(rest, parsed) + _earlier_namespaces(name, meta["uid"], ns)
    except NameTaken as exc:
        again = refuse(exc, status, patch, body)
        if left is None or left:
            _show_rights_left(patch, status, left, exc)
        raise again from exc
    except ApplyFailed as exc:
        if left is None or left:
            _show_rights_left(patch, status, left, None)
        raise show_not_applied(exc, status, patch, body) from exc

    message = f"namespace {ns} provisioned"
    if kept:
        message += "; it was there before the tenant, and stays when the tenant is deleted"
    message += said
    if unknown:
        message += (
            f"; the RoleBinding {_names(unknown)} has the name of an earlier role of the tenant, but another "
            "owner: it stays, and gives its rights. Delete it if it should not be there"
        )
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
