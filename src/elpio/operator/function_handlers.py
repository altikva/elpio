# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: kopf handlers for ``ElpioFunction``.

# kopf handlers for ``ElpioFunction``.
#
# Render the build PipelineRun + the derived ElpioService, own them, and apply.
# The ElpioService is itself reconciled by the service handler once the build has
# pushed the image, so the chain is: Function → (PipelineRun, ElpioService) →
# Knative/KEDA objects.


from __future__ import annotations

import kopf

from elpio.function import (
    SUPERSEDED_ANNOTATION,
    next_action,
    pipelinerun_digest,
    pipelinerun_phase,
    render_pipeline_run,
    render_service,
    superseded_builds,
)
from elpio.k8s import (
    ApplyFailed,
    delete_object,
    get_object,
    list_objects,
    merge_object,
)
from elpio.models.function import GROUP, PLURAL, VERSION, FunctionSpec
from elpio.operator.common import (
    SPEC_APPLIED,
    NameTaken,
    apply_owned,
    owner_reference,
    refuse,
    show_applied,
    show_not_applied,
)
from elpio.status import condition, merge_conditions, now_rfc3339


def _build_conditions(status, ok: bool, reason: str, message: str):
    return merge_conditions(
        status.get("conditions"),
        [
            condition("Ready", ok, reason=reason, message=message),
            condition("BuildReady", ok, reason=reason, message=message),
            condition(SPEC_APPLIED, ok, reason=reason, message=message),
        ],
        now_rfc3339(),
    )


def _publish_failed(status, patch, body, logger, function: str, exc: Exception) -> None:
    """Show on the function that its image is built but cannot be served.

    The timer tries again at its next tick, so the event is raised only once.
    """
    # Only these two say why without repeating the answer of the API server.
    why = str(exc) if isinstance(exc, (ApplyFailed, NameTaken)) else type(exc).__name__
    message = f"the image is built, but its ElpioService was not published: {why}"
    logger.error("%s: %s", function, message)
    if status.get("phase") != "PublishFailed":
        kopf.warn(body, reason="PublishFailed", message=message)
    patch.status["phase"] = "PublishFailed"
    patch.status["ready"] = False
    patch.status["conditions"] = merge_conditions(
        status.get("conditions"),
        [
            condition("Ready", False, reason="PublishFailed", message=message),
            condition("BuildReady", True, reason="BuildSucceeded", message="image built"),
            condition(SPEC_APPLIED, False, reason="PublishFailed", message=message),
        ],
        now_rfc3339(),
    )


def _get_build(run_name: str, namespace: str):
    return get_object("tekton.dev/v1", "PipelineRun", run_name, namespace)


def _tidy_builds(name: str, namespace: str, uid: str, current: str, generation, logger) -> None:
    """Cancel superseded builds and delete the old ones.

    Best effort: a failure here must not keep the current build from being
    recorded. What is left over is tried again at the next spec change or
    operator restart.
    """
    try:
        runs = list_objects("tekton.dev/v1", "PipelineRun", namespace, f"elpio.io/function={name}")
    except Exception as exc:
        logger.warning("could not list the builds of %s/%s: %s", namespace, name, exc)
        return
    delete, cancel = superseded_builds(runs, current, generation, uid)
    for run_name in cancel:
        body = {
            "metadata": {"annotations": {SUPERSEDED_ANNOTATION: "true"}},
            "spec": {"status": "Cancelled"},
        }
        try:
            merge_object("tekton.dev/v1", "PipelineRun", run_name, namespace, body)
            logger.info("cancelled superseded build %s/%s", namespace, run_name)
        except Exception as exc:
            logger.warning("could not cancel build %s/%s: %s", namespace, run_name, exc)
    for run_name in delete:
        try:
            delete_object("tekton.dev/v1", "PipelineRun", run_name, namespace)
            logger.info("deleted old build %s/%s", namespace, run_name)
        except Exception as exc:
            logger.warning("could not delete build %s/%s: %s", namespace, run_name, exc)


def _published(status, generation) -> bool:
    """True when the ElpioService carries this generation of the spec.

    A timer tick that started before an update can write ``serviceApplied``
    after reconcile has reset it, so the generation is checked too. Status from
    an earlier version does not record it.
    """
    if not status.get("serviceApplied"):
        return False
    return status.get("publishedGeneration", generation) == generation


def _already_handled(status, generation, namespace: str) -> bool:
    """True when this generation of the spec needs no new build."""
    if status.get("observedGeneration") != generation:
        return False
    if _published(status, generation):
        # Published but not Ready: an earlier version restarted the build and
        # left nothing to settle it. Build again to recover.
        return status.get("phase") == "Ready"
    if status.get("phase") == "BuildFailed":
        return True
    # Still building. A run removed in the meantime would never settle.
    return _get_build(status["build"], namespace) is not None


