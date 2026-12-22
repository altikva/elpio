# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Broker implementations.

"""Broker implementations.

``MemoryBroker`` backs tests and local dev; ``RedisBroker`` is the first real
backend (a Redis list used as a queue). NATS/RabbitMQ are follow-ups.

A redelivery comes back from ``poll()`` as a new ``Message``, so each adapter
has to restore ``attempts`` from what its broker holds; without that the
dispatcher never reaches ``max_attempts`` and a failing message loops forever.
"""

from __future__ import annotations

import copy
import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Iterable, List, Optional

from elpio.dispatcher.core import Broker, Message

logger = logging.getLogger(__name__)

# Marks a Redis entry the dispatcher requeued. Producers push raw JSON, and no
# JSON document can start this way, so their bodies are never read as envelopes.
_REDIS_RETRY_PREFIX = b"elpio-envelope:v1:"
# RabbitMQ message header holding the number of failed attempts.
_RABBITMQ_ATTEMPTS_HEADER = "x-elpio-attempts"
# How long NATS waits before redelivering a message that could not be
# dead-lettered. Without a delay a missing stream would make it loop at full speed.
_NATS_DEAD_LETTER_RETRY_SECONDS = 30


@dataclass
class TLSConfig:
    """TLS wiring for a broker connection.

    ``ca_cert`` is a path to a PEM bundle (mounted from a Secret). When
    ``insecure_skip_verify`` is set the broker skips certificate verification,
    which is for local/dev clusters only.
    """

    enabled: bool = False
    ca_cert: Optional[str] = None
    insecure_skip_verify: bool = False


@dataclass
class Credentials:
    """Resolved broker credentials.

    These are already dereferenced from the environment, so they hold the actual
    secret values (or ``None``). Build them with :func:`resolve_credentials` so
    nothing sensitive has to live inline in the CR.
    """

    username: Optional[str] = None
    password: Optional[str] = None
    token: Optional[str] = None


def _env(name: Optional[str]) -> Optional[str]:
    return os.getenv(name) if name else None


def resolve_credentials(
    *,
    username: Optional[str] = None,
    username_env: Optional[str] = None,
    password_env: Optional[str] = None,
    token: Optional[str] = None,
    token_env: Optional[str] = None,
) -> Credentials:
    """Resolve credentials, preferring env vars over inline literals.

    Precedence per value: the ``*_env`` var name (read here) wins over the inline
    literal. Passwords are env-only by design, so there is no inline password
    argument. The env vars themselves are populated in the dispatcher pod from a
    Secret, so no secret value lives in the spec.
    """
    return Credentials(
        username=_env(username_env) or username,
        password=_env(password_env),
        token=_env(token_env) or token,
    )


def credentials_from_env() -> Credentials:
    """Resolve credentials from the dispatcher's own ELPIO_BROKER_* env.

    The ELPIO_BROKER_*_ENV vars name *other* env vars (the ones a Secret feeds),
    so a password never appears in the spec or in a fixed-name var.
    """
    return resolve_credentials(
        username=os.getenv("ELPIO_BROKER_USERNAME"),
        username_env=os.getenv("ELPIO_BROKER_USERNAME_ENV"),
        password_env=os.getenv("ELPIO_BROKER_PASSWORD_ENV"),
        token=os.getenv("ELPIO_BROKER_TOKEN"),
        token_env=os.getenv("ELPIO_BROKER_TOKEN_ENV"),
    )


def tls_from_env() -> TLSConfig:
    """Read TLS settings from the dispatcher's ELPIO_BROKER_TLS_* env."""
    return TLSConfig(
        enabled=os.getenv("ELPIO_BROKER_TLS", "").lower() in ("1", "true", "yes"),
        ca_cert=os.getenv("ELPIO_BROKER_TLS_CA") or None,
        insecure_skip_verify=os.getenv("ELPIO_BROKER_TLS_INSECURE", "").lower()
        in ("1", "true", "yes"),
    )


