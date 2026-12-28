# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-06
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: e2e for the KEDA-engine request-driven scale-to-zero path: a
#              request through the keda-http-add-on interceptor wakes a
#              0-replica ElpioService, which then settles back to zero. Then a
#              change of its scaling metric leaves one autoscaler.
"""End-to-end request-driven scale-to-zero on the KEDA engine.

Skipped unless ``ELPIO_E2E=1``. Prerequisites in the cluster:
  * KEDA + the keda-http-add-on (``task keda-http-install``),
  * the Elpio operator running with ``ELPIO_ENGINE=keda``.

The flow this asserts:

    deploy examples/hello-keda.yaml
        -> the operator renders an InterceptorRoute and a ScaledObject (+ Deployment, Service)
        -> idle: the Deployment sits at 0 replicas
        -> a request through the add-on interceptor wakes it: 0 -> N
        -> after the scaledown window, it settles back to 0.

Then the metric goes to cpu and back to requests: the ScaledObject stays the same one, the
route goes and comes back, and the service must answer. Last, another request metric and
target: only the route changes, and the autoscaler has to follow.
"""

import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

# KEDA-engine path: the wake request must traverse the keda-http-add-on
# interceptor. Skip unless the operator under test is running the keda engine.
_ENGINE = os.getenv("ELPIO_ENGINE", "knative").lower()
pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(_ENGINE != "keda", reason=f"keda-engine e2e (ELPIO_ENGINE={_ENGINE})"),
]

NS = "default"
NAME = "hello-keda"
HOST = f"{NAME}.{NS}"  # matches the InterceptorRoute host the engine renders
INTERCEPTOR = "keda-add-ons-http-interceptor-proxy.keda:8080"
MANIFEST = Path(__file__).resolve().parents[2] / "examples" / "hello-keda.yaml"


def _kubectl(*args: str, check: bool = True) -> str:
    return subprocess.run(
        ["kubectl", *args], check=check, capture_output=True, text=True
    ).stdout.strip()


def _wait(predicate, *, timeout: float, interval: float = 5.0, what: str = "condition"):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"timed out after {timeout}s waiting for {what} (last={last!r})")


def _replicas() -> int:
    out = _kubectl(
        "get", "deploy", NAME, "-n", NS, "-o", "jsonpath={.status.replicas}", check=False
    )
    return int(out) if out.strip() else 0


def _curl(url: str) -> str:
    return _kubectl(
        "run", "elpio-keda-curl", "-n", NS, "--rm", "-i", "--restart=Never",
        "--image=curlimages/curl:8.8.0", "--",
        "-sS", "-m", "60", "-H", f"Host: {HOST}", url,
    )


def _curl_through_interceptor() -> str:
    # An in-cluster request to the add-on interceptor with the app's Host header
    # is what wakes the target of a route at zero.
    return _curl(f"http://{INTERCEPTOR}/")


def _items(kind: str) -> list:
    return json.loads(_kubectl("get", kind, "-n", NS, "-o", "json", "--show-managed-fields"))["items"]


def _autoscalers() -> dict:
    """What scales the service, by kind, and the route of its requests."""
    return {
        "http": [o["metadata"]["name"] for o in _items("interceptorroute")],
        "triggers": [t["type"] for o in _items("scaledobject") for t in o["spec"]["triggers"]],
        "hpa": [
            o["metadata"]["name"]
            for o in _items("hpa")
            if o["spec"]["scaleTargetRef"]["name"] == NAME
        ],
    }


def _tell(what: str) -> None:
    """Show the state as annotations of the run, for a failure that is over when it is read."""
    service = _items("elpioservice")
    state = {
        "autoscalers": _autoscalers(),
        "status": [o.get("status") for o in service],
        "scaledobjects": [
            {
                **{k: o["metadata"].get(k) for k in ("name", "ownerReferences", "managedFields")},
                "triggers": o["spec"]["triggers"],
                "status": o.get("status"),
            }
            for o in _items("scaledobject")
        ],
        "events": [
            f"{e['involvedObject']['kind']} {e['reason']}: {e['message']}"
            for e in _items("events")
            if e["type"] == "Warning"
        ][-8:],
    }
    for scaled in state["scaledobjects"]:
        scaled["managedFields"] = [f["manager"] for f in scaled["managedFields"] or []]
    for key, value in state.items():
        print(f"::error::{what}: {key}: {json.dumps(value)[:3500]}")


class _Pods(threading.Thread):
    """The fewest ready pods seen while a change goes on."""

    def __init__(self):
        super().__init__(daemon=True)
        self.over = threading.Event()
        self.counts, self.failed = [], 0

    def run(self):
        while not self.over.is_set():
            path = "jsonpath={.spec.replicas} {.status.readyReplicas}"
            command = ["kubectl", "get", "deploy", NAME, "-n", NS, "-o", path]
            got = subprocess.run(command, capture_output=True, text=True)
            # A read that fails says nothing about the pods. No ready pod is an empty field.
            if got.returncode == 0:
                counts = got.stdout.split()
                self.counts.append(min(map(int, counts)) if len(counts) == 2 else 0)
            elif "NotFound" in got.stderr:
                self.counts.append(0)
            else:
                self.failed += 1
            self.over.wait(0.5)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *_):
        self.over.set()
        self.join()


