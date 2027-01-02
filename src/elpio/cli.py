# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: ``elpio`` CLI.

"""``elpio`` CLI.

A thin, kubeconfig-driven client: it authors CRs and shells out to ``kubectl``
for cluster operations (the same model every k8s CLI uses). It never SSHes into
an admin VM — all mutation happens in-cluster via the operator.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import click
import yaml

from elpio import rollback as revisions_of
from elpio.banner import render_banner, render_landing
from elpio.version import __version__


def _deploy_dir() -> Path:
    """The manifests shipped in the package, or ``deploy/`` in a source checkout."""
    package = Path(__file__).resolve().parent
    bundled = package / "manifests"
    return bundled if bundled.is_dir() else package.parents[1] / "deploy"


def _kubectl(*args: str, capture: bool = False, feed: str | None = None) -> str:
    """Run kubectl and return what it printed when ``capture`` is set. ``feed`` is its input."""
    options: dict[str, Any] = {"stdout": subprocess.PIPE, "text": True} if capture else {}
    if feed is not None:
        options.update(input=feed, text=True)
    try:
        return subprocess.run(["kubectl", *args], check=True, **options).stdout or ""
    except FileNotFoundError:
        click.echo("error: kubectl not found in PATH", err=True)
        sys.exit(1)
    except subprocess.CalledProcessError as exc:
        sys.exit(exc.returncode)


def _use_color() -> bool:
    """Colour only for a real terminal, and honour the NO_COLOR convention."""
    return sys.stderr.isatty() and not os.environ.get("NO_COLOR")


@click.group(invoke_without_command=True)
@click.version_option(__version__, prog_name="elpio")
@click.pass_context
def main(ctx: click.Context) -> None:
    """Elpio: turn any Kubernetes cluster into a private serverless platform."""
    # Banner goes to stderr so stdout stays clean for piping. A bare invocation
    # shows the full landing screen and exits 0 (never "Missing command").
    color = _use_color()
    if ctx.invoked_subcommand is None:
        click.echo(render_landing(__version__, color=color), err=True)
        ctx.exit(0)
    click.echo(render_banner(color=color), err=True)


@main.command()
def version() -> None:
    """Print the Elpio version."""
    click.echo(__version__)


_OPERATOR = "elpio-operator"
_ENGINE = "ELPIO_ENGINE"


def _operator_env(deployment: dict[str, Any]) -> list[dict[str, Any]]:
    """The environment of the operator in its Deployment, to read or to change."""
    return deployment["spec"]["template"]["spec"]["containers"][0].setdefault("env", [])


def _engine_in_place() -> str | None:
    """The engine of the operator of the cluster, or ``None`` when there is no operator."""
    found = _kubectl(
        "get", "deployment", _OPERATOR, "-n", "elpio-system", "--ignore-not-found", "-o", "json",
        capture=True,
    )
    if not found.strip():
        return None
    entries = [e for e in _operator_env(json.loads(found)) if e["name"] == _ENGINE]
    if any("valueFrom" in e for e in entries):
        # An apply adds the plain value beside the reference, and the API refuses the two together.
        raise click.ClickException(
            f"{_ENGINE} of the operator comes from another object, which this command does not follow. Nothing "
            "has changed. Write the engine that runs as a plain value, then run the command again: "
            f"kubectl set env deployment/{_OPERATOR} -n elpio-system {_ENGINE}=<knative or keda>"
        )
    named = [e.get("value") for e in entries]
    # What the operator does without the variable.
    return (named and named[0] or "knative").lower()


def _operator_manifests(folder: Path, engine: str) -> str:
    """The manifests of the operator as one list, with its engine and without its rights."""
    items = [
        doc
        for file in sorted(folder.glob("*.y*ml"))
        if file.name != "rbac.yaml"
        for doc in yaml.safe_load_all(file.read_text())
        if doc
    ]
    for item in items:
        if (item["kind"], item["metadata"]["name"]) == ("Deployment", _OPERATOR):
            env = _operator_env(item)
            env[:] = [e for e in env if e["name"] != _ENGINE] + [{"name": _ENGINE, "value": engine}]
    return json.dumps({"apiVersion": "v1", "kind": "List", "items": items})


@main.command()
@click.option(
    "--engine",
    type=click.Choice(["knative", "keda"], case_sensitive=False),
    envvar=_ENGINE,
    default=None,
    help="Serving engine. By default the one in place, or knative for a first installation. "
    "ELPIO_ENGINE sets it too.",
)
@click.option(
    "--manifests",
    type=click.Path(exists=True, file_okay=False),
    default=None,
    help="Path to the deploy/ dir (defaults to the manifests of this version).",
)
def install(engine: str | None, manifests: str | None) -> None:
    """Install Elpio CRDs + operator into the current kube-context."""
    before = _engine_in_place()
    wanted = (engine or before or "knative").lower()
    deploy = Path(manifests) if manifests else _deploy_dir()
    _kubectl("apply", "-f", str(deploy / "crds"))
    # The operator Deployment is namespaced in elpio-system, which rbac.yaml
    # creates. `kubectl apply -f <dir>` orders files alphabetically, so the
    # Deployment would otherwise race ahead of its namespace. Apply the namespace
    # + RBAC first, then the rest of the operator manifests.
    _kubectl("apply", "-f", str(deploy / "operator" / "rbac.yaml"))
    # With its engine from the start: an operator that runs with the wrong one, even for
    # a moment, would render the services for an engine that the cluster may not have.
    _kubectl("apply", "-f", "-", feed=_operator_manifests(deploy / "operator", wanted))
    click.echo("elpio: CRDs + operator applied")
    if before and before != wanted:
        click.echo(f"elpio: engine changed from {before} to {wanted}")
    elif before:
        click.echo(f"elpio: engine {wanted}, unchanged")
    else:
        default = "" if engine else ", the default: --engine keda for KEDA"
        click.echo(f"elpio: engine {wanted}{default}")


@main.command()
@click.option(
    "-f",
    "--file",
    "file",
    required=True,
    type=click.Path(exists=True, dir_okay=False),
    help="ElpioService (or other Elpio CR) YAML to apply.",
)
def deploy(file: str) -> None:
    """Create/update an ElpioService from a YAML file."""
    _kubectl("apply", "-f", file)


@main.command()
@click.option("-n", "--namespace", default=None, help="Limit to one namespace.")
def services(namespace: str | None) -> None:
    """List ElpioServices."""
    args = ["get", "elpioservices.elpio.io"]
    args += ["-n", namespace] if namespace else ["-A"]
    _kubectl(*args)


@main.command()
@click.argument("name")
@click.option("-n", "--namespace", default="default", help="Service namespace.")
def status(name: str, namespace: str) -> None:
    """Show an ElpioService's readiness, with its reason, its engine and its URL."""
    _kubectl(
        "get",
        "elpioservice.elpio.io",
        name,
        "-n",
        namespace,
        "-o",
        "custom-columns="
        "NAME:.metadata.name,"
        "READY:.status.ready,"
        "ENGINE:.status.engine,"
        "URL:.status.url,"
        'REASON:.status.conditions[?(@.type=="Ready")].reason,'
        'MESSAGE:.status.conditions[?(@.type=="Ready")].message',
    )
    where = ["get", "elpioservice.elpio.io", name, "-n", namespace, "-o"]
    engine, _, url = _kubectl(*where, "jsonpath={.status.engine} {.status.url}", capture=True).partition(" ")
    if ".svc.cluster.local" in url:
        click.echo("elpio: this URL answers inside the cluster only", err=True)
    elif engine == "keda" and not url:
        click.echo(
            "elpio: no URL alone reaches this service. Inside the cluster, ask the HTTP add-on: "
            f'curl -H "Host: {name}.{namespace}" http://keda-add-ons-http-interceptor-proxy.keda:8080/\n'
            'elpio: "keda", before the port, is the default namespace of the add-on. Put yours if it is another one',
            err=True,
        )


