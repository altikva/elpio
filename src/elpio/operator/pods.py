# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Whether the pods of a Deployment start, for the ``Ready`` condition.

"""Whether the pods of a service on the KEDA engine start.

The autoscaler is ready whatever the image is worth, and a service at zero has no pod to look
at. So the ``Ready`` condition keeps what was last seen: ``NotStarted`` until a pod of the
current version runs, ``Reconciled`` after that, asleep or not, and ``PodCannotStart`` when
its pods do not start, until one does or until the spec changes. With ``scaling.startOnDeploy``,
``Starting`` takes the place of ``NotStarted``.

Knative starts each version once before it says that it is ready, so there the pods are only read
to say why a version does not start.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from elpio.k8s import get_object, list_objects
from elpio.status import condition

STARTED = "Reconciled"
NOT_STARTED = "NotStarted"
STARTING = "Starting"
CANNOT_START = "PodCannotStart"

# A container waits for these in a normal start.
_USUAL = ("", "ContainerCreating", "PodInitializing")

# How long a pod can wait for a node, or run without being ready, before the state says so. The
# autoscaler takes the pod away five minutes after the last request: a longer wait would never end.
PATIENCE = timedelta(minutes=3)


def _pods(selector: str, namespace: str) -> List[Dict[str, Any]]:
    try:
        return list_objects("v1", "Pod", namespace, selector)
    except Exception as exc:
        if getattr(exc, "status", None) != 403:
            raise
        # A role of an earlier version, or one that the administrator wrote.
        return []


def _why_stuck(pods: List[Dict[str, Any]], image: str) -> Optional[str]:
    """Why one of these pods does not start, or ``None`` if nothing says so."""
    for pod in pods:
        status = pod.get("status") or {}
        since = {c["type"]: c.get("lastTransitionTime") for c in status.get("conditions") or [] if c["status"] == "False"}
        if _too_long(since.get("PodScheduled")):
            # The message of the scheduler describes the nodes, which a tenant has no right to read.
            return f"its pod does not start: no node has taken it for more than {_minutes()}, image {image}"
        states = [container.get("state") or {} for container in status.get("containerStatuses") or []]
        # All of them first: next to a container that cannot start, the proxy of Knative runs.
        for waiting in (state.get("waiting") or {} for state in states):
            if waiting.get("reason", "") not in _USUAL:
                return f"its pod does not start: {waiting['reason']}{_detail(waiting)}, image {image}"
        for state in states:
            # "Ready" is false from the creation of the pod, so the pull of the image counts in it.
            # The container can also have run well for days before its probe fails.
            started = (state.get("running") or {}).get("startedAt")
            if _too_long(started) and _too_long(since.get("Ready")):
                return (
                    f"its pod is not ready: it has been running for more than {_minutes()}, "
                    f"and its readiness probe does not pass, image {image}"
                )
    return None


def _detail(waiting: Dict[str, Any]) -> str:
    """What Kubernetes says of a container that it refuses to create: an image that runs as root, a
    Secret that is missing. The name of the pod, at the end, changes at each attempt."""
    if waiting["reason"] != "CreateContainerConfigError" or not waiting.get("message"):
        return ""
    return f" ({waiting['message'].split(' (pod: ')[0]})"


def _minutes() -> str:
    return f"{int(PATIENCE.total_seconds() // 60)} minutes"


def _too_long(since: Optional[str]) -> bool:
    if not since:
        return False
    return datetime.now(timezone.utc) - datetime.fromisoformat(str(since).replace("Z", "+00:00")) >= PATIENCE


def revision_condition(
    child: Optional[Dict[str, Any]], namespace: str, image: str, shown: Optional[Dict[str, Any]]
) -> Optional[Dict[str, Any]]:
    """The ``Ready`` condition when the last revision of a Knative service does not start.

    ``None`` when nothing says so. Knative itself can wait for minutes before it gives the reason.
    """
    status = (child or {}).get("status") or {}
    last, serving = status.get("latestCreatedRevisionName"), status.get("latestReadyRevisionName")
    current = status.get("observedGeneration", 0) >= ((child or {}).get("metadata") or {}).get("generation", 0)
    if not last or last == serving or not current:
        return None
    if (shown or {}).get("reason") == CANNOT_START:
        # Between two attempts, or once Knative has given up and taken the pod away.
        return shown
    why = _why_stuck(_pods(f"serving.knative.dev/revision={last}", namespace), image)
    if not why:
        return None
    before = ". The version before still answers" if serving else ""
    return condition("Ready", False, reason=CANNOT_START, message=f"{why}{before}")


def start_condition(
    name: str, namespace: str, shown: Optional[Dict[str, Any]], engine_name: str, starting: bool = False
) -> Dict[str, Any]:
    """The ``Ready`` condition of a service whose autoscaler is ready.

    ``shown`` is the condition that the service has for the same spec, if any. ``starting`` is
    for a version that is being started without waiting for a request.
    """
    shown = shown or {}
    served = f"served by the {engine_name} engine"
    deployment = get_object("apps/v1", "Deployment", name, namespace) or {}
    status = deployment.get("status") or {}
    seen = status.get("observedGeneration", 0) >= (deployment.get("metadata") or {}).get("generation", 0)
    pods, available = status.get("replicas") or 0, status.get("availableReplicas") or 0
    if seen and available and status.get("updatedReplicas") == pods:
        return condition("Ready", True, reason=STARTED, message=served)
    if seen and pods and shown.get("reason") != CANNOT_START:
        image = deployment["spec"]["template"]["spec"]["containers"][0]["image"]
        # During an update, the pods of the version before are there too.
        current = [
            pod
            for pod in _pods(f"elpio.io/service={name}", namespace)
            if pod["spec"]["containers"][0].get("image") == image
        ]
        why = _why_stuck(current, image)
        if why:
            before = ". The version before still answers" if available else ""
            return condition("Ready", False, reason=CANNOT_START, message=f"{why}{before}")
    if shown.get("reason") in (STARTED, CANNOT_START):
        # Asleep, on its way, or between two attempts of Kubernetes: nothing new.
        return {key: value for key, value in shown.items() if key != "lastTransitionTime"}
    if starting:
        before = ". The version before still answers" if available else ""
        return condition("Ready", False, reason=STARTING, message=f"this version is starting{before}")
    return condition(
        "Ready",
        True,
        reason=NOT_STARTED,
        message=f"{served}; no pod has started since the last change: "
        "an image that does not work shows at the first request",
    )