def _patch(spec: dict) -> None:
    _kubectl("patch", "elpioservice", NAME, "-n", NS, "--type=merge", "-p", json.dumps({"spec": spec}))


def _applied() -> bool:
    [live] = _items("elpioservice")
    status = live.get("status") or {}
    shown = {c["type"]: c["status"] for c in status.get("conditions") or []}
    current = status.get("observedGeneration") == live["metadata"]["generation"]
    return current and shown.get("SpecApplied") == "True"


def _ready() -> bool:
    [live] = _items("elpioservice")
    return bool((live.get("status") or {}).get("ready"))


def _measured() -> list:
    """What the autoscaler of the service measures, and its target."""
    return [
        (m["external"]["metric"]["name"], m["external"]["target"].get("averageValue"))
        for o in _items("hpa")
        if o["spec"]["scaleTargetRef"]["name"] == NAME
        for m in o["spec"]["metrics"]
        if m["type"] == "External"
    ]


def _scale_on(metric: str, target: int, measure: str = "") -> None:
    http = bool(measure)

    def settled():
        found = _autoscalers()
        return (
            found["http"] == ([NAME] if http else [])
            and found["triggers"] == ["external-push" if http else "cpu"]
            and len(found["hpa"]) == 1
            and _measured() == ([(f"s0-http_{NAME}_{measure}", str(target))] if http else [])
            and _applied()
            and _ready()
        )

    started = time.time()
    with _Pods() as pods:
        _patch({"scaling": {"metric": metric, "target": target}})
        try:
            _wait(settled, timeout=120, interval=1, what=f"one autoscaler, on {metric}")
            took = time.time() - started
            # Something could come back a moment later.
            time.sleep(20)
            assert settled(), f"not the {metric} autoscaler alone: {_autoscalers()} {_measured()}"
        except AssertionError:
            _tell(f"metric {metric}")
            raise
    assert len(pods.counts) > 10 * pods.failed, f"too many failed reads: {pods.failed}"
    assert min(pods.counts) >= 2, f"fewer pods during the change to {metric}: {pods.counts}"
    print(f"::notice::to {metric} in {took:.0f} s, pods seen: {sorted(set(pods.counts))}")


@pytest.fixture(scope="module")
def deployed():
    _kubectl("apply", "-f", str(MANIFEST))
    _wait(
        lambda: _kubectl(
            "get", "interceptorroute", NAME, "-n", NS, "-o", "jsonpath={.metadata.name}", check=False
        )
        == NAME,
        timeout=60,
        what="InterceptorRoute created",
    )
    yield
    _kubectl("delete", "-f", str(MANIFEST), "--ignore-not-found", check=False)


def test_request_wakes_then_scales_back_to_zero(deployed):
    # Idle: the add-on holds the target at zero.
    _wait(lambda: _replicas() == 0, timeout=180, what="initial scale-to-zero")

    try:
        # Ready says that a request can wake it: no other wait before the first one.
        _wait(_ready, timeout=120, interval=1, what="a ready service at zero")
        assert _replicas() == 0
        # A request through the interceptor must wake it.
        assert "Hello" in _curl_through_interceptor()
    except (AssertionError, subprocess.CalledProcessError):
        _tell("wake-up")
        raise
    assert _wait(lambda: _replicas() >= 1, timeout=90, what="scale up on request")

    # After the scaledown window it returns to zero.
    assert _wait(lambda: _replicas() == 0, timeout=420, what="scale back to zero")


def test_changing_the_metric_keeps_the_pods_and_one_autoscaler(deployed, capsys):
    # The order of the README. Two pods, to see one go.
    _patch({"scaling": {"minScale": 2}, "resources": {"requests": {"cpu": "50m"}}})
    _wait(_applied, timeout=60, interval=1, what="the new minimum")
    _wait(lambda: _replicas() == 2, timeout=120, what="two pods without a request")
    _kubectl("rollout", "status", f"deploy/{NAME}", "-n", NS, "--timeout=120s")
    direct = f"http://{NAME}.{NS}:8080/"
    assert "Hello" in _curl(direct)

    with capsys.disabled():
        _scale_on("cpu", 80)
    assert "Hello" in _curl(direct)
    # The address of before no longer answers for the service.
    _wait(lambda: "Hello" not in _curl_through_interceptor(), timeout=60, what="the cut")

    with capsys.disabled():
        _scale_on("rps", 80, "rate")
    assert "Hello" in _curl_through_interceptor()

    with capsys.disabled():
        _scale_on("concurrency", 50, "concurrency")
    assert "Hello" in _curl_through_interceptor()
