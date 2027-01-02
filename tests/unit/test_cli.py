# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-05
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Unit tests for the cli.

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from click.testing import CliRunner

from elpio.banner import render_banner, render_landing
from elpio.cli import main
from elpio.version import __version__

BANNER_MARK = "_____"  # a slice of the figlet art
ESC = "\033["  # start of an ANSI escape


def test_color_is_opt_in_and_off_by_default():
    plain = render_banner(color=False)
    assert ESC not in plain
    assert BANNER_MARK in plain


def test_colored_banner_emits_ansi_but_keeps_the_art():
    colored = render_banner(color=True)
    assert ESC in colored
    assert "38;5;" in colored  # 256-colour gradient
    assert BANNER_MARK in colored  # art still present under the codes


def test_colored_landing_styles_version_and_sections():
    colored = render_landing("9.9.9", color=True)
    assert ESC in colored
    assert "9.9.9" in colored
    assert "╭─" in colored and "Examples" in colored


def test_panels_are_aligned_in_both_modes():
    import re as _re

    strip = lambda s: _re.sub(r"\033\[[0-9;]*m", "", s)  # noqa: E731
    for colored in (False, True):
        landing = render_landing("0.1.0", color=colored)
        box_rows = [r for r in landing.split("\n") if r and strip(r)[0] in "╭│╰"]
        widths = {len(strip(r)) for r in box_rows}
        # every border/body row of a panel shares one width per panel; with two
        # panels we expect at most two distinct widths, and they must be uniform.
        assert len(widths) <= 2, f"misaligned panel rows: {widths}"


def test_bare_invocation_shows_landing_and_exits_zero():
    res = CliRunner().invoke(main, [])
    assert res.exit_code == 0
    assert BANNER_MARK in res.stderr
    assert "Commands" in res.stderr and "Examples" in res.stderr
    assert "╭─" in res.stderr and "╰" in res.stderr  # boxed panels
    assert res.stdout == ""  # stdout stays clean


def test_subcommand_routes_banner_to_stderr_keeping_stdout_clean():
    res = CliRunner().invoke(main, ["version"])
    assert res.exit_code == 0
    assert res.stdout.strip() == __version__  # parseable on stdout
    assert BANNER_MARK in res.stderr  # banner header on stderr


def test_version_flag_prints_to_stdout():
    res = CliRunner().invoke(main, ["--version"])
    assert res.exit_code == 0
    assert __version__ in res.stdout


class _Cluster:
    """A ``kubectl`` that keeps the engine of the operator, as a cluster does."""

    def __init__(self, monkeypatch, engine=None, answers=0):
        self.engine, self.answers, self.targets, self.applied = engine, answers, [], None
        monkeypatch.delenv("ELPIO_ENGINE", raising=False)
        monkeypatch.setattr("elpio.cli.subprocess.run", self.run)

    def run(self, argv, check=False, **kw):
        out = ""
        if "get" in argv:
            if self.answers:
                raise subprocess.CalledProcessError(self.answers, argv)
            if self.engine is not None:
                env = [{"name": "ELPIO_ENGINE", "value": self.engine}] if self.engine else []
                out = json.dumps({"spec": {"template": {"spec": {"containers": [{"env": env}]}}}})
        else:
            target = argv[argv.index("-f") + 1]
            self.targets.append(Path(target).name)
            if target == "-":
                self.applied = json.loads(kw["input"])["items"]
                (deployment,) = [o for o in self.applied if o["kind"] == "Deployment"]
                (container,) = deployment["spec"]["template"]["spec"]["containers"]
                (self.engine,) = [e["value"] for e in container["env"] if e["name"] == "ELPIO_ENGINE"]
        return SimpleNamespace(returncode=0, stdout=out)


def _install(*args, **kw):
    res = CliRunner().invoke(main, ["install", *args], **kw)
    assert res.exit_code == 0, res.output
    return res.output


