# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2027-01-01
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2027 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: ``scaling.startOnDeploy``: start each version once with the KEDA engine.

"""``scaling.startOnDeploy``: start each version of a service once, with the KEDA engine.

The autoscaler is given a minimum of one pod until a pod is ready, or for ten minutes at most,
then its minimum of zero again. Two fields of the status say where that is, so that an operator
that starts again neither forgets a start nor makes a second one:

- ``triedPodSpec``: a hash of the part of the spec that makes the pod, for the last version
  that was started;
- ``startingSince``: when the start began, while the autoscaler keeps one pod for it.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Mapping, Optional

from elpio.k8s import merge_object
from elpio.models.service import ElpioServiceSpec
from elpio.operator.pods import NOT_STARTED
from elpio.status import now_rfc3339

# A service that needs longer than this is put to sleep before it is ready.
LONGEST = timedelta(minutes=10)

# What makes the pod, in the words of the spec and not of the Deployment: a version of the
# operator that writes its Deployments in another way must not start every service.
_POD = {
    "image", "port", "env", "envFrom", "resources", "readinessProbe", "serviceAccount", "unprivileged",
}  # fmt: skip


def pod_hash(spec: ElpioServiceSpec) -> str:
    """The same for two specs that make the same pod. A field left at its default does not count."""
    fields = spec.model_dump(mode="json", include=_POD, exclude_defaults=True)
    return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()[:16]


def wanted(spec: ElpioServiceSpec, engine_name: str) -> bool:
    """Whether the service asks for it, and can be at zero at all."""
    scaling = spec.scaling
    return scaling.startOnDeploy and engine_name == "keda" and not scaling.minScale and scaling.metric != "cpu"


def starting_since(
    spec: ElpioServiceSpec,
    engine_name: str,
    status: Mapping[str, Any],
    reason: Optional[str],
    same_spec: bool,
) -> Optional[str]:
    """When the start of this version began, or ``None`` when it needs none, or has had it.

    ``reason`` is the one of the ``Ready`` condition shown until now.
    """
    if not wanted(spec, engine_name):
        return None
    if status.get("triedPodSpec") != pod_hash(spec):
        return now_rfc3339()
    if status.get("startingSince"):
        return status["startingSince"]
    # The option was turned on for a service of which no pod was seen since its last change.
    return now_rfc3339() if reason == NOT_STARTED and not same_spec else None


def keep_one_pod(objects: List[Dict[str, Any]]) -> None:
    """Ask the autoscaler for a pod without waiting for a request."""
    for obj in objects:
        if obj["kind"] == "ScaledObject":
            obj["spec"]["minReplicaCount"] = 1


def let_sleep(name: str, namespace: str) -> None:
    """Give the autoscaler its minimum of zero again."""
    try:
        merge_object("keda.sh/v1alpha1", "ScaledObject", name, namespace, {"spec": {"minReplicaCount": 0}})
    except Exception as exc:
        # Deleted by hand: it keeps no pod.
        if getattr(exc, "status", None) != 404:
            raise


def too_long(since: str) -> bool:
    """Whether the start that began at ``since`` had all the time it can have."""
    return datetime.now(timezone.utc) - datetime.fromisoformat(since.replace("Z", "+00:00")) >= LONGEST
