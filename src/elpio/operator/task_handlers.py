# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: kopf handlers for ``ElpioTask``.

"""kopf handlers for ``ElpioTask``.

Render the dispatcher Deployment + KEDA ScaledObject (+ CronJob when scheduled),
own them, and server-side apply. Same declarative model as the other handlers.

``Ready`` says whether a message put in the queue would be handled: the Secrets
are there, KEDA can watch the queue of a task that rests at zero, and the
dispatcher stays up. No message carries a value read from a Secret.
"""

from __future__ import annotations

import base64
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import kopf

from elpio.k8s import get_object
from elpio.models.task import GROUP, PLURAL, VERSION, TaskSpec
from elpio.operator.common import (
    NAME_TAKEN,
    NameTaken,
    apply_all,
    child_ready,
    owner_reference,
    ready_reason,
    refuse,
)
from elpio.status import condition, merge_conditions, now_rfc3339
from elpio.task import dispatcher_image, env_names, malformed_address, render_task, secret_keys

# How long a dispatcher that is starting may leave a task Ready.
_START_SECONDS = 90
# What a connection string carries as is.
_URL_SAFE = re.compile(rb"[A-Za-z0-9._~!*+,;=-]*")

State = Tuple[bool, str, str]


def _secrets_state(namespace: str, spec: TaskSpec) -> Optional[State]:
    """What is missing from the Secrets the task names, or ``None``."""
    auth = spec.broker.auth
    if env_names(spec) and not auth.secretName:
        return False, "SecretNotNamed", "broker.auth.secretName must name the Secret that holds " + ", ".join(
            env_names(spec)
        )
    for secret_name, keys in secret_keys(spec).items():
        secret = get_object("v1", "Secret", secret_name, namespace)
        if secret is None:
            return False, "SecretNotFound", f"no Secret {secret_name} in the namespace {namespace}"
        data = secret.get("data") or {}
        missing = [key for key in keys if not data.get(key)]
        if missing:
            return False, "SecretKeyMissing", f"the Secret {secret_name} has no value for: {', '.join(missing)}"
        if spec.minReplicas > 0 or spec.broker.type != "rabbitmq" or secret_name != auth.secretName:
            continue
        for key in filter(None, (auth.usernameEnv, auth.passwordEnv)):
            if not _URL_SAFE.fullmatch(base64.b64decode(data[key])):
                return False, "UnsupportedCredentials", (
                    f"KEDA cannot use the key {key} of the Secret {secret_name}: RabbitMQ credentials go in a "
                    "URL, so use letters, digits and ._~!*+,;=- only, or set minReplicas to 1 or more"
                )
    return None


def _own_dispatcher(name: str, namespace: str) -> Optional[Dict[str, Any]]:
    """The dispatcher that runs for the task, and no other Deployment of its name."""
    found = get_object("apps/v1", "Deployment", name, namespace) or {}
    labels = (found.get("metadata") or {}).get("labels") or {}
    return found if labels.get("elpio.io/task") == name else None


def _available(deployment: Optional[Dict[str, Any]], was_ready: bool) -> bool:
    """Whether the dispatcher runs, when at least one is asked for."""
    if not deployment:
        return False
    if not (deployment.get("spec") or {}).get("replicas"):
        return True
    status = deployment.get("status") or {}
    if status.get("availableReplicas"):
        return True
    # Woken from zero a moment ago: not a reason to call the task broken.
    for cond in status.get("conditions") or []:
        if cond.get("type") == "Available" and cond.get("lastTransitionTime"):
            since = datetime.fromisoformat(str(cond["lastTransitionTime"]).replace("Z", "+00:00"))
            return was_ready and (datetime.now(timezone.utc) - since).total_seconds() < _START_SECONDS
    return was_ready


