# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Unit tests for the buildpacks pipeline.

import os
import subprocess
from pathlib import Path

import pytest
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


def _build_step():
    (step,) = next(t for t in PIPELINE["spec"]["tasks"] if t["name"] == "build")["taskSpec"]["steps"]
    return step


def test_build_runs_as_the_user_of_the_chosen_builder():
    # A fixed user breaks as soon as a builder defines another one.
    step = _build_step()
    assert step["image"] == "$(params.BUILDER_IMAGE)"
    assert step["securityContext"] == {
        "runAsNonRoot": True,
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    assert "-uid" not in step["script"] and "-gid" not in step["script"]


def _run_build(tmp_path, creator, **env):
    """Run the build script with its directories under ``tmp_path``."""
    for name in ("build", "layers", "source"):
        (tmp_path / name).mkdir(exist_ok=True)
    stub = tmp_path / "creator"
    stub.write_text(f"#!/bin/sh\n{creator}\n")
    stub.chmod(0o755)
    script = _build_step()["script"].replace("/cnb/lifecycle/creator", str(stub))
    for name in ("build", "layers"):
        script = script.replace(f"/{name}", str(tmp_path / name))
    return subprocess.run(
        ["sh", "-c", script],
        capture_output=True,
        text=True,
        env={
            "PATH": os.environ["PATH"],
            "CNB_USER_ID": str(os.getuid()),
            "APP_IMAGE": "registry.test/app:1",
            "SOURCE_DIR": str(tmp_path / "source"),
            "SOURCE_SUBPATH": "",
            "DIGEST_PATH": str(tmp_path / "digest"),
            **env,
        },
    )


@pytest.mark.skipif(os.getuid() == 0, reason="the script refuses root")
def test_build_copies_the_source_and_reports_the_digest(tmp_path):
    source = tmp_path / "source"
    (source / "svc").mkdir(parents=True)
    (source / "svc" / "main.py").write_text("x")
    (source / ".hidden").write_text("x")
    (source / "lost+found").mkdir(mode=0o000)
    digest = "sha256:" + "a" * 64
    report = f'[image]\n  tags = ["t"]\n  digest = "{digest}"\n'
    done = _run_build(
        tmp_path,
        f"printf '%s\\n' \"$@\"\ncat > {tmp_path}/layers/report.toml <<'EOF'\n{report}EOF",
        SOURCE_SUBPATH="svc",
    )
    # pytest cannot delete an unreadable directory.
    (source / "lost+found").chmod(0o700)
    assert done.returncode == 0, done.stderr
    assert (tmp_path / "digest").read_text() == digest
    app = tmp_path / "build" / "app"
    assert sorted(p.name for p in app.iterdir()) == [".hidden", "svc"]
    args = done.stdout.splitlines()
    assert f"-app={app}/svc" in args and args[-1] == "registry.test/app:1"


@pytest.mark.skipif(os.getuid() == 0, reason="the script refuses root")
def test_build_fails_when_the_builder_user_does_not_match(tmp_path):
    done = _run_build(tmp_path, "exit 0", CNB_USER_ID="1")
    assert done.returncode == 1
    assert "CNB_USER_ID=1" in done.stderr


@pytest.mark.skipif(os.getuid() == 0, reason="the script refuses root")
def test_build_fails_when_the_creator_fails_or_reports_no_digest(tmp_path):
    assert _run_build(tmp_path, "exit 51").returncode == 51
    (tmp_path / "build" / "app").rmdir()
    done = _run_build(tmp_path, f"echo '[image]' > {tmp_path}/layers/report.toml")
    assert done.returncode == 1
    assert "no image digest" in done.stderr
    assert not (tmp_path / "digest").exists()


@pytest.mark.skipif(os.getuid() == 0, reason="the script refuses root")
@pytest.mark.parametrize("path", ["/etc", "/", "..", "../x", "a/..", "a/../../x"])
def test_build_refuses_a_subpath_outside_the_source(tmp_path, path):
    done = _run_build(tmp_path, "echo started", SOURCE_SUBPATH=path)
    assert done.returncode == 1
    assert "subPath must stay inside the source" in done.stderr
    assert "started" not in done.stdout


@pytest.mark.skipif(os.getuid() == 0, reason="the script refuses root")
@pytest.mark.parametrize("path", ["", "a", "a/b", "a/b/", "..a/b..", ".hidden"])
def test_build_accepts_a_subpath_inside_the_source(tmp_path, path):
    assert "started" in _run_build(tmp_path, "echo started", SOURCE_SUBPATH=path).stdout
