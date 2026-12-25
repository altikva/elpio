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
GREETING = "built by elpio"
# One function per announced runtime, each with a dependency to install.
SOURCES = {
    "node": {
        "package.json": '{"name": "check", "version": "1.0.0", "dependencies": {"ms": "2.1.3"}}',
        "server.js": """
const ms = require("ms");
require("http")
  .createServer((q, r) => r.end(ms("1s") === 1000 ? "built by elpio" : "no dependency"))
  .listen(process.env.PORT);
""",
    },
    "python": {
        "requirements.txt": "itsdangerous==2.2.0\n",
        "Procfile": "web: python server.py\n",
        "server.py": """
import os
from http.server import BaseHTTPRequestHandler, HTTPServer

import itsdangerous


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(itsdangerous.want_bytes("built by elpio"))


HTTPServer(("", int(os.environ["PORT"])), Handler).serve_forever()
""",
    },
    "go": {
        "go.mod": "module example.com/check\n\ngo 1.21\n\nrequire github.com/google/uuid v1.6.0\n",
        "go.sum": (
            "github.com/google/uuid v1.6.0 h1:NIvaJDMOsjHA8n1jAhLSgzrAzy1Hgr+hNrb57e+94F0=\n"
            "github.com/google/uuid v1.6.0/go.mod h1:TIyPZe4MgqvfeYDBFedMoGGpEw/LqOeaOT+nhxU+yHo=\n"
        ),
        "main.go": """
package main

import (
	"fmt"
	"net/http"
	"os"

	"github.com/google/uuid"
)

func main() {
	http.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		if uuid.NewString() != "" {
			fmt.Fprint(w, "built by elpio")
		}
	})
	http.ListenAndServe(":"+os.Getenv("PORT"), nil)
}
""",
    },
}


def _docker(*args, check=True, timeout=600):
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if check and done.returncode != 0:
        pytest.fail(f"docker {args[0]} failed:\n{done.stdout[-4000:]}\n{done.stderr[-4000:]}")
    return done.stdout.strip()


@pytest.fixture
def docker_names():
    """A network, a volume and container names, removed afterwards."""
    prefix = f"elpio-it-{uuid.uuid4().hex[:8]}"
    names = {k: f"{prefix}-{k}" for k in ("net", "src", "fill", "registry", "app")}
    _docker("network", "create", names["net"])
    yield names
    _docker("rm", "-f", names["app"], names["registry"], names["fill"], check=False)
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


@pytest.mark.parametrize("runtime", sorted(SOURCES))
def test_default_builder_builds_a_function_that_answers(docker_names, tmp_path, runtime):
    net, src = docker_names["net"], docker_names["src"]
    _docker("run", "-d", "--name", docker_names["registry"], "--network", net,
            "-p", "127.0.0.1::5000", "registry:3")
    inspect = f'{{{{(index .NetworkSettings.Networks "{net}").IPAddress}}}}'
    # The lifecycle speaks plain HTTP to a private address, as in a cluster.
    registry = _docker("inspect", "-f", inspect, docker_names["registry"]) + ":5000"

    # What git-clone leaves on a volume: files only user 65532 can change, and
    # lost+found. Installing the dependencies must not need to write there.
    for name, text in SOURCES[runtime].items():
        (tmp_path / name).write_text(text)
    fill = docker_names["fill"]
    _docker("create", "--name", fill, "-v", f"{src}:/src", "alpine:3.20", "sh", "-c",
            "mkdir /src/svc && cp /in/* /src/svc/ && chmod 644 /src/svc/*"
            " && chown -R 65532:65532 /src && mkdir -m 700 /src/lost+found")
    _docker("cp", f"{tmp_path}/.", f"{fill}:/in")
    _docker("start", "-a", fill)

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
        "--cap-drop", "ALL",
        "-v", f"{src}:/workspace/source",
        "--tmpfs", "/build:exec,mode=0777", "--tmpfs", "/layers:exec,mode=0777",
        "--tmpfs", "/results:mode=0777",
        *env, "--entrypoint", "sh", builder, "-c", step["script"] + "\necho; cat /results/digest",
    )
    # runAsNonRoot only accepts a user given by number.
    user = _docker("inspect", "-f", "{{.Config.User}}", builder).partition(":")[0]
    assert user.isdigit() and user != "0"
    digest = out.splitlines()[-1]
    assert digest.startswith("sha256:"), out[-4000:]

    # Docker accepts plain HTTP from the loopback address only.
    published = _docker("port", docker_names["registry"], "5000/tcp").splitlines()[0]
    _docker("run", "-d", "--name", docker_names["app"], "-e", "PORT=8080",
            "-p", "127.0.0.1::8080", f"{published}/check@{digest}")
    address = _docker("port", docker_names["app"], "8080/tcp").splitlines()[0]
    assert _get(f"http://{address}/") == GREETING