class MemoryBroker(Broker):
    def __init__(self, messages: Optional[Iterable[Message]] = None) -> None:
        self._queue: List[Message] = list(messages or [])
        self.acked: List[Message] = []
        self.requeued: List[Message] = []
        self.dead: List[Message] = []

    def poll(self) -> Optional[Message]:
        return self._queue.pop(0) if self._queue else None

    def ack(self, msg: Message) -> None:
        self.acked.append(msg)

    def nack(self, msg: Message, requeue: bool = True) -> None:
        if requeue:
            self._queue.append(msg)
            self.requeued.append(msg)

    def dead_letter(self, msg: Message) -> None:
        self.dead.append(msg)


class RedisBroker(Broker):
    """A Redis list as a FIFO queue (LPOP to consume, RPUSH to requeue).

    A requeued message that has failed is stored as a prefixed envelope holding
    its attempt count and body; anything else on the list is a raw JSON body.
    Messages that exhaust their retries are RPUSHed to a dead-letter list
    (``dlq``, defaulting to ``"<queue>:dead"``) instead of being dropped.
    """

    def __init__(
        self,
        address: str,
        queue: str,
        dlq: Optional[str] = None,
        *,
        creds: Optional[Credentials] = None,
        tls: Optional[TLSConfig] = None,
    ) -> None:
        import redis

        creds = creds or Credentials()
        tls = tls or TLSConfig()
        host, _, port = address.partition(":")
        kwargs: dict = {"host": host, "port": int(port or 6379)}
        if creds.username:
            kwargs["username"] = creds.username
        if creds.password:
            kwargs["password"] = creds.password
        if tls.enabled:
            kwargs["ssl"] = True
            if tls.ca_cert:
                kwargs["ssl_ca_certs"] = tls.ca_cert
            if tls.insecure_skip_verify:
                kwargs["ssl_cert_reqs"] = None
        self._client = redis.Redis(**kwargs)
        self._queue = queue
        self._dlq = dlq or f"{queue}:dead"
        self._seq = 0

    def poll(self) -> Optional[Message]:
        raw = self._client.lpop(self._queue)
        if raw is None:
            return None
        data = raw.encode() if isinstance(raw, str) else raw
        attempts = 0
        if data.startswith(_REDIS_RETRY_PREFIX):
            envelope = json.loads(data[len(_REDIS_RETRY_PREFIX) :])
            attempts, body = envelope["attempts"], envelope["body"]
        else:
            body = json.loads(data)
        self._seq += 1
        return Message(id=f"{self._queue}-{self._seq}", body=body, attempts=attempts)

    def ack(self, msg: Message) -> None:
        # LPOP already removed it; nothing to do.
        return None

    def nack(self, msg: Message, requeue: bool = True) -> None:
        if not requeue:
            return
        if msg.attempts:
            envelope = {"attempts": msg.attempts, "body": msg.body}
            entry = _REDIS_RETRY_PREFIX.decode() + json.dumps(envelope)
        else:
            entry = json.dumps(msg.body)
        self._client.rpush(self._queue, entry)

    def dead_letter(self, msg: Message) -> None:
        self._client.rpush(self._dlq, json.dumps(msg.body))


