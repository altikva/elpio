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

from elpio import rollback as revisions_of
from elpio.banner import render_banner, render_landing
from elpio.version import __version__


def _deploy_dir() -> Path:
    """The manifests shipped in the package, or ``deploy/`` in a source checkout."""
    package = Path(__file__).resolve().parent
    bundled = package / "manifests"
    return bundled if bundled.is_dir() else package.parents[1] / "deploy"


def _kubectl(*args: str, capture: bool = False) -> str:
    """Run kubectl and return what it printed when ``capture`` is set."""
    options = {"stdout": subprocess.PIPE, "text": True} if capture else {}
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


@main.command()
@click.option(
    "--manifests",
    type=click.Path(exists=True, file_okay=False),
    default=None,
    help="Path to the deploy/ dir (defaults to the manifests of this version).",
)
def install(manifests: str | None) -> None:
    """Install Elpio CRDs + operator into the current kube-context."""
    deploy = Path(manifests) if manifests else _deploy_dir()
    _kubectl("apply", "-f", str(deploy / "crds"))
    # The operator Deployment is namespaced in elpio-system, which rbac.yaml
    # creates. `kubectl apply -f <dir>` orders files alphabetically, so the
    # Deployment would otherwise race ahead of its namespace. Apply the namespace
    # + RBAC first, then the rest of the operator manifests.
    _kubectl("apply", "-f", str(deploy / "operator" / "rbac.yaml"))
    _kubectl("apply", "-f", str(deploy / "operator"))
    click.echo("elpio: CRDs + operator applied")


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
