# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Unit tests for the function render.

import pytest

from elpio.function import (
    build_name,
    next_action,
    pipelinerun_digest,
    pipelinerun_phase,
    render_function,
    render_pipeline_run,
    render_service,
)
from elpio.models.function import FunctionSpec
from elpio.models.service import ElpioServiceSpec

SPEC = FunctionSpec.from_cr(
    {
        "source": {"git": {"url": "https://github.com/acme/fn", "revision": "v2"}},
        "runtime": "python",
        "image": "ghcr.io/acme/fn:v2",
        "env": [{"name": "STAGE", "value": "prod"}],
        "scaling": {"minScale": 0, "maxScale": 3},
    }
)


def _by_kind(objs):
    return {o["kind"]: o for o in objs}


def test_renders_pipelinerun_and_service():
    objs = render_function("fn", "demo", SPEC)
    by = _by_kind(objs)
    assert set(by) == {"PipelineRun", "ElpioService"}
    assert by["PipelineRun"]["spec"]["pipelineRef"]["name"] == "elpio-buildpacks"


def test_pipelinerun_carries_source_and_image_params():
    pr = _by_kind(render_function("fn", "demo", SPEC))["PipelineRun"]
    params = {p["name"]: p["value"] for p in pr["spec"]["params"]}
    assert params["SOURCE_URL"] == "https://github.com/acme/fn"
    assert params["SOURCE_REVISION"] == "v2"
    assert params["APP_IMAGE"] == "ghcr.io/acme/fn:v2"


def test_derived_service_runs_built_image():
    svc = _by_kind(render_function("fn", "demo", SPEC))["ElpioService"]
    assert svc["apiVersion"] == "elpio.io/v1alpha1"
    assert svc["spec"]["image"] == {"repository": "ghcr.io/acme/fn", "tag": "v2"}
    assert svc["spec"]["env"] == [{"name": "STAGE", "value": "prod"}]
    assert svc["spec"]["scaling"]["maxScale"] == 3


def test_archive_source_param():
    spec = FunctionSpec.from_cr(
        {"source": {"archive": "s3://bucket/fn.tgz"}, "runtime": "node", "image": "r/fn:1"}
    )
    pr = _by_kind(render_function("fn", "demo", spec))["PipelineRun"]
    params = {p["name"]: p["value"] for p in pr["spec"]["params"]}
    assert params["SOURCE_ARCHIVE"] == "s3://bucket/fn.tgz"


def test_owner_propagates():
    owner = {"apiVersion": "elpio.io/v1alpha1", "kind": "ElpioFunction", "name": "fn", "uid": "u"}
    objs = render_function("fn", "demo", SPEC, owner=owner)
    assert all(o["metadata"]["ownerReferences"] == [owner] for o in objs)


def test_split_renders_match_combined():
    owner = {"apiVersion": "elpio.io/v1alpha1", "kind": "ElpioFunction", "name": "fn", "uid": "u"}
    pr = render_pipeline_run("fn", "demo", SPEC, owner)
    svc = render_service("fn", "demo", SPEC, owner)
    assert pr["kind"] == "PipelineRun" and svc["kind"] == "ElpioService"
    assert render_function("fn", "demo", SPEC, owner) == [pr, svc]


def test_each_generation_gets_its_own_pipelinerun():
    pr = _by_kind(render_function("fn", "demo", SPEC, generation=7))["PipelineRun"]
    assert pr["metadata"]["name"] == "fn-build-7"
    assert pr["metadata"]["labels"]["elpio.io/function"] == "fn"


@pytest.mark.parametrize("length", [1, 55, 56, 63, 253])
def test_build_name_fits_the_limit(length):
    name = build_name("f" * length, 1)
    assert len(name) <= 63
    assert name.endswith("-build-1")


def test_build_name_keeps_a_name_that_fits():
    assert build_name("f" * 55, 1) == "f" * 55 + "-build-1"