class RabbitMQBroker(Broker):
    """A durable RabbitMQ queue consumed one message at a time (basic_get).

    A requeue cannot change a delivery's headers, so a retry is published again
    with the attempt count and the original is acked afterwards. A crash between
    the two leaves a duplicate rather than losing the message.
    """

    def __init__(
        self,
        address: str,
        queue: str,
        dlq: Optional[str] = None,
        *,
        creds: Optional[Credentials] = None,
        tls: Optional[TLSConfig] = None,
    ) -> None:
        import pika

        creds = creds or Credentials()
        tls = tls or TLSConfig()
        host, _, port = address.partition(":")
        params: dict = {"host": host, "port": int(port or 5672)}
        if creds.username or creds.password:
            params["credentials"] = pika.PlainCredentials(
                creds.username or "guest", creds.password or ""
            )
        if tls.enabled:
            import ssl

            ctx = ssl.create_default_context(cafile=tls.ca_cert)
            if tls.insecure_skip_verify:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            params["ssl_options"] = pika.SSLOptions(ctx, server_hostname=host)
        self._conn = pika.BlockingConnection(pika.ConnectionParameters(**params))
        self._ch = self._conn.channel()
        # Make a publish raise when the broker does not take the message, so an
        # original is only acked once its copy is safe.
        self._ch.confirm_delivery()
        self._queue = queue
        self._dlq = dlq or f"{queue}.dead"
        self._ch.queue_declare(queue=queue, durable=True)
        self._ch.queue_declare(queue=self._dlq, durable=True)
        self._inflight: dict = {}

    def poll(self) -> Optional[Message]:
        method, props, body = self._ch.basic_get(self._queue, auto_ack=False)
        if method is None:
            return None
        mid = str(method.delivery_tag)
        self._inflight[mid] = (method.delivery_tag, props, body)
        attempts = (props.headers or {}).get(_RABBITMQ_ATTEMPTS_HEADER, 0)
        return Message(id=mid, body=json.loads(body), attempts=attempts)

    def ack(self, msg: Message) -> None:
        delivery = self._inflight.pop(msg.id, None)
        if delivery is not None:
            self._ch.basic_ack(delivery[0])

    def nack(self, msg: Message, requeue: bool = True) -> None:
        delivery = self._inflight.get(msg.id)
        if delivery is None:
            return
        tag, props, body = delivery
        if requeue:
            self._republish(props, body, msg.attempts)
            self._ch.basic_ack(tag)
        else:
            self._ch.basic_nack(tag, requeue=False)
        del self._inflight[msg.id]

    def _republish(self, props: Any, body: bytes, attempts: int) -> None:
        """Put a copy of a delivery at the back of the queue with its count."""
        headers = dict(props.headers or {})
        # CC would send a copy of every retry to the queues it names.
        headers.pop("CC", None)
        headers[_RABBITMQ_ATTEMPTS_HEADER] = attempts
        retry = copy.copy(props)
        retry.headers = headers
        # RabbitMQ refuses a user_id other than the publishing connection's user.
        retry.user_id = None
        self._ch.basic_publish(
            exchange="",
            routing_key=self._queue,
            body=body,
            properties=retry,
            mandatory=True,
        )

    def dead_letter(self, msg: Message) -> None:
        self._ch.basic_publish(exchange="", routing_key=self._dlq, body=json.dumps(msg.body))
        delivery = self._inflight.pop(msg.id, None)
        if delivery is not None:
            self._ch.basic_ack(delivery[0])


