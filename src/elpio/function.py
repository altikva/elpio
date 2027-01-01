# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Pure render of an ``ElpioFunction`` into build + serve objects.

"""Pure render of an ``ElpioFunction`` into build + serve objects.

Returns two objects: a Tekton ``PipelineRun`` that builds the source into an
image with Cloud Native Buildpacks (against an ``elpio-buildpacks`` Pipeline the
platform installs), and the ``ElpioService`` that runs that image. Spec in →
object dicts out, no cluster calls, so it is unit-testable without a cluster.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Dict, List, Optional, Tuple

from elpio.models.function import FunctionSpec
from elpio.models.service import ImageRef

_MANAGED = {"app.kubernetes.io/managed-by": "elpio"}
_PIPELINE = "elpio-buildpacks"
# Tekton copies a PipelineRun name into a label value on its pods.
_NAME_LIMIT = 63
# Pipeline result holding the digest of the image the build pushed.
_DIGEST_RESULT = "IMAGE_DIGEST"
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
# Earlier versions called every build <name>-build; those sort as generation 0.
_RUN_GENERATION = re.compile(r"-build(?:-(\d+))?$")
# Group of the catalog git-clone task, which runs as 65532:65532. Many volumes
# belong to root, and the clone can only write to them through their group.
_WORKSPACE_GROUP = 65532
# Older runs kept next to the current one, each with its 1Gi workspace volume.
KEPT_OLD_BUILDS = 2
# Set on a run the operator cancels, so that its end is not read as a failed build.
SUPERSEDED_ANNOTATION = "elpio.io/superseded"


def build_name(name: str, generation: int) -> str:
    """Name of the PipelineRun that builds one generation of a function.

    A started PipelineRun is not run again, so each spec change needs its own.
    A name too long for the limit is cut and gets a digest of the full name, so
    that two functions sharing a prefix do not share a build.
    """
    suffix = f"-build-{generation}"
    if len(name) + len(suffix) <= _NAME_LIMIT:
        return f"{name}{suffix}"
    digest = hashlib.sha256(name.encode()).hexdigest()[:8]
    head = name[: _NAME_LIMIT - len(suffix) - len(digest) - 1].rstrip("-.")
    return f"{head}-{digest}{suffix}"


def _pipeline_run(
    run_name: str, namespace: str, spec: FunctionSpec, labels: Dict[str, str]
) -> Dict[str, Any]:
    params: List[Dict[str, str]] = [
        {"name": "APP_IMAGE", "value": spec.image},
        {"name": "BUILDER_IMAGE", "value": spec.builder},
    ]
    if spec.source.git:
        params.append({"name": "SOURCE_URL", "value": spec.source.git.url})
        params.append({"name": "SOURCE_REVISION", "value": spec.source.git.revision})
        if spec.source.git.subPath:
            params.append({"name": "SOURCE_SUBPATH", "value": spec.source.git.subPath})
    elif spec.source.archive:
        params.append({"name": "SOURCE_ARCHIVE", "value": spec.source.archive})

    return {
        "apiVersion": "tekton.dev/v1",
        "kind": "PipelineRun",
        "metadata": {"name": run_name, "namespace": namespace, "labels": labels},
        "spec": {
            "pipelineRef": {"name": _PIPELINE},
            "taskRunTemplate": {
                "podTemplate": {"securityContext": {"fsGroup": _WORKSPACE_GROUP}}
            },
            "params": params,
            "workspaces": [
                {
                    "name": "source",
                    "volumeClaimTemplate": {
                        "spec": {
                            "accessModes": ["ReadWriteOnce"],
                            "resources": {"requests": {"storage": "1Gi"}},
                        }
                    },
                }
            ],
        },
    }


def _pinned_image(image: str, digest: Optional[str]) -> str:
    """``image`` with its tag replaced by ``digest``, or as written without one."""
    if not digest:
        return image
    path, slash, last = image.partition("@")[0].rpartition("/")
    # Only the last segment can hold a tag; a colon before it is a registry port.
    return f"{path}{slash}{last.partition(':')[0]}@{digest}"


def _elpio_service(
    name: str,
    namespace: str,
    spec: FunctionSpec,
    labels: Dict[str, str],
    digest: Optional[str],
) -> Dict[str, Any]:
    svc_spec: Dict[str, Any] = {
        "image": ImageRef.coerce(_pinned_image(spec.image, digest)).model_dump(exclude_none=True),
        "port": spec.port,
        # The CRD of a function does not have this field, and the one of a service can be older.
        "scaling": spec.scaling.model_dump(exclude={"startOnDeploy"}),
    }
    if spec.env:
        svc_spec["env"] = [{"name": e.name, "value": e.value} for e in spec.env]
    if spec.serviceAccount:
        svc_spec["serviceAccount"] = spec.serviceAccount
    return {
        "apiVersion": "elpio.io/v1alpha1",
        "kind": "ElpioService",
        "metadata": {"name": name, "namespace": namespace, "labels": labels},
        "spec": svc_spec,
    }


def _with_owner(obj: Dict[str, Any], owner: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if owner:
        obj["metadata"]["ownerReferences"] = [owner]
    return obj


def render_pipeline_run(
    name: str,
    namespace: str,
    spec: FunctionSpec,
    owner: Optional[Dict[str, Any]] = None,
    generation: int = 1,
) -> Dict[str, Any]:
    labels = {**_MANAGED, "elpio.io/function": name}
    run = _pipeline_run(build_name(name, generation), namespace, spec, labels)
    return _with_owner(run, owner)


def render_service(
    name: str,
    namespace: str,
    spec: FunctionSpec,
    owner: Optional[Dict[str, Any]] = None,
    digest: Optional[str] = None,
) -> Dict[str, Any]:
    """Render the ElpioService, pinned to ``digest`` when the build reported one.

    Two builds can push to the same tag, so the tag alone neither changes the
    service after an update nor says which build it holds.
    """
    labels = {**_MANAGED, "elpio.io/function": name}
    return _with_owner(_elpio_service(name, namespace, spec, labels, digest), owner)


def render_function(
    name: str,
    namespace: str,
    spec: FunctionSpec,
    owner: Optional[Dict[str, Any]] = None,
    generation: int = 1,
) -> List[Dict[str, Any]]:
    return [
        render_pipeline_run(name, namespace, spec, owner, generation),
        render_service(name, namespace, spec, owner),
    ]


def pipelinerun_phase(status: Optional[Dict[str, Any]]) -> str:
    """Map a Tekton PipelineRun ``.status`` to a coarse phase.

    Returns ``Succeeded``/``Failed`` from the terminal ``Succeeded`` condition,
    ``Running`` while it is in progress, or ``Pending`` before the status exists.
    """
    for cond in (status or {}).get("conditions") or []:
        if cond.get("type") == "Succeeded":
            return {"True": "Succeeded", "False": "Failed"}.get(cond.get("status"), "Running")
    return "Pending"


def pipelinerun_digest(status: Optional[Dict[str, Any]]) -> Optional[str]:
    """Digest of the image a PipelineRun pushed, from its ``.status``.

    ``None`` when the run has no usable digest, as with a pipeline installed by
    an earlier version of Elpio.
    """
    for result in (status or {}).get("results") or []:
        if result.get("name") == _DIGEST_RESULT:
            value = str(result.get("value") or "").strip()
            return value if _DIGEST.fullmatch(value) else None
    return None


def superseded_builds(
    runs: List[Dict[str, Any]], current: str, generation: int, owner_uid: str
) -> Tuple[List[str], List[str]]:
    """Split the runs a function no longer needs into names to delete and to cancel.

    Only runs owned by the function and older than ``generation`` count, and
    never ``current``. The newest ``KEPT_OLD_BUILDS`` of them are kept, and
    those still unfinished are to be cancelled; the rest are to be deleted.
    """
    older = []
    for run in runs:
        meta = run.get("metadata") or {}
        match = _RUN_GENERATION.search(meta.get("name") or "")
        owners = [ref.get("uid") for ref in meta.get("ownerReferences") or []]
        if match is None or meta["name"] == current or owner_uid not in owners:
            continue
        number = int(match.group(1) or 0)
        if number < generation:
            older.append((number, run))
    older.sort(key=lambda item: item[0], reverse=True)

    delete = [run["metadata"]["name"] for _, run in older[KEPT_OLD_BUILDS:]]
    cancel = [
        run["metadata"]["name"]
        for _, run in older[:KEPT_OLD_BUILDS]
        if pipelinerun_phase(run.get("status")) in ("Pending", "Running")
        and (run.get("spec") or {}).get("status") != "Cancelled"
    ]
    return delete, cancel


def next_action(phase: str, service_applied: bool) -> str:
    """Decide what the reconciler should do given the build phase.

    ``apply`` (build done, service not yet created), ``fail`` (build failed),
    ``noop`` (already applied), or ``wait`` (still building).
    """
    if phase == "Succeeded":
        return "noop" if service_applied else "apply"
    if phase == "Failed":
        return "fail"
    return "wait"