def _task_state(name: str, namespace: str, spec: TaskSpec, was_ready: bool) -> State:
    if malformed_address(spec):
        message = (
            "broker.address must be one server, as host:port; for NATS the port can be left out, "
            "and a scheme and a user are accepted. Until it is corrected, no change to this task is applied"
        )
        # Not removed: its queue may still hold messages.
        if _own_dispatcher(name, namespace):
            message += ", and its dispatcher still reads the queue at its previous address"
        return False, "InvalidAddress", message
    missing = _secrets_state(namespace, spec)
    if missing:
        return missing
    if spec.minReplicas == 0 and not child_ready(
        get_object("keda.sh/v1alpha1", "ScaledObject", name, namespace)
    ):
        return False, "QueueNotWatched", (
            f"KEDA cannot watch the queue {spec.queue} yet, so no dispatcher starts. If this lasts, "
            f"kubectl describe scaledobject {name} says why; minReplicas set to 1 or more does without KEDA"
        )
    if not _available(get_object("apps/v1", "Deployment", name, namespace), was_ready):
        return False, "DispatcherNotRunning", (
            f"the dispatcher does not stay up: see kubectl logs deployment/{name}"
        )
    message = f"dispatcher on queue {spec.queue}"
    auth = spec.broker.auth
    if spec.broker.type == "rabbitmq" and not (auth.username or env_names(spec)):
        message += "; broker.auth is not set, so RabbitMQ gets its default account, guest"
    return True, "Reconciled", message


def _tell_unverified(patch, status, spec: TaskSpec, body) -> None:
    """Show a task that trusts any server: a condition, and one event."""
    kind, tls = "BrokerVerified", spec.broker.tls
    known = [c for c in patch.status["conditions"] if c.get("type") != kind]
    if tls.enabled and tls.insecureSkipVerify:
        message = (
            "broker.tls.insecureSkipVerify is set: the certificate of the broker is not verified, "
            "so another server could take its place and read the credentials"
        )
        told = condition(kind, False, reason="InsecureSkipVerify", message=message)
        if not any(c.get("type") == kind for c in status.get("conditions") or []):
            kopf.warn(body, reason="InsecureSkipVerify", message=message)
        known = merge_conditions(status.get("conditions"), [*known, told], now_rfc3339())
    patch.status["conditions"] = known


def _write_state(patch, status, state: State) -> None:
    ready, reason, message = state
    patch.status["ready"] = ready
    patch.status["conditions"] = merge_conditions(
        status.get("conditions"),
        [condition("Ready", ready, reason=reason, message=message)],
        now_rfc3339(),
    )


@kopf.on.create(GROUP, VERSION, PLURAL)
@kopf.on.update(GROUP, VERSION, PLURAL)
@kopf.on.resume(GROUP, VERSION, PLURAL)
def reconcile_task(spec, meta, name, namespace, patch, logger, status, body, **_):
    parsed = TaskSpec.from_cr(dict(spec))
    owner = owner_reference("ElpioTask", name, meta["uid"])

    objects = [] if malformed_address(parsed) else render_task(name, namespace, parsed, owner=owner)
    try:
        apply_all(objects, logger, "task child")
    except NameTaken as exc:
        raise refuse(exc, status, patch, body) from exc

    patch.status["queue"] = parsed.queue
    patch.status["scheduled"] = bool(parsed.schedule)
    patch.status["observedGeneration"] = meta.get("generation")
    if objects:
        patch.status["dispatcherImage"] = dispatcher_image(parsed)
    elif kept := _own_dispatcher(name, namespace):
        patch.status["dispatcherImage"] = kept["spec"]["template"]["spec"]["containers"][0]["image"]
    _write_state(patch, status, _task_state(name, namespace, parsed, bool(status.get("ready"))))
    _tell_unverified(patch, status, parsed, body)
    return {"queue": parsed.queue, "objects": len(objects)}


@kopf.timer(GROUP, VERSION, PLURAL, interval=15.0)
def settle_task(spec, status, name, namespace, patch, logger, body, **_):
    """Follow the Secrets, KEDA and the dispatcher, which change on their own."""
    if ready_reason(status) == NAME_TAKEN:
        # The objects of that name are not ours: only reconcile can lift this.
        return
    state = _task_state(name, namespace, TaskSpec.from_cr(dict(spec)), bool(status.get("ready")))
    ready, reason, message = state
    known = next((c for c in status.get("conditions") or [] if c.get("type") == "Ready"), {})
    if (ready, reason, message) == (status.get("ready"), known.get("reason"), known.get("message")):
        return
    logger.info("ElpioTask %s/%s: %s", namespace, name, reason)
    _write_state(patch, status, state)
    kopf.event(body, type="Normal" if ready else "Warning", reason="Ready" if ready else reason, message=message)