@main.command()
@click.argument("name")
@click.option("-n", "--namespace", default="default", help="Service namespace.")
@click.option("-f", "--follow", is_flag=True, help="Stream new logs (tail -f).")
def logs(name: str, namespace: str, follow: bool) -> None:
    """Tail logs for an ElpioService's pods."""
    engine = _kubectl(
        "get", "elpioservice.elpio.io", name, "-n", namespace,
        "-o", "jsonpath={.status.engine}", capture=True,
    )
    # Knative makes the pods and gives them its own label, not those of the Service.
    label = "serving.knative.dev/service" if engine == "knative" else "elpio.io/service"
    args = [
        "logs",
        "-l",
        f"{label}={name}",
        "-n",
        namespace,
        "--all-containers",
    ]
    if follow:
        args.append("--follow")
    _kubectl(*args)


def _get(*args: str) -> dict[str, Any]:
    return json.loads(_kubectl("get", *args, "-o", "json", capture=True))


@main.command()
@click.argument("name")
@click.option("-n", "--namespace", default="default", help="Service namespace.")
@click.option("--to", "wanted", default=None, help="Go to this revision, not the one before.")
@click.option("--to-latest", is_flag=True, help="End a rollback: follow the latest revision again.")
@click.option("--timeout", default=60, show_default=True, help="Seconds to wait for the traffic.")
def rollback(
    name: str, namespace: str, wanted: str | None, to_latest: bool, timeout: int
) -> None:
    """Send the traffic of a service back to its previous revision (Knative)."""
    if wanted and to_latest:
        raise click.UsageError("pass either --to or --to-latest, not both")
    service = _get("elpioservice.elpio.io", name, "-n", namespace)
    engine = (service.get("status") or {}).get("engine")
    if engine != "knative":
        why = (
            f"the {engine} engine keeps no previous revision; deploy the previous file again"
            if engine
            else "the operator has not handled this service yet"
        )
        raise click.ClickException(f"cannot roll back {name}: {why}. Nothing was changed.")

    child = ("services.serving.knative.dev", name, "-n", namespace)
    target = None
    if not to_latest:
        label = f"serving.knative.dev/service={name}"
        listed = _get("revisions.serving.knative.dev", "-l", label, "-n", namespace)
        try:
            target = revisions_of.choose(_get(*child), listed["items"], wanted)
        except revisions_of.CannotRollBack as exc:
            message = f"cannot roll back {name}: {exc}. Nothing was changed."
            raise click.ClickException(message) from exc

    before = service["spec"].get("traffic")
    traffic = revisions_of.pin(before, target)
    _kubectl(
        "patch", "elpioservice.elpio.io", name, "-n", namespace, "--type", "merge",
        "-p", json.dumps({"spec": {"traffic": traffic}}), capture=True,
    )  # fmt: skip
    if split := revisions_of.replaced(before):
        click.echo("This replaces the traffic split of the service. To put it back:")
        click.echo(
            f"kubectl patch elpioservice {name} -n {namespace} --type merge "
            f"-p '{json.dumps({'spec': {'traffic': split}})}'"
        )
    where = target or "the latest revision"
    deadline = time.monotonic() + timeout
    while not revisions_of.moved(_get(*child), target):
        if time.monotonic() >= deadline:
            raise click.ClickException(
                f"{name} is asked to serve {where}, but does not after {timeout} seconds: "
                f"see kubectl describe elpioservice {name} -n {namespace}"
            )
        time.sleep(1)
    click.echo(f"{name}: all the traffic goes to {where}")
    if target:
        click.echo(
            "A new version gets no traffic until you run: "
            f"elpio rollback {name} -n {namespace} --to-latest"
        )


@main.command()
@click.argument("name", required=False)
@click.option("-n", "--namespace", default="default", help="Service namespace.")
@click.option(
    "-f",
    "--file",
    "file",
    default=None,
    type=click.Path(exists=True, dir_okay=False),
    help="Delete the ElpioService(s) defined in this YAML file.",
)
def delete(name: str | None, namespace: str, file: str | None) -> None:
    """Delete an ElpioService by name or from a YAML file."""
    if file and name:
        raise click.UsageError("pass either NAME or -f/--file, not both")
    if file:
        _kubectl("delete", "-f", file)
        return
    if not name:
        raise click.UsageError("give a service NAME or -f/--file")
    _kubectl("delete", "elpioservice.elpio.io", name, "-n", namespace)


@main.command(
    context_settings={"ignore_unknown_options": True},
    short_help="Run the Elpio operator (kopf) in the foreground.",
)
@click.argument("kopf_args", nargs=-1, type=click.UNPROCESSED)
def operator(kopf_args: tuple[str, ...]) -> None:
    """Run the operator. Extra args are passed through to ``kopf run``."""
    os.execvp("kopf", ["kopf", "run", "-m", "elpio.operator.handlers", *kopf_args])


if __name__ == "__main__":
    main()
