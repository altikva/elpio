# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: End-to-end test of the rollback command, on both engines.

"""Runs with ``ELPIO_E2E=1``, a cluster and the operator, like the other e2e tests."""

import json
import os
import subprocess
import sys
import time

import pytest

ENGINE = os.getenv("ELPIO_ENGINE", "knative").lower()
pytestmark = pytest.mark.e2e

NS = "default"
NAME = "back"
IMAGE = {"repository": "ghcr.io/knative/helloworld-go", "tag": "latest"}


def _kubectl(*args, check=True, **more):
    return subprocess.run(
        ["kubectl", *args], check=check, capture_output=True, text=True, **more
    ).stdout.strip()


def _wait(predicate, *, timeout, what):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(2)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


def _elpio(*args):
    return subprocess.run(
        [sys.executable, "-m", "elpio.cli", *args], capture_output=True, text=True
    )


def _deploy(target, image=IMAGE):
    """Apply the whole file of a service that answers "Hello <target>!"."""
    spec = {"image": image, "env": [{"name": "TARGET", "value": target}]}
    service = {
        "apiVersion": "elpio.io/v1alpha1",
        "kind": "ElpioService",
        "metadata": {"name": NAME, "namespace": NS},
        "spec": spec,
    }
    _kubectl("apply", "-f", "-", input=json.dumps(service))


def _revisions():
    out = _kubectl(
        "get", "revisions.serving.knative.dev", "-n", NS,
        "-l", f"serving.knative.dev/service={NAME}", "-o", "json",
    )  # fmt: skip
    return {
        item["metadata"]["name"]: any(
            c["type"] == "Ready" and c["status"] == "True"
            for c in item.get("status", {}).get("conditions", [])
        )
        for item in json.loads(out)["items"]
    }


def _new_revision(known, *, ready=True):
    """The revision that a change made, once it is ready (or as soon as it is there)."""
    found = []

    def there():
        found[:] = [n for n, ok in _revisions().items() if n not in known and (ok or not ready)]
        return found

    _wait(there, timeout=180, what="a new revision")
    return found[0]


def _answers(target):
    url = f"http://{NAME}.{NS}.svc.cluster.local"
    out = _kubectl("exec", "-n", NS, "back-client", "--", "curl", "-sS", "-m", "60", url, check=False)
    return out == f"Hello {target}!"


@pytest.fixture
def cleanup():
    yield
    _kubectl("delete", "elpioservice", NAME, "-n", NS, "--ignore-not-found", check=False)
    _kubectl("delete", "pod", "back-client", "-n", NS, "--ignore-not-found", "--now", check=False)


@pytest.mark.skipif(ENGINE != "knative", reason="the revisions are those of Knative")
def test_rollback_and_back_to_the_latest(cleanup):
    _kubectl(
        "run", "back-client", "-n", NS, "--image=curlimages/curl:8.11.1",
        "--restart=Never", "--command", "--", "sleep", "infinity",
    )  # fmt: skip
    _kubectl("wait", "pod/back-client", "-n", NS, "--for=condition=Ready", "--timeout=120s")

    _deploy("one")
    first = _new_revision([])
    _wait(lambda: _answers("one"), timeout=120, what="the first version")
    _deploy("two")
    second = _new_revision([first])
    _wait(lambda: _answers("two"), timeout=120, what="the second version")

    done = _elpio("rollback", NAME, "-n", NS)
    assert done.returncode == 0, done.stderr
    assert first in done.stdout
    _wait(lambda: _answers("one"), timeout=60, what="the first version again")

    # A new version waits, as the command said.
    _deploy("three")
    third = _new_revision([first, second])
    time.sleep(10)
    assert _answers("one")
    done = _elpio("rollback", NAME, "-n", NS, "--to-latest")
    assert done.returncode == 0, done.stderr
    _wait(lambda: _answers("three"), timeout=60, what="the third version")

    # A version that cannot start: the one before it still serves, and stays.
    _deploy("four", {**IMAGE, "tag": "does-not-exist"})
    _new_revision([first, second, third], ready=False)
    done = _elpio("rollback", NAME, "-n", NS)
    assert done.returncode == 0, done.stderr
    assert third in done.stdout
    assert _answers("three")


@pytest.mark.skipif(ENGINE != "keda", reason="Knative has revisions")
def test_rollback_says_no_without_a_change(cleanup):
    _deploy("one")
    where = ("get", "elpioservice", NAME, "-n", NS, "-o")
    _wait(
        lambda: _kubectl(*where, "jsonpath={.status.engine}") == "keda",
        timeout=120,
        what="the service",
    )
    before = _kubectl(*where, "jsonpath={.metadata.generation}")
    done = _elpio("rollback", NAME, "-n", NS)
    assert done.returncode == 1
    assert "keeps no previous revision" in done.stderr
    assert _kubectl(*where, "jsonpath={.metadata.generation}") == before
