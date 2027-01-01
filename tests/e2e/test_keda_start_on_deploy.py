# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2027-01-01
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2027 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: With ``scaling.startOnDeploy`` and the KEDA engine, each version
#              starts once without a request, says whether it works, and sleeps.

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

import pytest

_ENGINE = os.getenv("ELPIO_ENGINE", "knative").lower()
pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(_ENGINE != "keda", reason=f"keda-engine e2e (ELPIO_ENGINE={_ENGINE})"),
]

NS = "default"
GOOD = {"repository": "ghcr.io/knative/helloworld-go", "tag": "latest"}


def _kubectl(*args, check=True, feed=None):
    done = subprocess.run(["kubectl", *args], check=check, capture_output=True, text=True, input=feed)
    return done.stdout.strip()


def _apply(name, start=True, **spec):
    service = {
        "apiVersion": "elpio.io/v1alpha1",
        "kind": "ElpioService",
        "metadata": {"name": name, "namespace": NS},
        "spec": {"image": GOOD, **spec, "scaling": {"minScale": 0, "startOnDeploy": start}},
    }
    _kubectl("apply", "-f", "-", feed=json.dumps(service))


def _state(name):
    service = json.loads(_kubectl("get", "elpioservice", name, "-n", NS, "-o", "json"))
    status = service.get("status") or {}
    ready = next((c for c in status.get("conditions") or [] if c["type"] == "Ready"), {})
    current = status.get("observedGeneration") == service["metadata"]["generation"]
    return (ready.get("status"), ready.get("reason")) if current else None


def _pods(name):
    return int(_kubectl("get", "deploy", name, "-n", NS, "-o", "jsonpath={.status.replicas}", check=False) or 0)


def _until(what, read, expected, timeout):
    end = time.time() + timeout
    while (got := read()) != expected:
        assert time.time() < end, f"{what}: {got} and not {expected} after {timeout}s"
        time.sleep(1)


def _stays(what, read, expected, seconds):
    end = time.time() + seconds
    while time.time() < end:
        got = read()
        assert got == expected, f"{what}: {got} and not {expected}"
        time.sleep(1)


def _minimum(name, pods):
    patch = json.dumps({"spec": {"minReplicaCount": pods}})
    _kubectl("patch", "scaledobject", name, "-n", NS, "--type=merge", "-p", patch)


@pytest.fixture
def clean():
    yield
    names = ["min-of-one", "starts", "cannot-start", "starts-late"]
    _kubectl("delete", "elpioservice", *names, "-n", NS, "--ignore-not-found", check=False)
    _kubectl("delete", "secret", "starts-late", "-n", NS, "--ignore-not-found", check=False)


def test_keda_keeps_a_pod_for_a_minimum_of_one_and_then_lets_it_go(clean):
    """What the setting stands on, without the setting: no request is ever sent."""
    _apply("min-of-one", start=False)
    _until("state", lambda: _state("min-of-one"), ("True", "NotStarted"), 90)
    _minimum("min-of-one", 1)
    _until("pods", lambda: _pods("min-of-one"), 1, 60)
    _stays("pods with a minimum of one", lambda: _pods("min-of-one"), 1, 45)  # three turns of KEDA
    _minimum("min-of-one", 0)
    _until("pods with a minimum of zero", lambda: _pods("min-of-one"), 0, 120)


def test_each_version_starts_once_and_says_whether_it_works(clean):
    begun = time.time()
    _apply("starts")
    _apply("cannot-start", image={**GOOD, "tag": "does-not-exist"})
    # Kubernetes refuses to create the container until the Secret is there.
    _apply("starts-late", envFrom=[{"secretRef": {"name": "starts-late"}}])

    # No request is sent. It is ready only once it has started.
    _kubectl("wait", "--for=condition=Ready", "elpioservice/starts", "-n", NS, "--timeout=150s")
    assert _state("starts") == ("True", "Reconciled")
    _until("pods once started", lambda: _pods("starts"), 0, 120)

    _until("wrong image", lambda: _state("cannot-start"), ("False", "PodCannotStart"), 90)
    _until("no Secret", lambda: _state("starts-late"), ("False", "PodCannotStart"), 90)

    # Another spec, and the same pod: nothing starts.
    _apply("starts", ingress={"host": "starts.example.com"})
    _until("state after the change", lambda: _state("starts"), ("True", "Reconciled"), 30)
    _stays("pods after a change of the ingress", lambda: _pods("starts"), 0, 40)

    # An operator that starts reads every service again. This one runs next to the first.
    operator = subprocess.Popen(
        [sys.executable, "-m", "kopf", "run", "-m", "elpio.operator.handlers", "--standalone"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _stays("pods when the operator starts again", lambda: _pods("starts"), 0, 40)
        assert operator.poll() is None, "the second operator stopped"
    finally:
        operator.terminate()
        operator.wait(timeout=30)
    assert _state("starts") == ("True", "Reconciled")

    # More than three minutes after its start, the late one is still tried.
    time.sleep(max(0, begun + 200 - time.time()))
    assert _state("starts-late") == ("False", "PodCannotStart")
    assert _pods("starts-late") == 1
    _kubectl("create", "secret", "generic", "starts-late", "-n", NS, "--from-literal=A=1")
    _until("the late one", lambda: _state("starts-late"), ("True", "Reconciled"), 90)
    _until("pods of the late one", lambda: _pods("starts-late"), 0, 120)

    # The wrong one keeps its pod until the ten minutes are over: they are made to be.
    assert _pods("cannot-start") == 1
    ago = (datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    patch = json.dumps({"status": {"startingSince": ago}})
    _kubectl("patch", "elpioservice", "cannot-start", "-n", NS, "--subresource=status", "--type=merge", "-p", patch)
    _until("pods of the wrong image", lambda: _pods("cannot-start"), 0, 120)
    assert _state("cannot-start") == ("False", "PodCannotStart")
