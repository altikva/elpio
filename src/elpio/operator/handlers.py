# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: kopf handlers for ``ElpioService``.

"""kopf handlers for ``ElpioService``.

Reconciliation is declarative: parse the CR spec, render engine objects, and
server-side apply them with the ElpioService as their owner — so Kubernetes
garbage-collects the children when the ElpioService is deleted (no explicit
teardown handler needed). This is a declarative operator model: continuous
reconciliation rather than one-shot, imperative ``kubectl apply``.

``Ready`` mirrors the rendered child's own readiness rather than being set
optimistically: the apply only kicks the engine, so right after it the Knative
Service / KEDA autoscaler is still progressing. ``reconcile`` reports ``Ready``
only once the child says so, and ``settle_service`` re-checks on a timer until
it converges.

A custom domain has its own condition, ``DomainReady``: the service can answer at
its own address while its domain does not.
"""

from __future__ import annotations

import time
from functools import partial
from typing import Any, Dict, List, Optional, Tuple

import kopf

from elpio.engines.base import ServingEngine, get_engine
from elpio.engines.keda import HTTP_ADD_ON, measures_requests
from elpio.k8s import ApplyFailed, get_object, list_objects, read_object
from elpio.models.service import GROUP, PLURAL, VERSION, ElpioServiceSpec
from elpio.operator import metrics
from elpio.operator.autoscalers import AutoscalerHeld, show_held, take_over_autoscaler
from elpio.operator.common import (
    NAME_TAKEN,
    NameTaken,
    apply_all,
    brief_errors,
    child_ready,
    owner_reference,
    owner_uids,
    ready_condition,
    ready_reason,
    refuse,
    release_secret,
    remove_stale,
    show_applied,
    show_not_applied,
)
from elpio.operator.first_start import (
    LONGEST,
    keep_one_pod,
    let_sleep,
    pod_hash,
    starting_since,
    too_long,
    wanted,
)
from elpio.operator.pods import CANNOT_START, STARTED, STARTING, revision_condition, start_condition
from elpio.status import condition, merge_conditions, now_rfc3339


def _primary_child_ref(engine: ServingEngine, spec: ElpioServiceSpec) -> Tuple[str, str]:
    """``(api_version, kind)`` of the child whose readiness gates ``Ready``.

    Knative serves through a single ``Service``; KEDA scales the Deployment through a
    ``ScaledObject``. Each exposes a ``Ready`` condition we can read back.
    """
    if engine.name == "keda":
        return "keda.sh/v1alpha1", "ScaledObject"
    return "serving.knative.dev/v1", "Service"


def _serves(child: Optional[Dict[str, Any]]) -> bool:
    """Whether the primary child is ready, and KEDA knows the load that is to wake it."""
    return child_ready(child) and measures_requests(child or {})


def _secret_conflict(certificate: Dict[str, Any], namespace: str) -> Optional[Dict[str, Any]]:
    """Say which ``Certificate`` of someone else keeps this one from being issued.

    cert-manager issues for one of them only, and does not always say so on the other.
    """
    secret = (certificate.get("spec") or {}).get("secretName")
    if not secret:
        return None
    for other in list_objects(certificate["apiVersion"], "Certificate", namespace, ""):
        if (other.get("spec") or {}).get("secretName") != secret:
            continue
        if owner_uids(other) & owner_uids(certificate):
            continue
        message = (
            f"the Certificate {other['metadata']['name']}, which this service did not make, "
            f"uses the same Secret {secret}: give it another secretName, or remove it"
        )
        return {"status": "False", "reason": "SecretInUse", "message": message}
    return None


