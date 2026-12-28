# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-28
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: The spec wins over a change made by hand, and an unchanged spec writes nothing.

"""The spec wins over a change made by hand, and an unchanged spec writes nothing.

The operator looks at a resource again when an annotation of it changes: that is how a
test asks for one more pass.
"""

import base64
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

# The cluster of either leg would do: once is enough.
_ENGINE = os.getenv("ELPIO_ENGINE", "knative").lower()
pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(_ENGINE != "knative", reason="runs in the knative leg only"),
]

NS = "forced"
SERVICE = {
    "apiVersion": "elpio.io/v1alpha1",
    "kind": "ElpioService",
    "metadata": {"name": "web", "namespace": NS},
    "spec": {
        "image": {"repository": "ghcr.io/knative/helloworld-go", "tag": "latest"},
        "port": 8080,
        "scaling": {"minScale": 0, "maxScale": 3, "metric": "concurrency"},
    },
}
TENANT = {
    "apiVersion": "elpio.io/v1alpha1",
    "kind": "ElpioTenant",
    "metadata": {"name": "forced-tenant"},
    "spec": {"resourceQuota": {"pods": 5}},
}
MAX_SCALE = "autoscaling.knative.dev/max-scale"
# The command of the release notes: who else changed a field of an object that Elpio renders.
OTHERS = (
    '{{range .items}}{{$o := .}}{{range .metadata.managedFields}}{{if not .subresource}}'
    '{{if ne .manager "elpio"}}{{$o.kind}} {{$o.metadata.namespace}}/{{$o.metadata.name}}: '
    '{{.manager}}{{"\\n"}}{{end}}{{end}}{{end}}{{end}}'
)


def _kubectl(*args, stdin=None, check=True):
    done = subprocess.run(["kubectl", *args], input=stdin, capture_output=True, text=True)
    assert not check or done.returncode == 0, done.stderr
    return done.stdout.strip()


def _get(*args):
    return json.loads(_kubectl("get", *args, "-o", "json", "--show-managed-fields"))


@pytest.fixture
def tell(capsys):
    """Leave a finding as an annotation of the run, also when the test passes."""

    def write(title, text):
        with capsys.disabled():
            print(f"\n::notice title={title}::{text}")

    return write


