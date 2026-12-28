# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: ``ElpioTask`` spec — a durable queue with retries/scheduling
#              (Cloud Tasks).

"""``ElpioTask`` spec — a durable queue with retries/scheduling (Cloud Tasks).

A Task binds a broker queue to an ElpioService handler. It reconciles to a
dispatcher Deployment scaled by KEDA off the queue depth, plus an optional
CronJob for scheduled dispatch. The Pydantic model mirrors
``deploy/crds/elpiotask.yaml`` — keep the two in sync.
"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

GROUP = "elpio.io"
VERSION = "v1alpha1"
KIND = "ElpioTask"
PLURAL = "elpiotasks"
HOST = r"[A-Za-z0-9._-]+"
HOST_PORT = rf"{HOST}(:[0-9]+)?"
MONITORING_ADDRESS = rf"^(https?://)?{HOST_PORT}$"


class RetryConfig(BaseModel):
    maxAttempts: int = 3


class BrokerTLS(BaseModel):
    """TLS settings for a broker connection.

    ``caSecretName`` names a Secret of the task's namespace whose ``ca.crt`` key
    holds the PEM bundle to trust; it is mounted into the dispatcher pod.
    ``caCert`` is the path of a bundle the dispatcher image already holds, and is
    ignored when ``caSecretName`` is set. ``insecureSkipVerify`` disables
    certificate verification and is meant for local/dev clusters only.
    """

    enabled: bool = False
    caSecretName: Optional[str] = None
    caCert: Optional[str] = None
    insecureSkipVerify: bool = False


class BrokerAuth(BaseModel):
    """Broker credentials, read from a Secret, never inline plaintext.

    ``secretName`` names a Secret of the task's namespace. Each ``*Env`` field
    names one of its keys, which the dispatcher pod gets as an env var of the
    same name, read at connect time. It wins over the inline literal
    (``username``/``token``), a convenience for non-sensitive values. Passwords
    have no inline field on purpose.
    """

    secretName: Optional[str] = None
    username: Optional[str] = None
    usernameEnv: Optional[str] = None
    passwordEnv: Optional[str] = None
    token: Optional[str] = None
    tokenEnv: Optional[str] = None


class BrokerConfig(BaseModel):
    type: Literal["nats", "redis", "rabbitmq"] = "nats"
    address: str
    tls: BrokerTLS = Field(default_factory=BrokerTLS)
    auth: BrokerAuth = Field(default_factory=BrokerAuth)
    # NATS only: what KEDA reads to see waiting messages. By default, port 8222 of
    # the host in ``address``, the account of a server without accounts, and a
    # stream named like the queue.
    # Only a host and a port: KEDA, not the author of the task, sends the request.
    monitoringAddress: Optional[str] = Field(default=None, pattern=MONITORING_ADDRESS)
    account: str = "$G"
    stream: Optional[str] = None


class TaskSpec(BaseModel):
    """Desired state of an ElpioTask (the CRD ``.spec``)."""

    broker: BrokerConfig
    queue: str
    handlerService: str
    rateLimit: Optional[int] = None
    retry: RetryConfig = Field(default_factory=RetryConfig)
    schedule: Optional[str] = None
    minReplicas: int = 0
    maxReplicas: int = 10
    # Unset: the dispatcher of the version of the operator, see elpio.task.
    dispatcherImage: Optional[str] = None

    @classmethod
    def from_cr(cls, spec: Optional[dict]) -> "TaskSpec":
        return cls.model_validate(spec or {})