def test_install_applies_namespace_rbac_before_the_operator(monkeypatch):
    cluster = _Cluster(monkeypatch)
    assert "engine knative, the default" in _install()
    # CRDs, then the namespace+RBAC, then the operator, with its engine.
    assert cluster.targets == ["crds", "rbac.yaml", "-"]
    assert cluster.engine == "knative"


def test_install_applies_every_manifest_of_the_operator(monkeypatch):
    cluster = _Cluster(monkeypatch)
    _install()
    folder = Path(__file__).resolve().parents[2] / "deploy" / "operator"
    assert {file.name for file in folder.iterdir()} == {"rbac.yaml", "deployment.yaml"}
    shipped = list(yaml.safe_load_all((folder / "deployment.yaml").read_text()))
    # Only the place of the engine in the list may differ.
    for item in (*shipped, *cluster.applied):
        if item["kind"] == "Deployment":
            item["spec"]["template"]["spec"]["containers"][0]["env"].sort(key=lambda e: e["name"])
    assert cluster.applied == shipped


@pytest.mark.parametrize("again", [1, 2])
def test_install_keeps_the_engine_in_place(monkeypatch, again):
    cluster = _Cluster(monkeypatch, engine="keda")
    for _ in range(again):
        assert "engine keda, unchanged" in _install()
    assert cluster.engine == "keda"


@pytest.mark.parametrize("args, env", [(["--engine", "keda"], {}), ([], {"ELPIO_ENGINE": "keda"})])
@pytest.mark.parametrize("before, said", [
    (None, "engine keda\n"),
    ("knative", "engine changed from knative to keda"),
    # An operator without the variable runs with Knative.
    ("", "engine changed from knative to keda"),
])
def test_install_takes_the_engine_that_is_asked_for(monkeypatch, args, env, before, said):
    cluster = _Cluster(monkeypatch, engine=before)
    assert said in _install(*args, env=env)
    assert cluster.engine == "keda"


def test_install_refuses_an_engine_it_does_not_know(monkeypatch):
    cluster = _Cluster(monkeypatch, engine="keda")
    assert CliRunner().invoke(main, ["install", "--engine", "kedaa"]).exit_code == 2
    assert cluster.targets == []


def test_install_changes_nothing_when_the_engine_cannot_be_read(monkeypatch):
    cluster = _Cluster(monkeypatch, answers=1)
    assert CliRunner().invoke(main, ["install"]).exit_code == 1
    assert cluster.targets == []


@pytest.mark.parametrize("args", [[], ["--engine", "keda"]])
def test_install_changes_nothing_when_the_engine_is_a_reference(monkeypatch, args):
    cluster = _Cluster(monkeypatch, engine="keda")
    entry = {"name": "ELPIO_ENGINE", "valueFrom": {"configMapKeyRef": {"name": "elpio", "key": "engine"}}}
    monkeypatch.setattr("elpio.cli._operator_env", lambda deployment: [entry])
    res = CliRunner().invoke(main, ["install", *args])
    assert res.exit_code == 1
    assert "kubectl set env deployment/elpio-operator" in res.output
    assert cluster.targets == []


def test_the_package_ships_what_install_applies():
    root = Path(__file__).resolve().parents[2]
    build = (root / "pyproject.toml").read_text()
    for folder in ("crds", "operator"):
        assert f'"deploy/{folder}" = "elpio/manifests/{folder}"' in build
        assert list((root / "deploy" / folder).glob("*.yaml"))


def test_the_manifests_run_the_operator_of_this_version():
    root = Path(__file__).resolve().parents[2]
    deployment = yaml.safe_load((root / "deploy/operator/deployment.yaml").read_text())
    (container,) = deployment["spec"]["template"]["spec"]["containers"]
    assert container["image"] == f"ghcr.io/altikva/elpio:{__version__}"


def _record_kubectl(monkeypatch, stdout=""):
    """Monkeypatch ``subprocess.run`` to a recorder; return the call list."""
    calls = []

    def fake_run(argv, check=False, **kw):
        calls.append(list(argv))

        class _Done:
            returncode = 0

        _Done.stdout = stdout

        return _Done()

    monkeypatch.setattr("elpio.cli.subprocess.run", fake_run)
    return calls