class NatsBroker(Broker):
    """A NATS JetStream pull consumer, driven synchronously over a private loop.

    nats is an async client, but the ``Broker`` interface (and the dispatcher
    loop that drives it) is synchronous. We bridge the two by owning a private
    event loop and pumping each coroutine through ``run_until_complete``. That
    sync-over-async bridge is a deliberate tradeoff: it keeps the broker contract
    uniform across redis/rabbitmq/nats at the cost of a private loop and the
    fragility of running one coroutine at a time. The cleaner long-term path is
    an async dispatcher core that awaits the nats client natively; until then we
    guard every ``run_until_complete`` so a transient failure (a dropped
    connection mid-ack, say) logs and is swallowed instead of crashing the loop.

    A JetStream stream must cover the dead-letter subject (``<queue>.dead`` by
    default), otherwise publishing to it fails. The message is then not acked: it
    is redelivered after a delay until the dead-letter publish succeeds.
    """

    def __init__(
        self,
        address: str,
        queue: str,
        dlq: Optional[str] = None,
        *,
        creds: Optional[Credentials] = None,
        tls: Optional[TLSConfig] = None,
    ) -> None:
        import asyncio

        import nats

        creds = creds or Credentials()
        tls = tls or TLSConfig()
        scheme = "tls" if tls.enabled and "://" not in address else "nats"
        url = address if "://" in address else f"{scheme}://{address}"
        connect_kwargs: dict = {"servers": [url]}
        if creds.token:
            connect_kwargs["token"] = creds.token
        if creds.username:
            connect_kwargs["user"] = creds.username
        if creds.password:
            connect_kwargs["password"] = creds.password
        if tls.enabled:
            import ssl

            ctx = ssl.create_default_context(cafile=tls.ca_cert)
            if tls.insecure_skip_verify:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            connect_kwargs["tls"] = ctx
        self._loop = asyncio.new_event_loop()
        self._closed = False
        self._nc = self._loop.run_until_complete(nats.connect(**connect_kwargs))
        self._js = self._nc.jetstream()
        self._subject = queue
        self._dlq = dlq or f"{queue}.dead"
        self._sub = self._run_init_subscribe(
            self._js, self._subject, f"{queue}-workers"
        )
        self._inflight: dict = {}
        self._seq = 0

    def _run_init_subscribe(self, js: Any, subject: str, durable: str) -> Any:
        """Open the JetStream pull subscription. Split out so tests can stub it."""
        return self._loop.run_until_complete(
            js.pull_subscribe(subject, durable=durable)
        )

    def _run(self, coro: Any, *, what: str) -> Any:
        """Drive a coroutine to completion, swallowing transient errors.

        A broken connection during ack/nack/dead_letter/poll must not crash the
        dispatcher loop; we log and return ``None`` so the caller can carry on.
        """
        try:
            return self._loop.run_until_complete(coro)
        except Exception:
            logger.exception("NatsBroker: %s failed", what)
            return None

    def poll(self) -> Optional[Message]:
        msgs = self._run(self._sub.fetch(1, timeout=1), what="poll")
        if not msgs:
            return None
        raw = msgs[0]
        self._seq += 1
        mid = str(self._seq)
        self._inflight[mid] = raw
        # JetStream counts this delivery too; ``attempts`` counts past failures.
        attempts = raw.metadata.num_delivered - 1
        return Message(id=mid, body=json.loads(raw.data), attempts=attempts)

    def ack(self, msg: Message) -> None:
        raw = self._inflight.pop(msg.id, None)
        if raw is not None:
            self._run(raw.ack(), what="ack")

    def nack(self, msg: Message, requeue: bool = True) -> None:
        raw = self._inflight.pop(msg.id, None)
        if raw is not None:
            self._run(raw.nak() if requeue else raw.term(), what="nack")

    def dead_letter(self, msg: Message) -> None:
        raw = self._inflight.pop(msg.id, None)
        try:
            self._loop.run_until_complete(
                self._js.publish(self._dlq, json.dumps(msg.body).encode())
            )
        except Exception:
            # Not through _run: acking after a failed publish would lose the message.
            logger.exception(
                "NatsBroker: dead_letter publish to %r failed; a JetStream stream must "
                "cover that subject. The message is not acked and will be redelivered.",
                self._dlq,
            )
            if raw is not None:
                self._run(
                    raw.nak(delay=_NATS_DEAD_LETTER_RETRY_SECONDS),
                    what="dead_letter nak",
                )
            return
        if raw is not None:
            self._run(raw.ack(), what="dead_letter ack")

    def close(self) -> None:
        """Close the NATS connection, then the loop. Idempotent.

        Closing the connection first stops the client's background flusher; doing
        it the other way round leaves a coroutine to be GC'd against a closed loop
        ("Event loop is closed"). Safe to call more than once: the ``_closed``
        guard and ``loop.is_closed()`` check both short-circuit a repeat call.
        """
        if self._closed or self._loop.is_closed():
            self._closed = True
            return
        self._closed = True
        try:
            self._loop.run_until_complete(self._nc.close())
        except Exception:
            logger.exception("NatsBroker: close failed")
        finally:
            self._loop.close()

    def __del__(self) -> None:
        # Best-effort safety net for callers that forget close(). Never raise
        # from a finalizer — a partially built object may be missing attrs.
        try:
            self.close()
        except Exception:
            pass


# Broker registry — keyed by ELPIO_BROKER_TYPE. Each class lazily imports its
# client library, so referencing the registry doesn't require every dependency.
BROKERS = {
    "redis": RedisBroker,
    "rabbitmq": RabbitMQBroker,
    "nats": NatsBroker,
}


def make_broker(
    broker_type: str,
    address: str,
    queue: str,
    dlq: Optional[str] = None,
    *,
    creds: Optional[Credentials] = None,
    tls: Optional[TLSConfig] = None,
) -> Broker:
    try:
        cls = BROKERS[broker_type]
    except KeyError:
        raise SystemExit(
            f"dispatcher: unknown broker {broker_type!r} (expected {sorted(BROKERS)})"
        )
    return cls(address, queue, dlq=dlq, creds=creds, tls=tls)
