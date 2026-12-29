# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-29
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: What a service on the KEDA engine says of an image that does not
#              exist, on a cluster: at its first version, once corrected, asleep
#              and woken, and in an update while the version before answers.

import json
import os
import subprocess
import time

import pytest

_ENGINE = os.getenv("ELPIO_ENGINE", "knative").lower()
pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(_ENGINE != "keda", reason=f"keda-engine e2e (ELPIO_ENGINE={_ENGINE})"),
]

NS, NAME = "default", "image-state"
GOOD, WRONG = "latest", "does-not-exist"
INTERCEPTOR = "http://keda-add-ons-http-interceptor-proxy.keda:8080/"


def _kubectl(*args, check=True, feed=None):
    done = subprocess.run(["kubectl", *args], check=check, capture_output=True, text=True, input=feed)
    return done.stdout.strip()


def _state():
    service = json.loads(_kubectl("get", "elpioservice", NAME, "-n", NS, "-o", "json"))
    status = service.get("status") or {}
    ready = next((c for c in status.get("conditions") or [] if c["type"] == "Ready"), {})
    current = status.get("observedGeneration") == service["metadata"]["generation"]
    return current, status.get("ready"), ready.get("reason"), ready.get("message", "")


def _until(expected, timeout, *words):
    end = time.time() + timeout
    while time.time() < end:
        current, ready, reason, message = _state()
        if current and (ready, reason) == expected and all(word in message for word in words):
            return
        time.sleep(2)
    raise AssertionError(f"not {expected} {words} within {timeout}s: {_state()}")


def _ask():
    return _kubectl(
        "run", "image-state-curl", "-n", NS, "--rm", "-i", "--restart=Never",
        "--image=curlimages/curl:8.8.0", "--",
        "-sS", "-m", "40", "-H", f"Host: {NAME}.{NS}", INTERCEPTOR, check=False,
    )


def _tag(tag):
    patch = {"spec": {"image": {"tag": tag}}}
    _kubectl("patch", "elpioservice", NAME, "-n", NS, "--type=merge", "-p", json.dumps(patch))


def _pods():
    return _kubectl("get", "deploy", NAME, "-n", NS, "-o", "jsonpath={.status.replicas}") or "0"


@pytest.fixture
def wrong_image():
    service = {
        "apiVersion": "elpio.io/v1alpha1",
        "kind": "ElpioService",
        "metadata": {"name": NAME, "namespace": NS},
        "spec": {
            "image": {"repository": "ghcr.io/knative/helloworld-go", "tag": WRONG},
            "scaling": {"minScale": 0, "metric": "concurrency"},
        },
    }
    _kubectl("apply", "-f", "-", feed=json.dumps(service))
    yield
    _kubectl("delete", "elpioservice", NAME, "-n", NS, "--ignore-not-found", check=False)


def test_the_state_follows_what_the_image_is_worth(wrong_image):
    image = "ghcr.io/knative/helloworld-go:"
    end = time.time() + 90
    while _state()[2] not in ("NotStarted", "PodCannotStart"):
        assert time.time() < end, f"no state: {_state()}"
        time.sleep(1)
    assert "Hello" not in _ask()
    _until((False, "PodCannotStart"), 60, image + WRONG)

    _tag(GOOD)
    end = time.time() + 120
    while "Hello" not in _ask():
        assert time.time() < end, f"the corrected image does not answer: {_state()}"
    _until((True, "Reconciled"), 60)

    # Asleep, it is still the version that worked. The delay of the autoscaler is cut for the test.
    _kubectl(
        "patch", "scaledobject", NAME, "-n", NS, "--type=merge", "-p", '{"spec":{"cooldownPeriod":5}}'
    )
    end = time.time() + 240
    while _pods() != "0":
        assert time.time() < end, "the service does not go to sleep"
        time.sleep(3)
    time.sleep(35)  # two turns of the timer
    assert _state()[1:3] == (True, "Reconciled")
    assert "Hello" in _ask()

    _tag(WRONG)
    _until((False, "PodCannotStart"), 90, image + WRONG, "The version before still answers")
    assert "Hello" in _ask()
    _tag(GOOD)
    _until((True, "Reconciled"), 90)
