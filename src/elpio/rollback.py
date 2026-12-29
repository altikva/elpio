# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Which revision a rollback sends the traffic to, with no call to the cluster.

"""Which Knative revision a rollback sends the traffic to. No call to the cluster."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

_GENERATION = "serving.knative.dev/configurationGeneration"


class CannotRollBack(Exception):
    """There is no revision to go to. The message is for the person who asked."""


def _name(revision: Dict[str, Any]) -> str:
    return revision["metadata"]["name"]


def _generation(revision: Dict[str, Any]) -> int:
    return int((revision["metadata"].get("labels") or {}).get(_GENERATION) or 0)


def _ready(revision: Dict[str, Any]) -> bool:
    conditions = (revision.get("status") or {}).get("conditions") or []
    return any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)


def serving(service: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The entries of the Knative Service that get requests now."""
    return [t for t in (service.get("status") or {}).get("traffic") or [] if t.get("percent")]


def choose(
    service: Dict[str, Any], revisions: List[Dict[str, Any]], wanted: Optional[str] = None
) -> str:
    """The revision to send all the traffic to: ``wanted``, or the one before."""
    ready = {_name(r): _generation(r) for r in revisions if _ready(r)}
    if wanted:
        if wanted not in ready:
            known = ", ".join(sorted(ready, key=lambda name: ready[name])) or "none"
            raise CannotRollBack(f"no ready revision is named {wanted}; ready revisions: {known}")
        return wanted

    current = [t for t in serving(service) if t.get("revisionName") in ready]
    if not current:
        raise CannotRollBack("no ready revision gets the traffic now; name one with --to")
    newest = max(current, key=lambda t: ready[t["revisionName"]])
    created = (service.get("status") or {}).get("latestCreatedRevisionName")
    if newest.get("latestRevision") and created and created != newest["revisionName"]:
        # The last change never became ready: Knative still serves the revision before it,
        # which is the one to keep. One step further back would lose a version that works.
        return newest["revisionName"]
    before = {name: at for name, at in ready.items() if at < ready[newest["revisionName"]]}
    if not before:
        raise CannotRollBack(f"no ready revision is older than {newest['revisionName']}")
    return max(before, key=lambda name: before[name])


def pin(traffic: Optional[List[Dict[str, Any]]], revision: Optional[str]) -> Any:
    """``spec.traffic`` with everything on ``revision``, or on the latest one for ``None``.

    An entry with a tag has an address of its own: it stays, without a share of the traffic.
    """
    tagged = [{**entry, "percent": 0} for entry in traffic or [] if entry.get("tag")]
    if revision:
        return [{"revisionName": revision, "percent": 100}, *tagged]
    # Without tags, no entry at all: the field goes, as in a service that never had it.
    return [{"latestRevision": True, "percent": 100}, *tagged] if tagged else None


def replaced(traffic: Optional[List[Dict[str, Any]]]) -> Optional[List[Dict[str, Any]]]:
    """The entries of ``spec.traffic`` when a rollback loses a split, or ``None``.

    One entry with everything is not a split: this is what a rollback leaves.
    """
    return traffic if len([t for t in traffic or [] if t.get("percent")]) > 1 else None


def moved(service: Dict[str, Any], revision: Optional[str]) -> bool:
    """Whether Knative sends all the traffic to ``revision``, or to the latest for ``None``.

    The revision to keep can serve already, so where the requests go does not tell alone:
    Knative must have been given the new setting, and have read it.
    """

    def there(entries: List[Dict[str, Any]]) -> bool:
        if revision:
            return all(t.get("revisionName") == revision for t in entries)
        return all(t.get("latestRevision") for t in entries)

    status, spec = service.get("status") or {}, service.get("spec") or {}
    if status.get("observedGeneration") != service["metadata"].get("generation"):
        return False
    # Without an entry, Knative follows the latest revision.
    asked = [t for t in spec.get("traffic") or [] if t.get("percent")]
    now = serving(service)
    return there(asked) and there(now) and bool(now) and (bool(asked) or not revision)