def test_status_gets_the_service_with_readiness_columns(monkeypatch):
    calls = _record_kubectl(monkeypatch)
    res = CliRunner().invoke(main, ["status", "hello", "-n", "demo"])
    assert res.exit_code == 0

    argv = calls[0]
    assert argv[:5] == ["kubectl", "get", "elpioservice.elpio.io", "hello", "-n"]
    assert "demo" in argv
    out_flag = argv[argv.index("-o") + 1]
    for col in (".status.ready", ".status.engine", ".status.url"):
        assert col in out_flag
    assert BANNER_MARK in res.stderr  # banner still on stderr
    assert res.stdout == ""  # stdout stays clean (kubectl owns it)


@pytest.mark.parametrize(
    "found, told",
    [
        ("knative http://hello.demo.svc.cluster.local", "answers inside the cluster only"),
        ("keda ", 'curl -H "Host: hello.demo" http://'),
        ("keda ", "the default namespace of the add-on"),
        ("knative https://api.example.com", None),
        ("", None),
    ],
)
def test_status_says_from_where_the_url_answers(monkeypatch, found, told):
    _record_kubectl(monkeypatch, stdout=found)
    res = CliRunner().invoke(main, ["status", "hello", "-n", "demo"])
    assert res.exit_code == 0
    assert told in res.stderr if told else "elpio: " not in res.stderr


def test_status_defaults_namespace_to_default(monkeypatch):
    calls = _record_kubectl(monkeypatch)
    res = CliRunner().invoke(main, ["status", "hello"])
    assert res.exit_code == 0
    argv = calls[0]
    assert argv[argv.index("-n") + 1] == "default"


@pytest.mark.parametrize(
    ("engine", "label"),
    [("knative", "serving.knative.dev/service"), ("keda", "elpio.io/service")],
)
def test_logs_selects_the_pods_the_engine_makes(monkeypatch, engine, label):
    calls = _record_kubectl(monkeypatch, stdout=engine)
    res = CliRunner().invoke(main, ["logs", "hello", "-n", "demo"])
    assert res.exit_code == 0
    argv = calls[-1]
    assert argv[:2] == ["kubectl", "logs"]
    assert argv[argv.index("-l") + 1] == f"{label}=hello"
    assert "--all-containers" in argv
    assert argv[argv.index("-n") + 1] == "demo"
    assert "--follow" not in argv  # not following by default


def test_logs_follow_flag_adds_follow(monkeypatch):
    calls = _record_kubectl(monkeypatch)
    res = CliRunner().invoke(main, ["logs", "hello", "-f"])
    assert res.exit_code == 0
    assert "--follow" in calls[-1]


def test_delete_by_name_targets_the_named_service(monkeypatch):
    calls = _record_kubectl(monkeypatch)
    res = CliRunner().invoke(main, ["delete", "hello", "-n", "demo"])
    assert res.exit_code == 0
    argv = calls[0]
    assert argv[:4] == ["kubectl", "delete", "elpioservice.elpio.io", "hello"]
    assert argv[argv.index("-n") + 1] == "demo"


def test_delete_by_file_uses_kubectl_delete_f(monkeypatch, tmp_path):
    manifest = tmp_path / "svc.yaml"
    manifest.write_text("kind: ElpioService\n")
    calls = _record_kubectl(monkeypatch)
    res = CliRunner().invoke(main, ["delete", "-f", str(manifest)])
    assert res.exit_code == 0
    assert calls[0] == ["kubectl", "delete", "-f", str(manifest)]


def test_delete_without_name_or_file_errors(monkeypatch):
    _record_kubectl(monkeypatch)
    res = CliRunner().invoke(main, ["delete"])
    assert res.exit_code != 0


def test_delete_with_both_name_and_file_errors(monkeypatch, tmp_path):
    manifest = tmp_path / "svc.yaml"
    manifest.write_text("kind: ElpioService\n")
    _record_kubectl(monkeypatch)
    res = CliRunner().invoke(main, ["delete", "hello", "-f", str(manifest)])
    assert res.exit_code != 0
