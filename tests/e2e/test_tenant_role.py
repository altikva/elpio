# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2027-01-01
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2027 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: A tenant has the binding that its spec asks for, and no other that
#              it made. What someone else made is left alone.

import json
import os
import subprocess
import time

import pytest

# No engine is involved: once is enough.
_ENGINE = os.getenv("ELPIO_ENGINE", "knative").lower()
pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(_ENGINE != "knative", reason="runs in the knative leg only"),
]

TENANT = "role-of-tenant"


def _kubectl(*args, check=True, feed=None):
    done = subprocess.run(["kubectl", *args], check=check, capture_output=True, text=True, input=feed)
    return done.stdout.strip()


def _tenant(role, *users, **spec):
    spec = {"rbac": {"role": role, "users": users}, **spec}
    tenant = {"apiVersion": "elpio.io/v1alpha1", "kind": "ElpioTenant", "metadata": {"name": TENANT}, "spec": spec}
    _kubectl("apply", "-f", "-", feed=json.dumps(tenant))


def _bindings(namespace):
    """Without those that Kubernetes or a platform can add."""
    names = _kubectl("get", "rolebinding", "-n", namespace, "-o", "name", check=False).split()
    return {name.partition("/")[2] for name in names}


def _can(user, verb, namespace=TENANT):
    """What the API server answers, and not what the objects let one think."""
    asked = ["auth", "can-i", verb, "deployments", "-n", namespace, f"--as={user}"]
    return _kubectl(*asked, check=False) == "yes"


def _until(what, predicate, timeout=60):
    end = time.time() + timeout
    while not predicate():
        assert time.time() < end, f"{what}: not within {timeout}s, bindings: {_bindings(TENANT)}"
        time.sleep(1)


@pytest.fixture
def tenant():
    _tenant("edit", "stays", "leaves")
    yield
    _kubectl("delete", "elpiotenant", TENANT, "--ignore-not-found", check=False)


def test_a_tenant_only_has_the_binding_of_its_spec(tenant):
    _until("the first role", lambda: _can("stays", "create") and _can("leaves", "create"))
    _kubectl("create", "rolebinding", "by-hand", "--clusterrole=edit", "--user=other", "-n", TENANT)
    # Even with the labels of the tenant: it is not its owner.
    labels = ["app.kubernetes.io/managed-by=elpio", f"elpio.io/tenant={TENANT}"]
    _kubectl("label", "rolebinding", "by-hand", "-n", TENANT, *labels)

    _tenant("view", "stays")
    _until("the second role", lambda: _bindings(TENANT) == {"elpio-tenant-view", "by-hand"})
    _until("the rights of the one who stays", lambda: _can("stays", "list") and not _can("stays", "create"))
    assert not _can("leaves", "create")
    assert not _can("leaves", "list")
    assert _can("other", "create")

    after = f"{TENANT}-next"
    _tenant("view", "stays", namespace=after)
    _until("the second namespace", lambda: _can("stays", "list", after))
    _until("the first namespace", lambda: _bindings(TENANT) == {"by-hand"})
    assert not _can("stays", "list")
    message = '{.status.conditions[?(@.type=="Ready")].message}'
    _until(
        "the state",
        lambda: f"the namespace {TENANT} of an earlier spec"
        in _kubectl("get", "elpiotenant", TENANT, "-o", f"jsonpath={message}"),
    )
    assert _kubectl("get", "namespace", TENANT, "-o", "jsonpath={.status.phase}") == "Active"