@kopf.on.create(GROUP, VERSION, PLURAL)
@kopf.on.update(GROUP, VERSION, PLURAL)
@kopf.on.resume(GROUP, VERSION, PLURAL)
def reconcile_function(spec, meta, name, namespace, patch, logger, status, body, **_):
    """Kick off the build. The ElpioService is created later, once it succeeds."""
    generation = meta.get("generation")
    # A resume, or a label or annotation change, leaves the generation as it was.
    if _already_handled(status, generation, namespace):
        # A resume after an upgrade finds the runs an earlier version left.
        if status.get("build"):
            _tidy_builds(name, namespace, meta["uid"], status["build"], generation, logger)
        if _published(status, generation):
            show_applied(patch, status)
        return None

    parsed = FunctionSpec.from_cr(dict(spec))
    owner = owner_reference("ElpioFunction", name, meta["uid"])
    run = render_pipeline_run(name, namespace, parsed, owner=owner, generation=generation)
    run_name = run["metadata"]["name"]

    try:
        apply_owned(run)
    except NameTaken as exc:
        raise refuse(exc, status, patch, body) from exc
    except ApplyFailed as exc:
        raise show_not_applied(exc, status, patch, body) from exc
    logger.info("started build %s for function %s/%s", run_name, namespace, name)
    kopf.event(body, type="Normal", reason="BuildStarted", message=f"building image {parsed.image}")
    _tidy_builds(name, namespace, meta["uid"], run_name, generation, logger)

    patch.status["image"] = parsed.image
    patch.status["build"] = run_name
    patch.status["phase"] = "Building"
    patch.status["observedGeneration"] = generation
    patch.status["serviceApplied"] = False
    patch.status["ready"] = False
    # The same run name can be built again, and its failure must then be reported.
    patch.status["failedBuild"] = None
    patch.status["conditions"] = _build_conditions(status, False, "Building", "build in progress")
    return {"image": parsed.image, "phase": "Building"}


@kopf.timer(GROUP, VERSION, PLURAL, interval=15.0)
def settle_function(spec, status, meta, name, namespace, patch, logger, body, **_):
    """Poll the build; publish the ElpioService only once it has succeeded."""
    generation = meta.get("generation")
    if _published(status, generation):
        return
    # status.build belongs to an older spec until reconcile has seen this one.
    if status.get("observedGeneration") != generation:
        return
    # This build's failure is already reported. It is keyed by run name because a
    # tick that started before an update can write the older run's failure late.
    if status.get("phase") == "BuildFailed" and status.get("failedBuild") == status["build"]:
        return
    # Read the recorded name: earlier versions called every build <name>-build.
    pr = _get_build(status["build"], namespace)
    # Only a tick that started before an update can read a run cancelled since.
    annotations = ((pr or {}).get("metadata") or {}).get("annotations") or {}
    if annotations.get(SUPERSEDED_ANNOTATION):
        return
    build_status = (pr or {}).get("status")
    phase = pipelinerun_phase(build_status)
    action = next_action(phase, service_applied=False)

    if action == "apply":
        parsed = FunctionSpec.from_cr(dict(spec))
        owner = owner_reference("ElpioFunction", name, meta["uid"])
        digest = pipelinerun_digest(build_status)
        if digest is None:
            logger.warning(
                "build %s reported no image digest; publishing %s by tag, which may not roll "
                "the service (is the elpio-buildpacks pipeline up to date?)",
                status["build"],
                parsed.image,
            )
        try:
            apply_owned(render_service(name, namespace, parsed, owner=owner, digest=digest))
        except Exception as exc:
            _publish_failed(status, patch, body, logger, f"{namespace}/{name}", exc)
            return
        logger.info("build for %s/%s succeeded; published ElpioService", namespace, name)
        patch.status["serviceApplied"] = True
        patch.status["publishedGeneration"] = generation
        patch.status["serviceName"] = name  # the produced ElpioService shares the name
        patch.status["phase"] = "Ready"
        patch.status["ready"] = True
        patch.status["conditions"] = _build_conditions(status, True, "Reconciled", f"serves {name}")
        kopf.event(body, type="Normal", reason="Reconciled", message=f"published ElpioService {name}")
    elif action == "fail":
        patch.status["phase"] = "BuildFailed"
        patch.status["failedBuild"] = status["build"]
        patch.status["ready"] = False
        patch.status["conditions"] = _build_conditions(status, False, "BuildFailed", "build pipeline failed")
        kopf.warn(body, reason="BuildFailed", message="build pipeline failed")
    else:
        patch.status["phase"] = "Building"
        patch.status["ready"] = False
        patch.status["conditions"] = _build_conditions(status, False, "Building", "build in progress")