def _issuer_problem(certificate: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Say why the issuer does not sign this ``Certificate``.

    cert-manager only tells on the ``CertificateRequest`` that an issuer is missing or not
    ready: the ``Certificate`` says that it is being issued, for as long as it takes. The
    domain can still answer with its previous certificate, until that one expires.
    """
    ref = (certificate.get("spec") or {}).get("issuerRef") or {}
    if ref.get("kind") == "ClusterIssuer":
        name = ref.get("name")
        try:
            issuer = read_object(
                {"apiVersion": certificate["apiVersion"], "kind": "ClusterIssuer", "metadata": {"name": name}}
            )
        except Exception as exc:
            if getattr(exc, "status", None) != 403:
                raise
            # A role of an earlier version, or one that the administrator wrote: cert-manager
            # still says that the certificate is not ready.
        else:
            if issuer is None:
                message = f"the ClusterIssuer {name} does not exist: create it, or name another one"
                return {"status": "False", "reason": "IssuerNotFound", "message": message}
            ready = ready_condition(issuer)
            if ready.get("status") != "True":
                # Its message stays out: it can name a server, an account or a Secret of the
                # platform, and anyone who reads the service would see it.
                why = ready.get("reason") or "no status yet"
                message = f"the ClusterIssuer {name} is not ready: {why}, see kubectl describe clusterissuer {name}"
                return {"status": "False", "reason": "IssuerNotReady", "message": message}
    for shown in (certificate.get("status") or {}).get("conditions") or []:
        if (shown.get("type"), shown.get("status")) == ("Issuing", "False") and shown.get("reason") != "Issued":
            return {**shown, "reason": shown.get("reason") or "Failed"}
    return None


def _domain_condition(
    engine: ServingEngine, spec: ElpioServiceSpec, namespace: str
) -> Optional[Dict[str, Any]]:
    """The ``DomainReady`` condition, or ``None`` when there is nothing to say of a domain.

    An engine that makes no object for the domain cannot serve it in HTTPS: asked to, it
    says so here, and the service goes on in HTTP.

    It carries the reason and the words of Knative or cert-manager, or names the
    ``Certificate`` of someone else that takes the Secret of this one, or the issuer
    that is missing or not ready. The reason is
    the one of the first object that failed, else of the first that is not ready;
    the message tells about each object that is not ready.
    """
    refs = engine.domain_refs(spec)
    if not refs:
        host = spec.ingress.host
        if not (host and spec.ingress.tls):
            return None
        return condition(
            "DomainReady",
            False,
            reason="TlsNotSupported",
            message=f"{host} is not served in HTTPS: the {engine.name} engine makes no certificate. "
            "Set ingress.tls to false, and put an ingress that has the certificate in front",
        )
    waiting = []
    for api_version, kind, name in refs:
        ref = {"apiVersion": api_version, "kind": kind, "metadata": {"name": name, "namespace": namespace}}
        live = read_object(ref)
        ready = ready_condition(live)
        if ready.get("status") != "True":
            if live and kind == "Certificate":
                live = {**ref, **live}
                ready = _secret_conflict(live, namespace) or _issuer_problem(live) or ready
            waiting.append((kind, name, ready))
    if not waiting:
        return condition("DomainReady", True, message=f"{refs[0][2]} is served")
    failed = [ready for _, _, ready in waiting if ready.get("status") == "False"]
    first = (failed or [ready for _, _, ready in waiting])[0]
    return condition(
        "DomainReady",
        False,
        reason=first.get("reason") or "Progressing",
        message="; ".join(
            f"{kind} {name}: {ready.get('message') or ready.get('reason') or 'not ready yet'}"
            for kind, name, ready in waiting
        ),
    )


def _url(
    engine: ServingEngine, spec: ElpioServiceSpec, name: str, namespace: str, domain: Optional[Dict[str, Any]]
) -> Optional[str]:
    """The domain once it is served, in HTTPS only if it has its certificate, else the address of the engine."""
    if domain and domain["status"] == "True":
        return f"{'https' if spec.ingress.tls else 'http'}://{spec.ingress.host}"
    return engine.url_for(name, namespace, spec)


def _ready_state(
    engine: ServingEngine,
    spec: ElpioServiceSpec,
    name: str,
    namespace: str,
    shown: Optional[Dict[str, Any]],
    starting: bool = False,
) -> Dict[str, Any]:
    """The ``Ready`` condition, from the child of the engine and from the pods."""
    api_version, kind = _primary_child_ref(engine, spec)
    child = get_object(api_version, kind, name, namespace)
    if not _serves(child):
        stuck = revision_condition(child, namespace, str(spec.image), shown) if engine.name == "knative" else None
        return stuck or condition(
            "Ready", False, reason="Progressing", message=f"waiting for the {engine.name} child to become Ready"
        )
    if engine.name == "keda":
        # Knative tries each version once before it says that it is ready.
        return start_condition(name, namespace, shown, engine.name, starting)
    return condition("Ready", True, reason="Reconciled", message=f"served by the {engine.name} engine")


def _merged(status, update: Dict[str, Any], domain: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    # A service that has no domain any more must not keep the old condition.
    existing = [c for c in status.get("conditions") or [] if domain or c.get("type") != "DomainReady"]
    return merge_conditions(existing, [update, domain] if domain else [update], now_rfc3339())


def _about_keda(exc: ApplyFailed, spec: ElpioServiceSpec, name: str, namespace: str) -> str:
    """What a refused object of KEDA means for the service, and the usual cause."""
    if exc.kind in ("InterceptorRoute", "CustomResourceDefinition"):
        if exc.reason == "KindNotInstalled":
            return (
                f"The KEDA HTTP add-on has to be {HTTP_ADD_ON} or later. What runs goes on with "
                "its previous objects. "
            )
        if exc.reason in ("Forbidden", "HTTP403"):
            return (
                "The operator needs the rights that come with its version: apply its chart or its "
                "manifests. What runs goes on with its previous objects. "
            )
    if exc.kind != "ScaledObject":
        return ""
    said, cpu = "", spec.scaling.metric == "cpu"
    wanted = {"name": name, "namespace": namespace}
    try:
        live = read_object({"apiVersion": "keda.sh/v1alpha1", "kind": exc.kind, "metadata": wanted})
        if not live:
            said = "The service has no autoscaler: its number of pods does not follow the load. "
        elif cpu != any(t.get("type") == "cpu" for t in live["spec"]["triggers"]):
            said = "Its autoscaler still follows the previous metric. "
    except Exception:
        # Not known: say nothing about it.
        said = ""
    resources = spec.resources
    # Kubernetes takes a limit for the request that is not written.
    asked = resources and (resources.requests, resources.limits) or ()
    if cpu and not any(units and units.cpu for units in asked):
        said += "The cpu metric needs resources.requests.cpu. "
    return said


def _shown(status, kind: str) -> Optional[Dict[str, Any]]:
    """The condition ``kind`` of a status, without its timestamp."""
    for cond in status.get("conditions") or []:
        if cond.get("type") == kind:
            return {key: value for key, value in cond.items() if key != "lastTransitionTime"}
    return None


@kopf.on.startup()
def start_observability(logger, **_):
    """Start the Prometheus metrics exporter when ``ELPIO_METRICS`` is set."""
    if metrics.start_metrics_server():
        logger.info("elpio metrics exporter started")


@kopf.on.create(GROUP, VERSION, PLURAL)
@kopf.on.update(GROUP, VERSION, PLURAL)
@kopf.on.resume(GROUP, VERSION, PLURAL)
@brief_errors
def reconcile(spec, meta, name, namespace, patch, logger, status, body, **_):
    started = time.monotonic()
    try:
        parsed = ElpioServiceSpec.from_cr(dict(spec))
        engine = get_engine()
        owner = owner_reference("ElpioService", name, meta["uid"])

        objects = engine.render(name, namespace, parsed, owner=owner)
        mine = {
            "namespace": namespace,
            "label_selector": f"elpio.io/service={name}",
            "uid": meta["uid"],
            "logger": logger,
        }
        # What was seen of the pods of another spec says nothing of this one.
        shown, same = _shown(status, "Ready"), status.get("observedGeneration") == meta.get("generation")
        since = starting_since(parsed, engine.name, status, (shown or {}).get("reason"), same)
        if since or status.get("startingSince"):
            # Before the apply: one that fails half way must not keep a pod for ever.
            patch.status["startingSince"] = since
        if since:
            keep_one_pod(objects)
        if engine.name == "keda":
            take_over_autoscaler(objects, logger)
        apply_all(objects, logger, f"{engine.name} engine", before=partial(release_secret, **mine))
        remove_stale(engine.replaceable, objects, **mine)

        if wanted(parsed, engine.name) and status.get("triedPodSpec") == pod_hash(parsed):
            # Another spec, and the same pod: it is not started again, so what was seen of it stays.
            same = True
        state = _ready_state(engine, parsed, name, namespace, shown if same else None, bool(since))
        ready = state["status"] == "True"
        domain = _domain_condition(engine, parsed, namespace)

        patch.status["engine"] = engine.name
        patch.status["url"] = _url(engine, parsed, name, namespace, domain)
        patch.status["observedGeneration"] = meta.get("generation")
        patch.status["ready"] = ready
        patch.status["conditions"] = _merged(status, state, domain)
        if since or (engine.name == "keda" and state["reason"] == STARTED):
            patch.status["triedPodSpec"] = pod_hash(parsed)
        show_applied(patch, status)
    except ApplyFailed as exc:
        metrics.record_reconcile("ElpioService", "error", time.monotonic() - started)
        more = _about_keda(exc, parsed, name, namespace) if engine.name == "keda" else ""
        raise show_not_applied(exc, status, patch, body, more) from exc
    except AutoscalerHeld as exc:
        metrics.record_reconcile("ElpioService", "error", time.monotonic() - started)
        raise show_held(exc, status, patch, body) from exc
    except NameTaken as exc:
        metrics.record_reconcile("ElpioService", "error", time.monotonic() - started)
        raise refuse(exc, status, patch, body) from exc
    except Exception as exc:
        metrics.record_reconcile("ElpioService", "error", time.monotonic() - started)
        kopf.warn(body, reason="ReconcileFailed", message=f"reconcile failed: {type(exc).__name__}")
        raise

    metrics.record_reconcile("ElpioService", "success", time.monotonic() - started)
    kopf.event(
        body,
        type="Normal",
        reason="Reconciled",
        message=f"served by the {engine.name} engine (ready={ready})",
    )
    return {"engine": engine.name, "objects": len(objects), "ready": ready}


@kopf.timer(GROUP, VERSION, PLURAL, interval=15.0)
@brief_errors
def settle_service(spec, status, name, namespace, patch, logger, body, **_):
    """Re-check the rendered child and converge ``Ready`` as it comes up."""
    if ready_reason(status) == NAME_TAKEN:
        # The child of that name is not ours: only reconcile can lift this.
        return
    parsed = ElpioServiceSpec.from_cr(dict(spec))
    engine = get_engine()
    before = _shown(status, "Ready")
    since = status.get("startingSince")
    state = _ready_state(engine, parsed, name, namespace, before, bool(since))
    # Until reconcile has seen the last spec, the pods are those of the one before.
    current = status.get("observedGeneration") == (body.get("metadata") or {}).get("generation")
    if since and ((current and state["reason"] == STARTED) or too_long(since)):
        let_sleep(name, namespace)
        patch.status["startingSince"] = None
        logger.info("ElpioService %s/%s first start is over: %s", namespace, name, state["reason"])
        if state["reason"] == STARTING:
            minutes = int(LONGEST.total_seconds() // 60)
            state = condition(
                "Ready", False, reason=CANNOT_START, message=f"no pod of this version was ready within {minutes} minutes"
            )
    tried = pod_hash(parsed)
    if engine.name == "keda" and current and state["reason"] == STARTED and status.get("triedPodSpec") != tried:
        patch.status["triedPodSpec"] = tried
    ready = state["status"] == "True"

    domain = _domain_condition(engine, parsed, namespace)
    shown = _shown(status, "DomainReady")

    url = _url(engine, parsed, name, namespace, domain)
    if url != status.get("url"):
        patch.status["url"] = url

    turned = ready != status.get("ready")
    stuck = state["reason"] == CANNOT_START
    started = (engine.name == "keda" or stuck) and state["reason"] != (before or {}).get("reason")
    if not turned and not started and domain == shown:
        return
    patch.status["conditions"] = _merged(status, state, domain)
    if turned or (started and stuck):
        kind = _primary_child_ref(engine, parsed)[1]
        logger.info("ElpioService %s/%s child %s readiness -> %s", namespace, name, kind, ready)
        patch.status["ready"] = ready
        kopf.event(
            body,
            type="Normal" if ready else "Warning",
            reason="Ready" if ready else state["reason"],
            message=state["message"] if stuck else f"{kind} readiness -> {ready}",
        )
    if domain and (shown is None or domain["status"] != shown.get("status")):
        logger.info("ElpioService %s/%s domain ready -> %s", namespace, name, domain["status"])
        served = domain["status"] == "True"
        kopf.event(
            body,
            type="Normal" if served else "Warning",
            reason="DomainReady" if served else "DomainNotReady",
            message=domain["message"],
        )


@kopf.on.delete(GROUP, VERSION, PLURAL)
def on_delete(name, namespace, logger, **_):
    # Children are garbage-collected via ownerReferences; just log intent.
    logger.info("deleting ElpioService %s/%s (children GC via owner refs)", namespace, name)


# Importing these modules registers their kopf handlers when the operator loads
# this entrypoint (`kopf run -m elpio.operator.handlers`).
from elpio.operator import (  # noqa: E402,F401
    crds,
    function_handlers,
    task_handlers,
    tenant_handlers,
)
