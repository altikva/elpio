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

``DispatcherUpdated`` says whether the dispatcher that runs is the one asked for:
the previous one goes on serving, and the task stays Ready, while a new one starts
or fails to. ``status.dispatcherImage`` is the image of the last dispatcher that was
seen available, so a task at rest does not vouch for an image that never ran. The
operator does not read pods, whose environment can hold the secrets of others, so for
a new one that does not start it gives the command that tells why.
"""

from __future__ import annotations

import base64
import re
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import kopf

from elpio.k8s import ApplyFailed, get_object, merge_object
from elpio.models.task import GROUP, PLURAL, VERSION, TaskSpec
from elpio.operator.common import (
    NAME_TAKEN,
    NameTaken,
    apply_all,
    brief_errors,
    child_ready,
    owner_reference,
    ready_condition,
    ready_reason,
    refuse,
    show_applied,
    show_not_applied,
    show_spec,
)
from elpio.status import condition, merge_conditions, now_rfc3339
from elpio.task import PROGRESS_SECONDS, env_names, malformed_address, render_task, secret_keys

# How long a dispatcher that is starting may leave a task Ready.
_START_SECONDS = 90
# What a connection string carries as is.
_URL_SAFE = re.compile(rb"[A-Za-z0-9._~!*+,;=-]*")

_ROLLOUT = "DispatcherUpdated"
_NOT_WATCHED = "QueueNotWatched"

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


def _image(deployment: Dict[str, Any]) -> str:
    return deployment["spec"]["template"]["spec"]["containers"][0]["image"]


def _shown(status, cond_type: str) -> Dict[str, Any]:
    return next((c for c in status.get("conditions") or [] if c.get("type") == cond_type), {})


def _seconds(since: str, until: str) -> float:
    ends = [datetime.fromisoformat(str(stamp).replace("Z", "+00:00")) for stamp in (since, until)]
    return (ends[1] - ends[0]).total_seconds()


def _counts(deployment: Dict[str, Any]) -> Tuple[bool, int, bool]:
    """Whether the status is about the last change, how many pods of before are left,
    and whether a pod is available."""
    live = deployment.get("status") or {}
    seen = (live.get("observedGeneration") or 0) >= (deployment["metadata"].get("generation") or 0)
    old = (live.get("replicas") or 0) - (live.get("updatedReplicas") or 0)
    return seen, old, bool(live.get("availableReplicas"))


def _rollout(
    name: str, namespace: str, status, running: Optional[str], now: str
) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
    """The last image seen available for the task, and whether it is the one asked for.

    ``running`` is the image known so far: Kubernetes only tells the one it goes to.
    """
    deployment = _own_dispatcher(name, namespace)
    if not deployment:
        return running, None
    image, shown = _image(deployment), _shown(status, _ROLLOUT)
    if not deployment["spec"].get("replicas"):
        message = f"no dispatcher runs, the next one will use {image}"
        if running == image:
            return running, condition(_ROLLOUT, True, reason="Idle", message=message)
        message += ", which has not run for this task yet"
        idle = condition(_ROLLOUT, False, reason="Idle", message=message)
        return running, {**idle, "status": "Unknown"}

    seen, old, up = _counts(deployment)
    if seen and old <= 0 and up:
        return image, condition(_ROLLOUT, True, reason="Updated", message=f"the dispatcher runs {image}")
    if running == image and shown.get("status") != "False" and (old <= 0 or not seen):
        # Woken, with an image that has run: Ready is the one that says if this lasts.
        message = f"the dispatcher runs {image}" if up else f"a dispatcher starts with {image}, which ran before"
        return image, condition(_ROLLOUT, True, reason="Updated", message=message)

    since = shown.get("lastTransitionTime") if shown.get("status") == "False" else None
    since = since or now
    late = seen and any(
        c.get("type") == "Progressing" and c.get("status") == "False"
        for c in (deployment.get("status") or {}).get("conditions") or []
    )
    # Kubernetes does not time a dispatcher woken from zero.
    late = late or (not up and _seconds(since, now) >= PROGRESS_SECONDS)
    if running:
        change = f"goes from {running} to {image}" if running != image else f"{image} is being replaced"
        reason, message = "Replacing", f"the dispatcher {change} since {since}"
    else:
        reason, message = "Starting", f"the dispatcher {image} is starting since {since}"
    if late:
        reason = "ReplacementStuck" if running else "StartStuck"
        # Two pods match while the previous one runs, and kubectl then leaves out the
        # events, which hold the reason, unless it is asked for them.
        message += (
            f"; no progress for {PROGRESS_SECONDS} seconds, "
            f"see kubectl describe pods -n {namespace} -l elpio.io/task={name} --show-events=true"
        )
        if running and up:
            message += ". The previous dispatcher still serves the queue"
    return running, condition(_ROLLOUT, False, reason=reason, message=message)


def _write_rollout(patch, status, running: Optional[str], rollout: Optional[Dict[str, Any]], now: str) -> None:
    known = patch.status["conditions"] if "conditions" in patch.status else status.get("conditions")
    known = [c for c in known or [] if rollout or c.get("type") != _ROLLOUT]
    patch.status["conditions"] = merge_conditions(known, [rollout] if rollout else [], now)
    if running:
        patch.status["dispatcherImage"] = running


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
        # The state stays the same while that dispatcher runs: the timer starts it once.
        if spec.broker.type == "nats":
            return False, _NOT_WATCHED, (
                f"KEDA cannot watch the queue {spec.queue} yet. It reads a consumer that the dispatcher creates "
                f"in NATS, so one dispatcher is started for that. If this lasts, kubectl logs deployment/{name} "
                f"and kubectl describe scaledobject {name} say why; minReplicas set to 1 or more does without KEDA"
            )
        return False, _NOT_WATCHED, (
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


def _start_for_nats(name: str, namespace: str, logger) -> None:
    """Start one dispatcher for a NATS task that rests at zero and that KEDA cannot read.

    KEDA reads the consumer of the queue, which only a dispatcher creates. Without it,
    a recent KEDA reports an error and never starts the first one: the messages would wait
    for ever. While the error lasts KEDA leaves the size alone, so this dispatcher
    stays until the consumer is there, also when NATS comes later; then KEDA stops it.
    """
    scaled = get_object("keda.sh/v1alpha1", "ScaledObject", name, namespace)
    # Neither "Unknown" nor no answer yet: KEDA has looked, and failed.
    if ready_condition(scaled).get("status") != "False":
        return
    deployment = _own_dispatcher(name, namespace)
    if not deployment or deployment["spec"].get("replicas"):
        return
    # With its version: KEDA may have started some since it was read.
    version = deployment["metadata"].get("resourceVersion")
    body = {"metadata": {"resourceVersion": version}, "spec": {"replicas": 1}}
    try:
        merge_object("apps/v1", "Deployment", name, namespace, body)
    except Exception as exc:
        if getattr(exc, "status", None) != 409:
            raise
        return
    logger.info("ElpioTask %s/%s: one dispatcher started to create its consumer in NATS", namespace, name)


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
        patch.status["conditions"] if "conditions" in patch.status else status.get("conditions"),
        [condition("Ready", ready, reason=reason, message=message)],
        now_rfc3339(),
    )


@kopf.on.create(GROUP, VERSION, PLURAL)
@kopf.on.update(GROUP, VERSION, PLURAL)
@kopf.on.resume(GROUP, VERSION, PLURAL)
@brief_errors
def reconcile_task(spec, meta, name, namespace, patch, logger, status, body, **_):
    parsed = TaskSpec.from_cr(dict(spec))
    owner = owner_reference("ElpioTask", name, meta["uid"])
    running = status.get("dispatcherImage")
    before = _own_dispatcher(name, namespace)
    if before and not running:
        # Not written by 0.2.0: once the new one is applied, nothing tells it anymore.
        seen, old, up = _counts(before)
        if seen and old <= 0 and up:
            running = _image(before)

    objects = [] if malformed_address(parsed) else render_task(name, namespace, parsed, owner=owner)
    try:
        apply_all(objects, logger, "task child")
    except NameTaken as exc:
        raise refuse(exc, status, patch, body) from exc
    except ApplyFailed as exc:
        raise show_not_applied(exc, status, patch, body) from exc
    after = _own_dispatcher(name, namespace)
    if before and after and before["spec"]["template"] != after["spec"]["template"]:
        # Another replacement begins, even if the last one was not over: so does its time.
        kept = [c for c in status.get("conditions") or [] if c.get("type") != _ROLLOUT]
        status = {**status, "conditions": kept}

    patch.status["queue"] = parsed.queue
    patch.status["scheduled"] = bool(parsed.schedule)
    patch.status["observedGeneration"] = meta.get("generation")
    _write_state(patch, status, _task_state(name, namespace, parsed, bool(status.get("ready"))))
    _tell_unverified(patch, status, parsed, body)
    now = now_rfc3339()
    _write_rollout(patch, status, *_rollout(name, namespace, status, running, now), now)
    if objects:
        show_applied(patch, status)
    else:
        show_spec(patch, status, False, "InvalidAddress", "broker.address must be one server: see Ready")
    return {"queue": parsed.queue, "objects": len(objects)}


@kopf.timer(GROUP, VERSION, PLURAL, interval=15.0)
@brief_errors
def settle_task(spec, status, name, namespace, patch, logger, body, **_):
    """Follow the Secrets, KEDA and the dispatcher, which change on their own."""
    if ready_reason(status) == NAME_TAKEN:
        # The objects of that name are not ours: only reconcile can lift this.
        return
    now, running = now_rfc3339(), status.get("dispatcherImage")
    image, rollout = _rollout(name, namespace, status, running, now)
    known = _shown(status, _ROLLOUT)
    if rollout and (image != running or {**known, **rollout} != known):
        _write_rollout(patch, status, image, rollout, now)
    if rollout and rollout["reason"] != known.get("reason"):
        # Neither a task that did not have the condition yet nor one that wakes has changed.
        done = image != running or known.get("status") == "False"
        if rollout["reason"] == "Updated" and known and done:
            kopf.event(body, type="Normal", reason=_ROLLOUT, message=rollout["message"])
        elif rollout["reason"].endswith("Stuck"):
            kopf.warn(body, reason=rollout["reason"], message=rollout["message"])

    parsed = TaskSpec.from_cr(dict(spec))
    state = _task_state(name, namespace, parsed, bool(status.get("ready")))
    ready, reason, message = state
    known = _shown(status, "Ready")
    if (ready, reason, message) == (status.get("ready"), known.get("reason"), known.get("message")):
        # Seen twice in a row: not an error of a moment.
        if reason == _NOT_WATCHED and parsed.broker.type == "nats":
            _start_for_nats(name, namespace, logger)
        return
    logger.info("ElpioTask %s/%s: %s", namespace, name, reason)
    _write_state(patch, status, state)
    kopf.event(body, type="Normal" if ready else "Warning", reason="Ready" if ready else reason, message=message)
