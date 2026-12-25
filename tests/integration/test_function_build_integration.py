# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-25
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Build and call a function with the default builder, in Docker.

"""Build and call a function with the default builder, in Docker.

Runs the build step of the ``elpio-buildpacks`` pipeline the way its pod does:
the builder image under its own user, no new privileges, a source that belongs to
someone else. It fails when the step and the default builder no longer agree.

Needs Docker. Skipped unless ELPIO_INTEGRATION=1, like the broker tests.
"""

import subprocess
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import pytest
import yaml

from elpio.models.function import FunctionSpec

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
SERVER = (
    "require('http').createServer((q, r) => r.end('built by elpio'))"
    ".listen(process.env.PORT)"
)


def _docker(*args, check=True, timeout=600):
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if check and done.returncode != 0:
        pytest.fail(f"docker {args[0]} failed:\n{done.stdout[-4000:]}\n{done.stderr[-4000:]}")
    return done.stdout.strip()


@pytest.fixture
def docker_names():
    """A network, a volume and container names, removed afterwards."""
    prefix = f"elpio-it-{uuid.uuid4().hex[:8]}"
    names = {k: f"{prefix}-{k}" for k in ("net", "src", "registry", "app")}
    _docker("network", "create", names["net"])
    yield names
    _docker("rm", "-f", names["app"], names["registry"], check=False)
    _docker("volume", "rm", "-f", names["src"], check=False)
    _docker("network", "rm", names["net"], check=False)


def _build_step():
    pipeline = yaml.safe_load((ROOT / "deploy/tekton/buildpacks-pipeline.yaml").read_text())
    task = next(t for t in pipeline["spec"]["tasks"] if t["name"] == "build")
    return task["taskSpec"]["steps"][0]


def _get(url, deadline=60):
    end = time.monotonic() + deadline
    while True:
        try:
            with urllib.request.urlopen(url, timeout=5) as answer:
                return answer.read().decode()
        except (urllib.error.URLError, OSError):
            if time.monotonic() > end:
                raise
            time.sleep(1)


def test_default_builder_builds_a_function_that_answers(docker_names):
    net, src = docker_names["net"], docker_names["src"]
    _docker("run", "-d", "--name", docker_names["registry"], "--network", net,
            "-p", "127.0.0.1::5000", "registry:3")
    inspect = f'{{{{(index .NetworkSettings.Networks "{net}").IPAddress}}}}'
    # The lifecycle speaks plain HTTP to a private address, as in a cluster.
    registry = _docker("inspect", "-f", inspect, docker_names["registry"]) + ":5000"

    # What git-clone leaves on a volume: files of user 65532, and lost+found.
    _docker("run", "--rm", "-e", f"SERVER={SERVER}", "-v", f"{src}:/src", "alpine:3.20", "sh", "-c",
            'mkdir /src/svc && printf %s "$SERVER" > /src/svc/server.js'
            " && chown -R 65532:65532 /src && mkdir -m 700 /src/lost+found")

    step = _build_step()
    values = {
        "$(params.APP_IMAGE)": f"{registry}/check:1",
        "$(params.SOURCE_SUBPATH)": "svc",
        "$(workspaces.source.path)": "/workspace/source",
        "$(results.APP_IMAGE_DIGEST.path)": "/results/digest",
    }
    env = [a for e in step["env"] for a in ("-e", f"{e['name']}={values.get(e['value'], e['value'])}")]
    builder = FunctionSpec.model_fields["builder"].default
    out = _docker(
        "run", "--rm", "--network", net, "--security-opt", "no-new-privileges",
        "-v", f"{src}:/workspace/source",
        "--tmpfs", "/build:exec,mode=0777", "--tmpfs", "/layers:exec,mode=0777",
        "--tmpfs", "/results:mode=0777",
        *env, "--entrypoint", "sh", builder, "-c", step["script"] + "\necho; cat /results/digest",
    )
    digest = out.splitlines()[-1]
    assert digest.startswith("sha256:"), out[-4000:]

    # Docker accepts plain HTTP from the loopback address only.
    published = _docker("port", docker_names["registry"], "5000/tcp").splitlines()[0]
    _docker("run", "-d", "--name", docker_names["app"], "-e", "PORT=8080",
            "-p", "127.0.0.1::8080", f"{published}/check@{digest}")
    address = _docker("port", docker_names["app"], "8080/tcp").splitlines()[0]
    assert _get(f"http://{address}/") == "built by elpio"
