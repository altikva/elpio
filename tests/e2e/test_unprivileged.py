# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2027-01-01
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2027 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: With ``unprivileged``, an image that runs as a user starts, and
#              one that runs as root is refused, with the reason in the state.

import json
import os
import subprocess
import time

import pytest

ENGINE = os.getenv("ELPIO_ENGINE", "knative").lower()
pytestmark = pytest.mark.e2e

NS = "default"
IMAGES = {
    "runs-as-user": {"repository": "ghcr.io/knative/helloworld-go", "tag": "latest"},
    "runs-as-root": {"repository": "registry.k8s.io/e2e-test-images/agnhost", "tag": "2.47"},
}


def _kubectl(*args, check=True, feed=None):
    done = subprocess.run(["kubectl", *args], check=check, capture_output=True, text=True, input=feed)
    return done.stdout.strip()


def _until(name, expected, *words, timeout=180):
    end = time.time() + timeout
    while True:
        status = json.loads(_kubectl("get", "elpioservice", name, "-n", NS, "-o", "json")).get("status") or {}
        ready = next((c for c in status.get("conditions") or [] if c["type"] == "Ready"), {})
        shown = (status.get("ready"), ready.get("reason"))
        if shown == expected and all(word in ready.get("message", "") for word in words):
            return
        assert time.time() < end, f"{name}: not {expected} {words} within {timeout}s: {ready}"
        time.sleep(2)


def _service(name, unprivileged):
    spec = {"image": IMAGES[name], "scaling": {"minScale": 1}, "unprivileged": unprivileged}
    service = {
        "apiVersion": "elpio.io/v1alpha1",
        "kind": "ElpioService",
        "metadata": {"name": name, "namespace": NS},
        "spec": spec,
    }
    _kubectl("apply", "-f", "-", feed=json.dumps(service))


@pytest.fixture
def services():
    for name in IMAGES:
        _service(name, True)
    yield
    _kubectl("delete", "elpioservice", *IMAGES, "-n", NS, "--ignore-not-found", check=False)


def test_an_image_that_runs_as_root_is_refused_with_the_reason(services):
    _until("runs-as-user", (True, "Reconciled"))
    _until("runs-as-root", (False, "PodCannotStart"), "CreateContainerConfigError", "root")

    label = "serving.knative.dev/service" if ENGINE == "knative" else "elpio.io/service"
    pods = json.loads(_kubectl("get", "pods", "-n", NS, "-l", f"{label}=runs-as-user", "-o", "json"))["items"]
    # The proxy that Knative adds has its own settings.
    containers = [c for pod in pods for c in pod["spec"]["containers"] if c["name"] != "queue-proxy"]
    assert containers
    for container in containers:
        assert container["securityContext"]["runAsNonRoot"] is True
        assert container["securityContext"]["capabilities"]["drop"] == ["ALL"]
        assert container["securityContext"]["allowPrivilegeEscalation"] is False
        assert container["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