def _wait(predicate, what, timeout=120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return
        time.sleep(2)
    raise AssertionError(f"timed out after {timeout}s waiting for {what}")


def _condition(live, kind):
    found = (live.get("status") or {}).get("conditions") or []
    return next((c["status"] for c in found if c["type"] == kind), None)


_PASSES = iter(range(1, 1000))


def _pass(*target):
    """Ask the operator for one more pass, and wait until it is over."""
    number = f"pass-{next(_PASSES)}"
    _kubectl("annotate", *target, f"e2e.test/pass={number}", "--overwrite")

    def handled():
        seen = _get(*target)["metadata"]["annotations"]
        return number in seen.get("kopf.zalando.org/last-handled-configuration", "")

    _wait(handled, f"the operator to handle {number}")
    assert _condition(_get(*target), "SpecApplied") == "True"


@pytest.fixture(scope="module")
def web():
    _kubectl("create", "namespace", NS)
    _kubectl("apply", "-f", "-", stdin=json.dumps(SERVICE))
    target = ("elpioservice", "web", "-n", NS)
    _wait(lambda: _condition(_get(*target), "Ready") == "True", "the service to be ready", 240)
    yield target
    _kubectl("delete", "namespace", NS, "--wait=false", check=False)


def _ksvc():
    return _get("ksvc", "web", "-n", NS)


def _max_scale(ksvc):
    return ksvc["spec"]["template"]["metadata"]["annotations"][MAX_SCALE]


def test_a_field_changed_by_hand_goes_back_to_the_spec(web):
    change = {"spec": {"template": {"metadata": {"annotations": {MAX_SCALE: "9"}}}}}
    _kubectl(
        "patch", "ksvc", "web", "-n", NS, "--type=merge", "--field-manager=by-hand",
        "-p", json.dumps(change),
    )
    assert _max_scale(_ksvc()) == "9"
    listed = _kubectl(
        "get", "ksvc", "-A", "-l", "app.kubernetes.io/managed-by=elpio",
        "--show-managed-fields", "-o", f"go-template={OTHERS}",
    )
    assert f"Service {NS}/web: by-hand" in listed.splitlines()

    _pass(*web)

    assert _max_scale(_ksvc()) == "3"


def test_a_pass_without_a_change_writes_nothing(web):
    _wait(
        lambda: _condition(_ksvc(), "Ready") == "True"
        and _ksvc()["status"]["observedGeneration"] == _ksvc()["metadata"]["generation"],
        "the Knative service to settle",
    )
    time.sleep(5)
    before = _ksvc()["metadata"]["resourceVersion"]
    _pass(*web)
    assert _ksvc()["metadata"]["resourceVersion"] == before


def test_a_policy_that_rewrites_a_value_does_not_make_a_revision_at_each_pass(web, tell):
    kinds = _kubectl("api-resources", "--api-group=admissionregistration.k8s.io", "-o", "name")
    if "mutatingadmissionpolicies" not in kinds:
        tell("rewriting policy", "not tried, this cluster has no MutatingAdmissionPolicy")
        pytest.skip("this cluster has no MutatingAdmissionPolicy")
    versions = _kubectl("api-versions").splitlines()
    group = "admissionregistration.k8s.io"
    version = next(v for v in ("v1", "v1beta1", "v1alpha1") if f"{group}/{v}" in versions)
    path = "/spec/template/metadata/annotations/" + MAX_SCALE.replace("/", "~1")
    rule = {
        "apiGroups": ["serving.knative.dev"],
        "apiVersions": ["*"],
        "operations": ["CREATE", "UPDATE"],
        "resources": ["services"],
    }
    policy = {
        "apiVersion": f"{group}/{version}",
        "kind": "MutatingAdmissionPolicy",
        "metadata": {"name": "e2e-rewrite"},
        "spec": {
            "matchConstraints": {"resourceRules": [rule]},
            "matchConditions": [
                {"name": "ours", "expression": f"object.metadata.namespace == '{NS}'"}
            ],
            "failurePolicy": "Fail",
            "reinvocationPolicy": "Never",
            "mutations": [
                {
                    "patchType": "JSONPatch",
                    "jsonPatch": {
                        "expression": f'[JSONPatch{{op: "add", path: "{path}", value: "7"}}]'
                    },
                }
            ],
        },
    }
    binding = {
        "apiVersion": f"{group}/{version}",
        "kind": "MutatingAdmissionPolicyBinding",
        "metadata": {"name": "e2e-rewrite"},
        "spec": {"policyName": "e2e-rewrite"},
    }
    both = json.dumps({"apiVersion": "v1", "kind": "List", "items": [policy, binding]})
    _kubectl("apply", "-f", "-", stdin=both)
    try:

        def rewritten():
            _pass(*web)
            return _max_scale(_ksvc()) == "7"

        _wait(rewritten, "the policy to rewrite the value")
        generation = _ksvc()["metadata"]["generation"]
        for _ in range(2):
            _pass(*web)
        live = _ksvc()
        assert (live["metadata"]["generation"], _max_scale(live)) == (generation, "7")
        tell("rewriting policy", f"two passes without a new generation, with {version}")
    finally:
        _kubectl("delete", "-f", "-", "--ignore-not-found", stdin=both)


def test_a_quota_changed_by_hand_goes_back_to_the_spec():
    target = ("elpiotenant", "forced-tenant")
    quota = ("resourcequota", "elpio-quota", "-n", "forced-tenant")
    _kubectl("apply", "-f", "-", stdin=json.dumps(TENANT))
    try:
        _wait(lambda: _condition(_get(*target), "SpecApplied") == "True", "the tenant")
        change = json.dumps({"spec": {"hard": {"pods": "50"}}})
        _kubectl("patch", *quota, "--type=merge", "--field-manager=by-hand", "-p", change)
        _pass(*target)
        assert _get(*quota)["spec"]["hard"]["pods"] == "5"
    finally:
        _kubectl("delete", *target, "--wait=false", check=False)


def test_the_keys_of_a_tenant_secret_follow_the_spec():
    target = ("elpiotenant", "forced-secret")
    secret = ("secret", "registry", "-n", "forced-secret")

    def write(**data):
        spec = {"secrets": [{"name": "registry", "data": data}]}
        tenant = {**TENANT, "metadata": {"name": "forced-secret"}, "spec": spec}
        _kubectl("apply", "-f", "-", stdin=json.dumps(tenant))

    write(a="1", b="2")
    try:
        _wait(lambda: _condition(_get(*target), "SpecApplied") == "True", "the tenant")
        _pass(*target)
        before = _get(*secret)
        assert before["data"] == {"a": "MQ==", "b": "Mg=="}
        _pass(*target)
        assert _get(*secret)["metadata"]["resourceVersion"] == before["metadata"]["resourceVersion"]

        change = json.dumps({"data": {"a": "OQ=="}})
        _kubectl("patch", *secret, "--type=merge", "--field-manager=by-hand", "-p", change)
        _pass(*target)
        assert _get(*secret)["data"] == {"a": "MQ==", "b": "Mg=="}

        write(a="1")
        _pass(*target)
        assert _get(*secret)["data"] == {"a": "MQ=="}
    finally:
        _kubectl("delete", *target, "--wait=false", check=False)


def test_a_secret_of_an_earlier_version_follows_the_spec_too(web):
    """Up to 0.2.0 the keys were written through stringData."""
    target = ("secret", "earlier", "-n", NS)

    def write(**keys):
        meta = {"name": "earlier", "namespace": NS}
        secret = {"apiVersion": "v1", "kind": "Secret", "metadata": meta, **keys}
        _kubectl(
            "apply", "--server-side", "--force-conflicts", "--field-manager=elpio",
            "-f", "-", stdin=json.dumps(secret),
        )
        return _get(*target)["data"]

    both = {"a": "MQ==", "b": "Mg=="}
    assert write(stringData={"a": "1", "b": "2"}) == both
    assert write(data=both) == both
    assert write(data={"a": "MQ=="}) == {"a": "MQ=="}


def test_the_text_of_a_refusal_is_not_repeated():
    """The refusal quotes a value of the Secret; the operator keeps it to itself."""
    canary = "c4nary-value"
    # The API server knows the value of a Secret in base64.
    forms = (canary, base64.b64encode(canary.encode()).decode())
    group = "admissionregistration.k8s.io"
    rule = {
        "apiGroups": [""],
        "apiVersions": ["v1"],
        "operations": ["CREATE", "UPDATE"],
        "resources": ["secrets"],
    }
    policy = {
        "apiVersion": f"{group}/v1",
        "kind": "ValidatingAdmissionPolicy",
        "metadata": {"name": "e2e-refuse"},
        "spec": {
            "matchConstraints": {"resourceRules": [rule]},
            "matchConditions": [
                {"name": "ours", "expression": "object.metadata.name == 'refused'"}
            ],
            "validations": [
                {
                    "expression": "false",
                    "messageExpression": "'refused: ' + string(object.data.token)",
                }
            ],
        },
    }
    binding = {
        "apiVersion": f"{group}/v1",
        "kind": "ValidatingAdmissionPolicyBinding",
        "metadata": {"name": "e2e-refuse"},
        "spec": {"policyName": "e2e-refuse", "validationActions": ["Deny"]},
    }
    both = json.dumps({"apiVersion": "v1", "kind": "List", "items": [policy, binding]})
    spec = {"secrets": [{"name": "refused", "data": {"token": canary}}]}
    tenant = {**TENANT, "metadata": {"name": "refused-secret"}, "spec": spec}
    target = ("elpiotenant", "refused-secret")

    def answer():
        args = ["create", "secret", "generic", "refused", f"--from-literal=token={canary}"]
        done = subprocess.run(
            ["kubectl", *args, "-n", "default", "--dry-run=server"], capture_output=True, text=True
        )
        return done.stderr

    _kubectl("apply", "-f", "-", stdin=both)
    try:
        quoted = "the policy to refuse, with the value in its answer"
        _wait(lambda: any(form in answer() for form in forms), quoted)
        _kubectl("apply", "-f", "-", stdin=json.dumps(tenant))
        _wait(lambda: _condition(_get(*target), "SpecApplied") == "False", "the refusal")
        time.sleep(5)
        live = _get(*target)
        annotations = live["metadata"]["annotations"]
        # These two hold the spec itself.
        for copy in ("last-handled-configuration", "last-applied-configuration"):
            annotations = {k: v for k, v in annotations.items() if not k.endswith(copy)}
        events = _get("events", "-A")["items"]
        log = (Path(__file__).resolve().parents[2] / "operator.log").read_text()
        # The refusal is there, in each place, for the check to mean something.
        for shown in (json.dumps(annotations), json.dumps(events), log, json.dumps(live["status"])):
            assert "Secret refused: " in shown
            assert not any(form in shown for form in forms)
    finally:
        _kubectl("delete", *target, "--wait=false", check=False)
        _kubectl("delete", "-f", "-", "--ignore-not-found", stdin=both)
