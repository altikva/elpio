# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Pure render of an ``ElpioTask`` into dispatcher + autoscaler (+
#              schedule).

"""Pure render of an ``ElpioTask`` into dispatcher + autoscaler (+ schedule).

Returns a dispatcher Deployment (pulls from the broker queue and POSTs to the
handler ElpioService), a KEDA ScaledObject that scales the dispatcher off queue
depth, and — when ``schedule`` is set — a CronJob that enqueues a periodic tick.
Spec in → object dicts out, no cluster calls.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional
from urllib.parse import quote

from elpio.models.task import HOST, HOST_PORT, TaskSpec
from elpio.version import __version__

_MANAGED = {"app.kubernetes.io/managed-by": "elpio"}

# The key cert-manager and Kubernetes use for a CA bundle.
CA_KEY = "ca.crt"
_CA_DIR = "/etc/elpio/broker-ca"
_NATS_MONITORING_PORT = 8222
_DISPATCHER = "ghcr.io/altikva/elpio-dispatcher"
# The CRD of 0.1.0 and 0.2.0 wrote this in each task that named no image.
_OLD_DEFAULT_IMAGE = f"{_DISPATCHER}:latest"
# The dispatcher waits up to 30 seconds for the handler, then settles the message.
# With the 30 seconds Kubernetes gives by default, it could be killed in between.
_STOP_SECONDS = 60
# When Kubernetes reports a new dispatcher that does not start: it only says so, and goes
# on trying. An image of about 70 MB takes a minute at 10 Mbit/s, and the count starts
# again when a pod comes up.
PROGRESS_SECONDS = 180
# Read by KEDA from the dispatcher's env, not by the dispatcher.
_KEDA_HOST_ENV = "ELPIO_KEDA_RABBITMQ_HOST"
_KEDA_TLS_ENV = "ELPIO_KEDA_TLS"


def dispatcher_image(spec: TaskSpec) -> str:
    """The image the task names, or the dispatcher of the version of this operator.

    The old default counts as no image: nothing tells a task that chose it from one
    where the CRD wrote it, and following ``latest`` changes the dispatcher of a
    cluster nobody upgraded. An operator that is not a release has no image of its
    own version, and does follow it.
    """
    if spec.dispatcherImage and spec.dispatcherImage != _OLD_DEFAULT_IMAGE:
        return spec.dispatcherImage
    if re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", __version__):
        return f"{_DISPATCHER}:{__version__}"
    return _OLD_DEFAULT_IMAGE


def _pull_policy(image: str) -> str:
    """What Kubernetes picks for a new container: Always for ``latest`` or no version.

    Written all the same, because Kubernetes picks it once: a dispatcher created with
    ``latest`` would pull its image at each start after it moved to a version, and not
    start without the registry on a node that has the image.
    """
    if "@" in image:
        return "IfNotPresent"
    # After the last slash: the colon of a registry is about its port.
    _, _, version = image.rpartition("/")[2].partition(":")
    return "Always" if version in ("", "latest") else "IfNotPresent"


def _dispatcher_container(name: str, spec: TaskSpec, env: List[Dict[str, Any]]) -> Dict[str, Any]:
    image = dispatcher_image(spec)
    return {"name": name, "image": image, "imagePullPolicy": _pull_policy(image), "env": env}


def _server(spec: TaskSpec) -> str:
    """The server of the broker, without what the NATS client accepts around it."""
    address = spec.broker.address
    if spec.broker.type != "nats":
        return address
    # A scheme, a user and a path, which the client ignores. None of it goes to KEDA.
    return re.split("[/?#]", re.sub("^[a-z]+://", "", address))[0].rpartition("@")[2]


def malformed_address(spec: TaskSpec) -> bool:
    """Whether the address is not one server: it would end up in a URL of KEDA.

    Redis and RabbitMQ need their port. The dispatcher would guess one, but KEDA
    guesses otherwise, or not at all.
    """
    wanted = HOST_PORT if spec.broker.type == "nats" else f"{HOST}:[0-9]+"
    return not re.fullmatch(wanted, _server(spec))


def _seen_from_keda(address: str, namespace: str) -> str:
    """KEDA runs in another namespace: a bare Service name needs its own."""
    host, colon, port = address.partition(":")
    if "." not in host:
        host = f"{host}.{namespace}"
    return f"{host}{colon}{port}"


def _nats_monitoring(spec: TaskSpec, namespace: str) -> Dict[str, str]:
    """Where KEDA reads the state of the stream: the HTTP monitoring port."""
    address = spec.broker.monitoringAddress
    if not address:
        host = re.sub(r":[0-9]+$", "", _server(spec))
        address = f"{host}:{_NATS_MONITORING_PORT}"
    scheme, _, endpoint = address.rpartition("://")
    metadata = {"natsServerMonitoringEndpoint": _seen_from_keda(endpoint, namespace)}
    if scheme == "https":
        metadata["useHttps"] = "true"
    return metadata


def _rabbitmq_host(spec: TaskSpec, namespace: str) -> str:
    """The connection string KEDA needs, with its credentials left as references.

    KEDA takes RabbitMQ credentials in this string only. It reads the string from
    the dispatcher's env and expands ``$(VAR)`` like the kubelet does, so the
    values stay in the Secret.
    """
    auth = spec.broker.auth
    user = f"$({auth.usernameEnv})" if auth.usernameEnv else quote(auth.username or "guest", safe="")
    if auth.passwordEnv:
        password = f"$({auth.passwordEnv})"
    else:
        password = "" if (auth.username or auth.usernameEnv) else "guest"
    scheme = "amqps" if spec.broker.tls.enabled else "amqp"
    return f"{scheme}://{user}:{password}@{_seen_from_keda(spec.broker.address, namespace)}"


def _keda_trigger(name: str, namespace: str, spec: TaskSpec) -> Dict[str, Any]:
    """Translate the broker into a KEDA trigger. Queue-depth driven."""
    depth = str(spec.rateLimit or 5)
    auth, tls = spec.broker.auth, spec.broker.tls
    if spec.broker.type == "nats":
        return {
            "type": "nats-jetstream",
            "metadata": {
                **_nats_monitoring(spec, namespace),
                "account": spec.broker.account,
                "stream": spec.broker.stream or spec.queue,
                "consumer": f"{spec.queue}-workers",
                "lagThreshold": depth,
            },
        }
    if spec.broker.type == "redis":
        trigger: Dict[str, Any] = {
            "type": "redis",
            "metadata": {
                "address": _seen_from_keda(spec.broker.address, namespace),
                "listName": spec.queue,
                "listLength": depth,
            },
        }
        if auth.usernameEnv or auth.username:
            trigger["metadata"]["usernameFromEnv"] = auth.usernameEnv or "ELPIO_BROKER_USERNAME"
        if auth.passwordEnv:
            trigger["metadata"]["passwordFromEnv"] = auth.passwordEnv
        # KEDA refuses enableTLS next to the TLS of a TriggerAuthentication.
        if tls.enabled and not _has_trigger_auth(spec):
            trigger["metadata"]["enableTLS"] = "true"
    else:
        trigger = {
            "type": "rabbitmq",
            "metadata": {
                "hostFromEnv": _KEDA_HOST_ENV,
                "queueName": spec.queue,
                "mode": "QueueLength",
                "value": depth,
            },
        }
    if tls.enabled and tls.insecureSkipVerify:
        trigger["metadata"]["unsafeSsl"] = "true"
    if _has_trigger_auth(spec):
        trigger["authenticationRef"] = {"name": name}
    return trigger


def _has_trigger_auth(spec: TaskSpec) -> bool:
    """Whether KEDA needs TLS settings that a trigger alone cannot carry."""
    tls = spec.broker.tls
    if not tls.enabled or spec.broker.type == "nats":
        return False
    if tls.insecureSkipVerify:
        # For Redis enableTLS and unsafeSsl are enough.
        return spec.broker.type == "rabbitmq"
    return bool(tls.caSecretName)


def _trigger_auth(name: str, namespace: str, spec: TaskSpec, labels: Dict[str, str]) -> Dict[str, Any]:
    tls = spec.broker.tls
    body: Dict[str, Any] = {"env": [{"parameter": "tls", "name": _KEDA_TLS_ENV}]}
    if tls.caSecretName and not tls.insecureSkipVerify:
        body["secretTargetRef"] = [{"parameter": "ca", "name": tls.caSecretName, "key": CA_KEY}]
    return {
        "apiVersion": "keda.sh/v1alpha1",
        "kind": "TriggerAuthentication",
        "metadata": {"name": name, "namespace": namespace, "labels": labels},
        "spec": body,
    }


def secret_keys(spec: TaskSpec) -> Dict[str, List[str]]:
    """The keys the task needs, by Secret name. Every Secret is in its namespace."""
    auth, tls = spec.broker.auth, spec.broker.tls
    needed: Dict[str, List[str]] = {}
    if auth.secretName:
        needed[auth.secretName] = env_names(spec)
    if tls.enabled and tls.caSecretName:
        needed.setdefault(tls.caSecretName, []).append(CA_KEY)
    return needed


def env_names(spec: TaskSpec) -> List[str]:
    """The env vars that hold credentials, named like the keys they come from."""
    auth = spec.broker.auth
    return [n for n in dict.fromkeys((auth.usernameEnv, auth.passwordEnv, auth.tokenEnv)) if n]


def _dispatcher_env(name: str, namespace: str, spec: TaskSpec) -> List[Dict[str, Any]]:
    handler_url = f"http://{spec.handlerService}.{namespace}.svc.cluster.local"
    env = [
        {"name": "ELPIO_BROKER_TYPE", "value": spec.broker.type},
        {"name": "ELPIO_BROKER_ADDRESS", "value": spec.broker.address},
        {"name": "ELPIO_QUEUE", "value": spec.queue},
        {"name": "ELPIO_HANDLER_URL", "value": handler_url},
        {"name": "ELPIO_MAX_ATTEMPTS", "value": str(spec.retry.maxAttempts)},
    ]
    if spec.rateLimit is not None:
        env.append({"name": "ELPIO_RATE_LIMIT", "value": str(spec.rateLimit)})
    env.extend(_broker_auth_env(spec, namespace))
    return env


def _broker_auth_env(spec: TaskSpec, namespace: str) -> List[Dict[str, Any]]:
    """Map the broker auth/TLS spec to dispatcher env vars.

    Secrets are passed by reference: a ``secretKeyRef`` feeds each named env var,
    and the ``*_ENV`` vars carry the *name* of that var, never the secret value.
    """
    auth = spec.broker.auth
    tls = spec.broker.tls
    env: List[Dict[str, Any]] = []
    if auth.secretName:
        env.extend(
            {"name": key, "valueFrom": {"secretKeyRef": {"name": auth.secretName, "key": key}}}
            for key in env_names(spec)
        )
    if auth.username:
        env.append({"name": "ELPIO_BROKER_USERNAME", "value": auth.username})
    if auth.usernameEnv:
        env.append({"name": "ELPIO_BROKER_USERNAME_ENV", "value": auth.usernameEnv})
    if auth.passwordEnv:
        env.append({"name": "ELPIO_BROKER_PASSWORD_ENV", "value": auth.passwordEnv})
    if auth.token:
        env.append({"name": "ELPIO_BROKER_TOKEN", "value": auth.token})
    if auth.tokenEnv:
        env.append({"name": "ELPIO_BROKER_TOKEN_ENV", "value": auth.tokenEnv})
    if tls.enabled:
        env.append({"name": "ELPIO_BROKER_TLS", "value": "true"})
        ca_path = f"{_CA_DIR}/{CA_KEY}" if tls.caSecretName else tls.caCert
        if ca_path:
            env.append({"name": "ELPIO_BROKER_TLS_CA", "value": ca_path})
        if tls.insecureSkipVerify:
            env.append({"name": "ELPIO_BROKER_TLS_INSECURE", "value": "true"})
    if spec.broker.type == "rabbitmq":
        # After the credentials: a reference only sees the vars above it.
        env.append({"name": _KEDA_HOST_ENV, "value": _rabbitmq_host(spec, namespace)})
    if _has_trigger_auth(spec):
        env.append({"name": _KEDA_TLS_ENV, "value": "enable"})
    return env


def _pod_spec(spec: TaskSpec, env: List[Dict[str, Any]]) -> Dict[str, Any]:
    container = _dispatcher_container("dispatcher", spec, env)
    pod: Dict[str, Any] = {"containers": [container], "terminationGracePeriodSeconds": _STOP_SECONDS}
    tls = spec.broker.tls
    if tls.enabled and tls.caSecretName:
        container["volumeMounts"] = [{"name": "broker-ca", "mountPath": _CA_DIR, "readOnly": True}]
        # That key alone: the Secret of a certificate also holds its private key.
        items = [{"key": CA_KEY, "path": CA_KEY}]
        pod["volumes"] = [
            {"name": "broker-ca", "secret": {"secretName": tls.caSecretName, "items": items}}
        ]
    return pod


def render_task(
    name: str,
    namespace: str,
    spec: TaskSpec,
    owner: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    labels = {**_MANAGED, "elpio.io/task": name, "app": name}
    env = _dispatcher_env(name, namespace, spec)

    deployment = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": namespace, "labels": labels},
        "spec": {
            "replicas": spec.minReplicas,
            # A dispatcher the broker turns away exits at once: do not count it
            # as available between two restarts.
            "minReadySeconds": 10,
            "progressDeadlineSeconds": PROGRESS_SECONDS,
            "selector": {"matchLabels": {"app": name}},
            "template": {
                "metadata": {"labels": labels},
                "spec": _pod_spec(spec, env),
            },
        },
    }
    scaled_object = {
        "apiVersion": "keda.sh/v1alpha1",
        "kind": "ScaledObject",
        "metadata": {"name": name, "namespace": namespace, "labels": labels},
        "spec": {
            "scaleTargetRef": {"name": name},
            "minReplicaCount": spec.minReplicas,
            "maxReplicaCount": spec.maxReplicas,
            "triggers": [_keda_trigger(name, namespace, spec)],
        },
    }
    objs: List[Dict[str, Any]] = [deployment, scaled_object]
    if _has_trigger_auth(spec):
        objs.insert(0, _trigger_auth(name, namespace, spec, labels))

    if spec.schedule:
        objs.append(
            {
                "apiVersion": "batch/v1",
                "kind": "CronJob",
                "metadata": {"name": f"{name}-tick", "namespace": namespace, "labels": labels},
                "spec": {
                    "schedule": spec.schedule,
                    "jobTemplate": {
                        "spec": {
                            "template": {
                                "spec": {
                                    "restartPolicy": "Never",
                                    "containers": [
                                        {
                                            **_dispatcher_container("tick", spec, env),
                                            "args": ["tick"],
                                        }
                                    ],
                                }
                            }
                        }
                    },
                },
            }
        )

    if owner:
        for o in objs:
            o["metadata"]["ownerReferences"] = [owner]
    return objs
