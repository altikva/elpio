# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Unit tests for the buildpacks pipeline.

from pathlib import Path

import yaml

from elpio.function import pipelinerun_digest, render_pipeline_run
from elpio.models.function import FunctionSpec

ROOT = Path(__file__).resolve().parents[2]
PIPELINE = yaml.safe_load((ROOT / "deploy/tekton/buildpacks-pipeline.yaml").read_text())


def _archive_script():
    task = next(t for t in PIPELINE["spec"]["tasks"] if t["name"] == "fetch-archive")
    return task["taskSpec"]["steps"][0]["script"]


def test_pipeline_is_named_what_the_render_references():
    spec = FunctionSpec.from_cr(
        {"source": {"git": {"url": "u"}}, "runtime": "python", "image": "img:1"}
    )
    pr = render_pipeline_run("fn", "demo", spec)
    assert PIPELINE["metadata"]["name"] == pr["spec"]["pipelineRef"]["name"] == "elpio-buildpacks"


def test_pipeline_declares_every_param_the_render_can_send():
    declared = {p["name"] for p in PIPELINE["spec"]["params"]}
    # union of params across git + archive render paths
    git = FunctionSpec.from_cr(
        {"source": {"git": {"url": "u", "subPath": "svc"}}, "runtime": "py", "image": "i:1"}
    )
    arch = FunctionSpec.from_cr(
        {"source": {"archive": "s3://b/x.tgz"}, "runtime": "py", "image": "i:1"}
    )
    sent = set()
    for spec in (git, arch):
        sent |= {p["name"] for p in render_pipeline_run("fn", "demo", spec)["spec"]["params"]}
    missing = sent - declared
    assert not missing, f"PipelineRun would send undeclared params: {missing}"


def test_pipeline_has_git_and_archive_fetch_then_build():
    tasks = {t["name"]: t for t in PIPELINE["spec"]["tasks"]}
    assert set(tasks) == {"fetch-git", "fetch-archive", "build"}
    assert tasks["build"]["runAfter"] == ["fetch-git", "fetch-archive"]


def test_fetch_tasks_are_gated_on_their_source():
    tasks = {t["name"]: t for t in PIPELINE["spec"]["tasks"]}
    git_when = tasks["fetch-git"]["when"][0]["input"]
    arch_when = tasks["fetch-archive"]["when"][0]["input"]
    assert git_when == "$(params.SOURCE_URL)"
    assert arch_when == "$(params.SOURCE_ARCHIVE)"


def test_archive_fetch_handles_common_formats():
    script = _archive_script()
    for ext in ("*.tar.gz|*.tgz", "*.tar.bz2|*.tbz2", "*.tar.xz|*.txz", "*.tar", "*.zip"):
        assert ext in script
    assert "unzip" in script  # zip support installed


def test_archive_fetch_keeps_the_https_guard():
    script = _archive_script()
    assert 'ARCHIVE must be an https:// URL' in script


def test_pipeline_reports_the_digest_the_operator_reads():
    (result,) = PIPELINE["spec"]["results"]
    assert result["value"] == "$(tasks.build.results.APP_IMAGE_DIGEST)"
    digest = "sha256:" + "a" * 64
    assert pipelinerun_digest({"results": [{"name": result["name"], "value": digest}]}) == digest


def test_helm_pipeline_spec_matches_standalone():
    helm_text = (ROOT / "deploy/helm/elpio/templates/buildpacks-pipeline.yaml").read_text()
    # The spec holds no template action, so it parses without rendering the chart.
    spec = helm_text[helm_text.index("\nspec:") : helm_text.rindex("{{- end }}")]
    assert yaml.safe_load(spec)["spec"] == PIPELINE["spec"]


def test_helm_pipeline_archive_script_matches_standalone():
    # The chart copy must stay in sync with the canonical Tekton file.
    helm_text = (ROOT / "deploy/helm/elpio/templates/buildpacks-pipeline.yaml").read_text()
    for ext in ("*.tar.gz|*.tgz", "*.tar.bz2|*.tbz2", "*.tar.xz|*.txz", "*.zip"):
        assert ext in helm_text