def test_cut_build_names_stay_distinct():
    prefix = "f" * 60
    names = {build_name(prefix + "a", 1), build_name(prefix + "b", 1), build_name(prefix + "a", 2)}
    assert len(names) == 3
    assert build_name(prefix + "a", 1) == build_name(prefix + "a", 1)


@pytest.mark.parametrize("separator", ["-", "."])
def test_cut_build_name_stays_a_valid_object_name(separator):
    # The cut falls right after the separator.
    name = build_name("f" * 45 + separator + "g" * 20, 1)
    assert f"{separator}-" not in name


def test_pipelinerun_phase_from_conditions():
    assert pipelinerun_phase(None) == "Pending"
    assert pipelinerun_phase({}) == "Pending"
    assert pipelinerun_phase({"conditions": [{"type": "Succeeded", "status": "Unknown"}]}) == "Running"
    assert pipelinerun_phase({"conditions": [{"type": "Succeeded", "status": "True"}]}) == "Succeeded"
    assert pipelinerun_phase({"conditions": [{"type": "Succeeded", "status": "False"}]}) == "Failed"


DIGEST = "sha256:" + "a" * 64


@pytest.mark.parametrize(
    "image, repository",
    [
        ("ghcr.io/acme/fn:v2", "ghcr.io/acme/fn"),
        ("ghcr.io/acme/fn", "ghcr.io/acme/fn"),
        ("localhost:5000/fn:v2", "localhost:5000/fn"),
        ("localhost:5000/fn", "localhost:5000/fn"),
        ("fn:v2", "fn"),
        ("ghcr.io/acme/fn:v2@sha256:" + "b" * 64, "ghcr.io/acme/fn"),
    ],
)
def test_service_is_pinned_to_the_digest(image, repository):
    svc = render_service("fn", "demo", SPEC.model_copy(update={"image": image}), digest=DIGEST)
    assert svc["spec"]["image"] == {"repository": f"{repository}@{DIGEST}"}
    # The service handler parses the reference again before rendering the engine.
    assert str(ElpioServiceSpec.from_cr(svc["spec"]).image) == f"{repository}@{DIGEST}"


def test_pipelinerun_digest_reads_the_result():
    results = [{"name": "OTHER", "value": "x"}, {"name": "IMAGE_DIGEST", "value": DIGEST + "\n"}]
    assert pipelinerun_digest({"results": results}) == DIGEST


@pytest.mark.parametrize(
    "status",
    [
        None,
        {},
        {"results": None},
        {"results": [{"name": "OTHER", "value": DIGEST}]},
        {"results": [{"name": "IMAGE_DIGEST", "value": ""}]},
        {"results": [{"name": "IMAGE_DIGEST", "value": "sha256:short"}]},
    ],
)
def test_pipelinerun_digest_is_none_without_a_usable_result(status):
    assert pipelinerun_digest(status) is None


def test_next_action_gating():
    assert next_action("Pending", False) == "wait"
    assert next_action("Running", False) == "wait"
    assert next_action("Succeeded", False) == "apply"
    assert next_action("Succeeded", True) == "noop"
    assert next_action("Failed", False) == "fail"


def test_only_the_build_pods_get_a_volume_group():
    spec = FunctionSpec.from_cr(
        {"source": {"git": {"url": "u"}}, "runtime": "python", "image": "img:1"}
    )
    by = {o["kind"]: o for o in render_function("fn", "demo", spec)}
    # The group git-clone runs with, and no other pod security setting.
    assert by["PipelineRun"]["spec"]["taskRunTemplate"] == {
        "podTemplate": {"securityContext": {"fsGroup": 65532}}
    }
    assert "securityContext" not in str(by["ElpioService"])


def test_the_service_of_a_function_only_has_the_scaling_fields_of_a_function():
    """A CRD of the service that is older than the operator refuses a field that it does not know."""
    spec = FunctionSpec.from_cr({"source": {"git": {"url": "u"}}, "runtime": "python", "image": "a:1"})
    scaling = render_service("fn", "demo", spec)["spec"]["scaling"]
    assert set(scaling) == {"minScale", "maxScale", "target", "metric"}
