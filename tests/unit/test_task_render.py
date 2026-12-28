# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Unit tests for the task render.

import pytest
from pydantic import ValidationError

from elpio.models.task import BrokerConfig, TaskSpec
from elpio import task as task_module
from elpio.task import render_task, secret_keys
from elpio.version import __version__

REDIS = TaskSpec.from_cr(
    {
        "broker": {"type": "redis", "address": "redis.infra:6379"},
        "queue": "emails",
        "handlerService": "mailer",
        "rateLimit": 50,
        "retry": {"maxAttempts": 5},
    }
)


def _by_kind(objs):
    out = {}
    for o in objs:
        out.setdefault(o["kind"], []).append(o)
    return out


def test_renders_dispatcher_and_scaledobject():
    by = _by_kind(render_task("emailq", "demo", REDIS))
    assert set(by) == {"Deployment", "ScaledObject"}


def test_dispatcher_points_at_handler_service():
    dep = _by_kind(render_task("emailq", "demo", REDIS))["Deployment"][0]
    env = {e["name"]: e["value"] for e in dep["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert env["ELPIO_HANDLER_URL"] == "http://mailer.demo.svc.cluster.local"
    assert env["ELPIO_QUEUE"] == "emails"
    assert env["ELPIO_MAX_ATTEMPTS"] == "5"


def test_redis_trigger_shape():
    so = _by_kind(render_task("emailq", "demo", REDIS))["ScaledObject"][0]
    trig = so["spec"]["triggers"][0]
    assert trig["type"] == "redis"
    assert trig["metadata"]["listName"] == "emails"
    assert trig["metadata"]["listLength"] == "50"


def test_nats_is_the_default_trigger():
    spec = TaskSpec.from_cr(
        {"broker": {"type": "nats", "address": "nats.infra:4222"}, "queue": "jobs", "handlerService": "worker"}
    )
    trig = _by_kind(render_task("jobs", "demo", spec))["ScaledObject"][0]["spec"]["triggers"][0]
    assert trig["type"] == "nats-jetstream"
    assert trig["metadata"]["stream"] == "jobs"


def test_schedule_adds_cronjob():
    spec = TaskSpec.from_cr(
        {
            "broker": {"type": "redis", "address": "r:6379"},
            "queue": "q",
            "handlerService": "h",
            "schedule": "*/5 * * * *",
        }
    )
    by = _by_kind(render_task("t", "demo", spec))
    assert "CronJob" in by
    assert by["CronJob"][0]["spec"]["schedule"] == "*/5 * * * *"


def test_no_schedule_no_cronjob():
    assert "CronJob" not in _by_kind(render_task("emailq", "demo", REDIS))


def test_owner_propagates():
    owner = {"apiVersion": "elpio.io/v1alpha1", "kind": "ElpioTask", "name": "t", "uid": "u"}
    objs = render_task("t", "demo", REDIS, owner=owner)
    assert all(o["metadata"]["ownerReferences"] == [owner] for o in objs)


def test_broker_auth_and_tls_become_dispatcher_env():
    spec = TaskSpec.from_cr(
        {
            "broker": {
                "type": "nats",
                "address": "nats.infra:4222",
                "auth": {"username": "svc", "passwordEnv": "BROKER_PW", "tokenEnv": "BROKER_TOK"},
                "tls": {"enabled": True, "caCert": "/etc/ca/ca.pem"},
            },
            "queue": "jobs",
            "handlerService": "worker",
        }
    )
    dep = _by_kind(render_task("jobs", "demo", spec))["Deployment"][0]
    env = {e["name"]: e["value"] for e in dep["spec"]["template"]["spec"]["containers"][0]["env"]}
    # Only the *name* of the env var carrying the password flows through, never a
    # password value: there is no ELPIO_BROKER_PASSWORD with a literal secret.
    assert env["ELPIO_BROKER_USERNAME"] == "svc"
    assert env["ELPIO_BROKER_PASSWORD_ENV"] == "BROKER_PW"
    assert env["ELPIO_BROKER_TOKEN_ENV"] == "BROKER_TOK"
    assert env["ELPIO_BROKER_TLS"] == "true"
    assert env["ELPIO_BROKER_TLS_CA"] == "/etc/ca/ca.pem"
    assert "ELPIO_BROKER_PASSWORD" not in env


def test_no_broker_auth_emits_no_auth_env():
    dep = _by_kind(render_task("emailq", "demo", REDIS))["Deployment"][0]
    names = {e["name"] for e in dep["spec"]["template"]["spec"]["containers"][0]["env"]}
    assert not any(n.startswith("ELPIO_BROKER_USERNAME") for n in names)
    assert "ELPIO_BROKER_TLS" not in names


def _task(broker, **spec):
    return TaskSpec.from_cr({"broker": broker, "queue": "jobs", "handlerService": "worker", **spec})


def _rendered(broker, **spec):
    by = _by_kind(render_task("jobs", "demo", _task(broker, **spec)))
    pod = by["Deployment"][0]["spec"]["template"]["spec"]
    env = {e["name"]: e.get("value", e.get("valueFrom")) for e in pod["containers"][0]["env"]}
    return by, pod, env, by["ScaledObject"][0]["spec"]["triggers"][0]


@pytest.mark.parametrize(
    "broker, expected",
    [
        ({"address": "nats.infra:4222"}, {"natsServerMonitoringEndpoint": "nats.infra:8222"}),
        ({"address": "nats:4222"}, {"natsServerMonitoringEndpoint": "nats.demo:8222"}),
        (
            {"address": "tls://user:p,w@a.infra:4222/x?y=1"},
            {"natsServerMonitoringEndpoint": "a.infra:8222"},
        ),
        (
            {"address": "nats.infra:4222", "monitoringAddress": "https://mon.infra:443"},
            {"natsServerMonitoringEndpoint": "mon.infra:443", "useHttps": "true"},
        ),
        (
            {"address": "nats.infra:4222", "stream": "JOBS", "account": "APP"},
            {"natsServerMonitoringEndpoint": "nats.infra:8222", "stream": "JOBS", "account": "APP"},
        ),
    ],
)
def test_nats_trigger_reads_the_monitoring_port(broker, expected):
    trigger = _rendered({"type": "nats", **broker})[3]
    assert trigger["metadata"] == {
        "account": "$G",
        "stream": "jobs",
        "consumer": "jobs-workers",
        "lagThreshold": "5",
        **expected,
    }
    assert "authenticationRef" not in trigger


@pytest.mark.parametrize(
    "broker, host",
    [
        ({}, "amqp://guest:guest@rabbitmq.demo:5672"),
        ({"auth": {"username": "a/b"}}, "amqp://a%2Fb:@rabbitmq.demo:5672"),
        (
            {"auth": {"secretName": "mq", "usernameEnv": "USER", "passwordEnv": "PASS"}},
            "amqp://$(USER):$(PASS)@rabbitmq.demo:5672",
        ),
        ({"tls": {"enabled": True}}, "amqps://guest:guest@rabbitmq.demo:5672"),
    ],
)
def test_rabbitmq_trigger_gets_a_connection_string(broker, host):
    _, pod, env, trigger = _rendered({"type": "rabbitmq", "address": "rabbitmq:5672", **broker})
    assert trigger["metadata"] == {
        "hostFromEnv": "ELPIO_KEDA_RABBITMQ_HOST",
        "queueName": "jobs",
        "mode": "QueueLength",
        "value": "5",
    }
    assert env["ELPIO_KEDA_RABBITMQ_HOST"] == host
    # The dispatcher itself keeps the address as written.
    assert env["ELPIO_BROKER_ADDRESS"] == "rabbitmq:5672"
    names = [e["name"] for e in pod["containers"][0]["env"]]
    for referenced in {"USER", "PASS"} & set(names):
        assert names.index(referenced) < names.index("ELPIO_KEDA_RABBITMQ_HOST")


@pytest.mark.parametrize("kind", ["redis", "rabbitmq", "nats"])
def test_credentials_reach_the_dispatcher_by_reference(kind):
    auth = {"secretName": "mq", "usernameEnv": "USER", "passwordEnv": "PASS"}
    _, _, env, trigger = _rendered({"type": kind, "address": "broker.infra:1", "auth": auth})
    assert env["USER"] == {"secretKeyRef": {"name": "mq", "key": "USER"}}
    assert env["PASS"] == {"secretKeyRef": {"name": "mq", "key": "PASS"}}
    assert env["ELPIO_BROKER_USERNAME_ENV"] == "USER"
    assert env["ELPIO_BROKER_PASSWORD_ENV"] == "PASS"
    if kind == "redis":
        assert trigger["metadata"]["usernameFromEnv"] == "USER"
        assert trigger["metadata"]["passwordFromEnv"] == "PASS"


def test_redis_inline_username_reaches_keda():
    trigger = _rendered({"type": "redis", "address": "r.infra:1", "auth": {"username": "app"}})[3]
    assert trigger["metadata"]["usernameFromEnv"] == "ELPIO_BROKER_USERNAME"


@pytest.mark.parametrize("kind", ["redis", "rabbitmq"])
def test_ca_secret_is_mounted_and_given_to_keda(kind):
    tls = {"enabled": True, "caSecretName": "mq-ca", "caCert": "/ignored.pem"}
    by, pod, env, trigger = _rendered({"type": kind, "address": "broker.infra:1", "tls": tls})
    assert env["ELPIO_BROKER_TLS_CA"] == "/etc/elpio/broker-ca/ca.crt"
    assert "ELPIO_BROKER_TLS_INSECURE" not in env
    assert pod["volumes"][0]["secret"] == {
        "secretName": "mq-ca",
        "items": [{"key": "ca.crt", "path": "ca.crt"}],
    }
    assert pod["containers"][0]["volumeMounts"][0]["mountPath"] == "/etc/elpio/broker-ca"
    assert trigger["authenticationRef"] == {"name": "jobs"}
    assert "enableTLS" not in trigger["metadata"]
    assert "unsafeSsl" not in trigger["metadata"]
    assert env["ELPIO_KEDA_TLS"] == "enable"
    assert by["TriggerAuthentication"][0]["spec"] == {
        "env": [{"parameter": "tls", "name": "ELPIO_KEDA_TLS"}],
        "secretTargetRef": [{"parameter": "ca", "name": "mq-ca", "key": "ca.crt"}],
    }


def test_redis_tls_with_public_cas_needs_no_trigger_authentication():
    by, _, _, trigger = _rendered({"type": "redis", "address": "r.infra:1", "tls": {"enabled": True}})
    assert trigger["metadata"]["enableTLS"] == "true"
    assert "unsafeSsl" not in trigger["metadata"]
    assert "TriggerAuthentication" not in by


@pytest.mark.parametrize("kind", ["redis", "rabbitmq"])
def test_insecure_tls_is_only_on_when_asked(kind):
    tls = {"enabled": True, "insecureSkipVerify": True}
    by, _, env, trigger = _rendered({"type": kind, "address": "broker.infra:1", "tls": tls})
    assert env["ELPIO_BROKER_TLS_INSECURE"] == "true"
    assert trigger["metadata"]["unsafeSsl"] == "true"
    assert ("TriggerAuthentication" in by) is (kind == "rabbitmq")


def test_a_ca_secret_without_tls_is_not_mounted():
    by, pod, _, _ = _rendered(
        {"type": "redis", "address": "r.infra:1", "tls": {"caSecretName": "mq-ca"}}
    )
    assert "volumes" not in pod
    assert "TriggerAuthentication" not in by


def test_secret_keys_lists_what_the_task_reads():
    spec = _task(
        {
            "type": "rabbitmq",
            "address": "r:1",
            "auth": {"secretName": "mq", "usernameEnv": "USER", "passwordEnv": "PASS"},
            "tls": {"enabled": True, "caSecretName": "mq"},
        }
    )
    assert secret_keys(spec) == {"mq": ["USER", "PASS", "ca.crt"]}
    assert secret_keys(REDIS) == {}


@pytest.mark.parametrize(
    "address, valid",
    [
        ("nats.infra:8222", True),
        ("https://nats.infra", True),
        ("[fd00::1]:8222", False),
        ("nats.infra:8222/other?x=", False),
        ("user@nats.infra:8222", False),
        ("nats.infra:8222\n", False),
    ],
)
def test_the_monitoring_address_is_a_host_and_a_port(address, valid):
    broker = {"type": "nats", "address": "nats:4222", "monitoringAddress": address}
    if valid:
        assert BrokerConfig.model_validate(broker).monitoringAddress == address
        return
    with pytest.raises(ValidationError):
        BrokerConfig.model_validate(broker)


DISPATCHER = "ghcr.io/altikva/elpio-dispatcher"


@pytest.mark.parametrize(
    "version, asked, image",
    [
        ("0.3.0", None, f"{DISPATCHER}:0.3.0"),
        # What the CRD of 0.2.0 left in the tasks that named no image.
        ("0.3.0", f"{DISPATCHER}:latest", f"{DISPATCHER}:0.3.0"),
        ("0.3.0", f"{DISPATCHER}:0.2.0", f"{DISPATCHER}:0.2.0"),
        ("0.3.0", "registry.test/mirror/elpio-dispatcher:latest", "registry.test/mirror/elpio-dispatcher:latest"),
        ("0.3.0", f"{DISPATCHER}@sha256:{'a' * 64}", f"{DISPATCHER}@sha256:{'a' * 64}"),
        # No image is published for these.
        ("0.3.0.dev1", None, f"{DISPATCHER}:latest"),
        ("0.3.0rc1", None, f"{DISPATCHER}:latest"),
        ("0.3.0rc1", f"{DISPATCHER}:0.2.0", f"{DISPATCHER}:0.2.0"),
    ],
)
def test_the_dispatcher_has_the_version_of_the_operator(monkeypatch, version, asked, image):
    monkeypatch.setattr(task_module, "__version__", version)
    spec = REDIS.model_copy(update={"dispatcherImage": asked, "schedule": "* * * * *"})
    by = _by_kind(render_task("emailq", "demo", spec))
    (dispatcher,) = by["Deployment"][0]["spec"]["template"]["spec"]["containers"]
    (tick,) = by["CronJob"][0]["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]
    assert dispatcher["image"] == tick["image"] == image


@pytest.mark.parametrize(
    "image, policy",
    [
        (f"{DISPATCHER}:latest", "Always"),
        (DISPATCHER, "Always"),
        ("registry.test:5000/elpio-dispatcher", "Always"),
        (f"{DISPATCHER}:0.2.0", "IfNotPresent"),
        ("registry.test:5000/elpio-dispatcher:0.2.0", "IfNotPresent"),
        (f"{DISPATCHER}@sha256:{'a' * 64}", "IfNotPresent"),
        (f"{DISPATCHER}:latest@sha256:{'a' * 64}", "IfNotPresent"),
    ],
)
def test_the_pull_policy_of_the_dispatcher_follows_its_image(monkeypatch, image, policy):
    monkeypatch.setattr(task_module, "__version__", "0.3.0rc1")
    spec = REDIS.model_copy(update={"dispatcherImage": image, "schedule": "* * * * *"})
    by = _by_kind(render_task("emailq", "demo", spec))
    (dispatcher,) = by["Deployment"][0]["spec"]["template"]["spec"]["containers"]
    (tick,) = by["CronJob"][0]["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"]
    assert dispatcher["image"] == tick["image"] == image
    assert dispatcher["imagePullPolicy"] == tick["imagePullPolicy"] == policy


def test_this_checkout_runs_its_own_dispatcher():
    pod = _by_kind(render_task("emailq", "demo", REDIS))["Deployment"][0]["spec"]["template"]["spec"]
    assert pod["containers"][0]["image"].rpartition(":")[2] in (__version__, "latest")


def test_a_dispatcher_has_the_time_to_settle_its_message():
    """It waits up to 30 seconds for the handler before it can settle."""
    pod = _by_kind(render_task("emailq", "demo", REDIS))["Deployment"][0]["spec"]["template"]["spec"]
    assert pod["terminationGracePeriodSeconds"] > 30


def test_a_dispatcher_that_does_not_start_is_reported_in_minutes():
    """Kubernetes waits ten by default. The time to pull the image has to fit in."""
    spec = _by_kind(render_task("emailq", "demo", REDIS))["Deployment"][0]["spec"]
    assert spec["minReadySeconds"] < 60 < spec["progressDeadlineSeconds"] < 600
