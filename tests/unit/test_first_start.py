# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2027-01-01
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2027 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Which changes of a spec make another pod, for ``scaling.startOnDeploy``.

"""Which changes of a spec make another pod, for ``scaling.startOnDeploy``."""

import pytest

from elpio.models.service import ElpioServiceSpec
from elpio.operator.first_start import pod_hash


def _hash(**spec):
    return pod_hash(ElpioServiceSpec.from_cr({"image": {"repository": "a", "tag": "1"}, **spec}))


def test_the_hash_is_the_same_in_every_version():
    """A hash that changes with the operator would start every service at its upgrade."""
    assert _hash() == "614d9a9813a89545"
    assert _hash(port=9000, env=[{"name": "A", "value": "1"}], resources={"limits": {"memory": "1Gi"}}) == "1552c7b852a4fe53"


@pytest.mark.parametrize(
    "spec",
    [
        {"image": {"repository": "a", "tag": "2"}},
        {"port": 9000},
        {"env": [{"name": "A", "value": "1"}]},
        {"envFrom": [{"secretRef": {"name": "s"}}]},
        {"resources": {"requests": {"cpu": "1"}}},
        {"readinessProbe": {"path": "/ok"}},
        {"serviceAccount": "api"},
        {"unprivileged": True},
    ],
)
def test_what_makes_the_pod_changes_the_hash(spec):
    assert _hash(**spec) != _hash()


@pytest.mark.parametrize(
    "spec",
    [
        {"ingress": {"host": "a.example.com"}},
        {"scaling": {"maxScale": 4, "startOnDeploy": True}},
        {"externalSecrets": [{"name": "db", "storeRef": "vault"}]},
        # Written out, with the value that it has by default.
        {"port": 8080, "env": [], "unprivileged": False},
    ],
)
def test_the_rest_does_not(spec):
    assert _hash(**spec) == _hash()
