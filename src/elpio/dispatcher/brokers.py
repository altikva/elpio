# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-04
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Broker implementations.

"""Broker implementations.

``MemoryBroker`` backs tests and local dev; ``RedisBroker`` is the first real
backend (a Redis list used as a queue); ``RabbitMQBroker`` and ``NatsBroker``
(JetStream) cover the other two. Each one has a dead-letter destination.

A redelivery comes back from ``poll()`` as a new ``Message``, so each adapter
has to restore ``attempts`` from what its broker holds; without that the
dispatcher never reaches ``max_attempts`` and a failing message loops forever.

A dropped connection is retried with a capped backoff, and so is a temporary
server error on a call that holds a message. Refused credentials, a bad
certificate and configuration errors surface.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
import logging
import os
import socket
import ssl
import time
from abc import abstractmethod
from dataclasses import dataclass
from typing import Any, Callable, Iterable, List, Optional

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
# Longest one NATS reconnect attempt may take; nats.connect retries by itself
# for minutes, during which a shutdown request would go unseen.
_NATS_RECONNECT_TIMEOUT_SECONDS = 10
# The client tries a server that refuses its password for two minutes. At startup
# the worker exits well before, so that the task shows it is not running.
_NATS_START_TIMEOUT_SECONDS = 5
# AMQP ACCESS_REFUSED and NOT_ALLOWED: the broker closes for a reason that a new
# connection with the same settings would meet again.
_AMQP_REFUSAL_CODES = (403, 530)
# Redis error codes that clear up by themselves or with a failover. Older clients
# raise some of them as a plain ResponseError, with the code leading the text.
_REDIS_TEMPORARY_CODES = ("READONLY", "OOM", "LOADING", "CLUSTERDOWN", "TRYAGAIN", "MASTERDOWN")
# Network failures that any client library may let through unwrapped.
_NETWORK_ERRORS = (ConnectionError, TimeoutError, socket.gaierror, ssl.SSLEOFError)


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


@dataclass
class Backoff:
    """How to wait between attempts to reach a broker that dropped the connection.

    The delay doubles from ``first`` up to ``cap``. ``attempts`` bounds the calls
    that hold no message, so a broker that never comes back ends the worker
    instead of leaving it looking healthy.
    """

    first: float = 0.5
    cap: float = 30.0
    attempts: int = 10
    sleep: Callable[[float], None] = time.sleep

    def delay(self, failures: int) -> float:
        # The exponent is bounded: an unlimited retry would overflow a float.
        return min(self.first * 2 ** min(failures - 1, 30), self.cap)


def _bad_certificate(exc: Optional[BaseException]) -> bool:
    """True when a certificate check caused ``exc``, however a client wrapped it."""
    seen: set = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, ssl.SSLCertVerificationError):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


class _ReconnectingBroker(Broker):
    """A broker over a network connection that can drop."""

    def __init__(self, backoff: Optional[Backoff]) -> None:
        self._backoff = backoff or Backoff()
        self._broken = False
        self._stopping = False

    def stop(self) -> None:
        self._stopping = True

    def _connect(self) -> None:
        """Replace a lost connection. Nothing to do if the client does it itself."""

    @abstractmethod
    def _is_lost(self, exc: Exception) -> bool:
        """True if ``exc`` means the connection dropped and a retry may work."""

    def _is_temporary(self, exc: Exception) -> bool:
        """True if the server refused the call for a reason that should pass."""
        return False

    def _before_retry(self, exc: Exception) -> None:
        """Get ready for another attempt after ``exc``."""

    def _call(
        self, what: str, operation: Callable[[], Any], *, holds_message: bool = False
    ) -> Any:
        """Run ``operation``, reconnecting with backoff while the connection is lost.

        With ``holds_message``, the message exists nowhere but in this process, so
        the call is retried until it goes through, temporary server errors
        included. Any other call raises after ``Backoff.attempts`` tries, and
        returns None once a shutdown is requested.
        """
        name = type(self).__name__
        for failures in itertools.count(1):
            try:
                if self._broken:
                    self._connect()
                    self._broken = False
                return operation()
            except Exception as exc:
                lost = self._is_lost(exc)
                retry = lost or (holds_message and self._is_temporary(exc))
                if not retry or _bad_certificate(exc):
                    raise
                if lost:
                    self._broken = True
                self._before_retry(exc)
                reason = f"{type(exc).__name__}: {exc}"
                if not holds_message:
                    if self._stopping:
                        logger.warning("%s: %s abandoned on shutdown (%s)", name, what, reason)
                        return None
                    if failures >= self._backoff.attempts:
                        logger.error(
                            "%s: %s gave up after %d attempts (%s)", name, what, failures, reason
                        )
                        raise
                delay = self._backoff.delay(failures)
                logger.warning(
                    "%s: %s %s (%s), next attempt in %.1fs",
                    name,
                    what,
                    "lost the connection" if lost else "was refused",
                    reason,
                    delay,
                )
                self._pause(delay)

    def _pause(self, delay: float) -> None:
        """Sleep ``delay``, a second at a time so a shutdown request cuts it short."""
        if self._stopping:
            self._backoff.sleep(min(delay, 1.0))
            return
        while delay > 0 and not self._stopping:
            self._backoff.sleep(min(delay, 1.0))
            delay -= 1.0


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


class RedisBroker(_ReconnectingBroker):
    """A Redis list as a FIFO queue (LPOP to consume, RPUSH to requeue).

    A requeued message that has failed is stored as a prefixed envelope holding
    its attempt count and body; anything else on the list is a raw JSON body.
    Messages that exhaust their retries are RPUSHed to a dead-letter list
    (``dlq``, defaulting to ``"<queue>:dead"``) instead of being dropped.

    ``LPOP`` removes the message, so a requeue or dead-letter that meets a lost
    connection or a temporary server error is retried until it goes through. A
    reply lost after Redis ran the command can duplicate that push. Any other
    error surfaces, after the entry is written to the error log with its list so
    that it can be pushed back by hand. That log line holds the message body.
    """

    def __init__(
        self,
        address: str,
        queue: str,
        dlq: Optional[str] = None,
        *,
        creds: Optional[Credentials] = None,
        tls: Optional[TLSConfig] = None,
        backoff: Optional[Backoff] = None,
    ) -> None:
        import redis

        super().__init__(backoff)
        self._redis = redis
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
        raw = self._call("poll", lambda: self._client.lpop(self._queue))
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
        self._push("nack", self._queue, entry)

    def dead_letter(self, msg: Message) -> None:
        self._push("dead_letter", self._dlq, json.dumps(msg.body))

    def _push(self, what: str, key: str, entry: str) -> None:
        """RPUSH a message that only this process holds, logging it if that fails."""
        try:
            self._call(what, lambda: self._client.rpush(key, entry), holds_message=True)
        except Exception as exc:
            logger.error(
                "RedisBroker: %s failed (%s: %s), message not stored. RPUSH to %r to recover: %s",
                what,
                type(exc).__name__,
                exc,
                key,
                entry,
            )
            raise

    def close(self) -> None:
        try:
            self._client.close()
        except Exception:
            logger.exception("RedisBroker: close failed")

    def _is_lost(self, exc: Exception) -> bool:
        errors = self._redis.exceptions
        # Both subclass redis' ConnectionError, and no retry will fix them.
        if isinstance(exc, (errors.AuthenticationError, errors.AuthorizationError)):
            return False
        return isinstance(exc, (errors.ConnectionError, errors.TimeoutError))

    def _is_temporary(self, exc: Exception) -> bool:
        errors = self._redis.exceptions
        classes = (
            errors.ReadOnlyError,
            errors.OutOfMemoryError,
            errors.ClusterDownError,  # MasterDownError too
            errors.TryAgainError,
        )
        if isinstance(exc, classes):
            return True
        return isinstance(exc, errors.ResponseError) and (
            str(exc).partition(" ")[0] in _REDIS_TEMPORARY_CODES
        )

    def _before_retry(self, exc: Exception) -> None:
        # After a failover the open connection still leads to the old primary.
        if isinstance(exc, self._redis.exceptions.ReadOnlyError):
            self._client.connection_pool.disconnect()


class RabbitMQBroker(_ReconnectingBroker):
    """A durable RabbitMQ queue consumed one message at a time (basic_get).

    A requeue cannot change a delivery's headers, so a retry is published again
    with the attempt count and the original is acked afterwards. A crash between
    the two leaves a duplicate rather than losing the message.

    A message that exhausts its retries goes to a durable dead-letter queue
    (``dlq``, defaulting to ``"<queue>.dead"``) the same way, as a persistent
    message.

    A lost connection voids the delivery tags of its channel. What was in flight
    is left for RabbitMQ to redeliver, never settled on the new channel.
    """

    def __init__(
        self,
        address: str,
        queue: str,
        dlq: Optional[str] = None,
        *,
        creds: Optional[Credentials] = None,
        tls: Optional[TLSConfig] = None,
        backoff: Optional[Backoff] = None,
    ) -> None:
        import pika

        super().__init__(backoff)
        self._pika = pika
        creds = creds or Credentials()
        tls = tls or TLSConfig()
        host, _, port = address.partition(":")
        params: dict = {"host": host, "port": int(port or 5672)}
        if creds.username or creds.password:
            params["credentials"] = pika.PlainCredentials(
                creds.username or "guest", creds.password or ""
            )
        if tls.enabled:
            ctx = ssl.create_default_context(cafile=tls.ca_cert)
            if tls.insecure_skip_verify:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            params["ssl_options"] = pika.SSLOptions(ctx, server_hostname=host)
        self._params = pika.ConnectionParameters(**params)
        self._queue = queue
        self._dlq = dlq or f"{queue}.dead"
        self._inflight: dict = {}
        self._conn: Any = None
        # Counts connections, so a message id never names a later channel's tag.
        self._generation = 0
        self._connect()

    def _connect(self) -> None:
        self._inflight.clear()
        self.close()
        self._conn = self._pika.BlockingConnection(self._params)
        self._ch = self._conn.channel()
        # Make a publish raise when the broker does not take the message, so an
        # original is only acked once its copy is safe.
        self._ch.confirm_delivery()
        self._ch.queue_declare(queue=self._queue, durable=True)
        self._ch.queue_declare(queue=self._dlq, durable=True)
        self._generation += 1

    def poll(self) -> Optional[Message]:
        got = self._call("poll", lambda: self._ch.basic_get(self._queue, auto_ack=False))
        if got is None or got[0] is None:
            return None
        method, props, body = got
        mid = f"{self._generation}-{method.delivery_tag}"
        self._inflight[mid] = (method.delivery_tag, props, body)
        attempts = (props.headers or {}).get(_RABBITMQ_ATTEMPTS_HEADER, 0)
        return Message(id=mid, body=json.loads(body), attempts=attempts)

    # Each settle looks the delivery up inside the retried call: after a
    # reconnect it is gone, and there is nothing left to send.

    def ack(self, msg: Message) -> None:
        def settle() -> None:
            delivery = self._inflight.pop(msg.id, None)
            if delivery is not None:
                self._ch.basic_ack(delivery[0])

        self._call("ack", settle)

    def nack(self, msg: Message, requeue: bool = True) -> None:
        def settle() -> None:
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

        self._call("nack", settle)

    def _republish(self, props: Any, body: bytes, attempts: int) -> None:
        """Put a copy of a delivery at the back of the queue with its count."""
        retry = self._copy_properties(props)
        retry.headers[_RABBITMQ_ATTEMPTS_HEADER] = attempts
        self._publish(self._queue, body, retry)

    def _copy_properties(self, props: Any) -> Any:
        """The producer's properties, made safe to publish a second time."""
        headers = dict(props.headers or {})
        # CC would send every copy to the queues it names.
        headers.pop("CC", None)
        clone = copy.copy(props)
        clone.headers = headers
        # RabbitMQ refuses a user_id other than the publishing connection's user.
        clone.user_id = None
        return clone

    def _publish(self, queue: str, body: bytes, props: Any) -> None:
        """Publish to ``queue``; raises if the broker refuses or cannot route it."""
        self._ch.basic_publish(
            exchange="",
            routing_key=queue,
            body=body,
            properties=props,
            mandatory=True,
        )

    def dead_letter(self, msg: Message) -> None:
        def settle() -> None:
            delivery = self._inflight.get(msg.id)
            if delivery is None:
                return
            tag, props, body = delivery
            dead = self._copy_properties(props)
            dead.delivery_mode = 2  # persistent: survives a broker restart
            # A producer's TTL would delete the message from the dead-letter queue.
            dead.expiration = None
            # A message moved back to the queue starts with all its attempts.
            dead.headers.pop(_RABBITMQ_ATTEMPTS_HEADER, None)
            self._publish(self._dlq, body, dead)
            self._ch.basic_ack(tag)
            del self._inflight[msg.id]

        self._call("dead_letter", settle)

    def close(self) -> None:
        if self._conn is None or not self._conn.is_open:
            return
        try:
            self._conn.close()
        except Exception:
            logger.exception("RabbitMQBroker: close failed")

    def _is_lost(self, exc: Exception) -> bool:
        errors = self._pika.exceptions
        refused = (
            errors.AuthenticationError,
            errors.ProbableAuthenticationError,
            errors.ProbableAccessDeniedError,
            errors.IncompatibleProtocolError,
        )
        if isinstance(exc, refused):
            return False
        if isinstance(exc, errors.ConnectionClosedByBroker):
            return exc.reply_code not in _AMQP_REFUSAL_CODES
        if isinstance(exc, errors.ChannelWrongStateError):
            # A channel closed on a live connection is a protocol error.
            return not self._conn.is_open
        return isinstance(exc, (errors.AMQPConnectionError,) + _NETWORK_ERRORS)


class NatsBroker(_ReconnectingBroker):
    """A NATS JetStream pull consumer, driven synchronously over a private loop.

    nats is an async client, but the ``Broker`` interface (and the dispatcher
    loop that drives it) is synchronous. We bridge the two by owning a private
    event loop and pumping each coroutine through ``run_until_complete``. That
    sync-over-async bridge is a deliberate tradeoff: it keeps the broker contract
    uniform across redis/rabbitmq/nats at the cost of a private loop and the
    fragility of running one coroutine at a time. The cleaner long-term path is
    an async dispatcher core that awaits the nats client natively; until then we
    guard every ``run_until_complete`` so a transient failure (a failed ack,
    say) logs and is swallowed instead of crashing the loop.

    The client reconnects by itself, and buffers acks meanwhile. It gives up
    after about two minutes and closes for good; only then is a new connection
    built here. Messages of the closed one are redelivered by JetStream.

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
        backoff: Optional[Backoff] = None,
    ) -> None:
        import nats

        super().__init__(backoff)
        self._nats = nats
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
            ctx = ssl.create_default_context(cafile=tls.ca_cert)
            if tls.insecure_skip_verify:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            connect_kwargs["tls"] = ctx
        self._connect_kwargs = connect_kwargs
        self._subject = queue
        self._dlq = dlq or f"{queue}.dead"
        self._inflight: dict = {}
        self._seq = 0
        self._loop = asyncio.new_event_loop()
        self._closed = False
        try:
            self._open(asyncio.wait_for(nats.connect(**connect_kwargs), _NATS_START_TIMEOUT_SECONDS))
        except asyncio.TimeoutError:
            raise ConnectionError(
                f"no NATS connection after {_NATS_START_TIMEOUT_SECONDS}s: "
                "check the address, the credentials and the CA"
            ) from None

    def _open(self, connecting: Any) -> None:
        self._nc = self._loop.run_until_complete(connecting)
        self._js = self._nc.jetstream()
        self._sub = self._run_init_subscribe(
            self._js, self._subject, f"{self._subject}-workers"
        )

    def _connect(self) -> None:
        self._inflight.clear()
        if not self._nc.is_closed:
            # A connection whose subscribe failed: do not leave it open.
            self._run(self._nc.close(), what="close")
        self._open(
            asyncio.wait_for(
                self._nats.connect(**self._connect_kwargs), _NATS_RECONNECT_TIMEOUT_SECONDS
            )
        )

    def _is_lost(self, exc: Exception) -> bool:
        errors = self._nats.errors
        lost = (
            errors.ConnectionClosedError,
            errors.NoServersError,
            errors.StaleConnectionError,
            asyncio.TimeoutError,
        )
        return isinstance(exc, lost + _NETWORK_ERRORS)

    def _check_open(self) -> None:
        if self._nc.is_closed:
            raise self._nats.errors.ConnectionClosedError()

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

    def _fetch(self) -> list:
        self._check_open()
        try:
            return self._loop.run_until_complete(self._sub.fetch(1, timeout=1))
        except asyncio.TimeoutError:
            # An empty queue, or the client reconnecting, which it logs itself.
            return []
        except Exception:
            logger.exception("NatsBroker: poll failed")
            return []

    def poll(self) -> Optional[Message]:
        msgs = self._call("poll", self._fetch)
        if not msgs:
            return None
        raw = msgs[0]
        self._seq += 1
        mid = str(self._seq)
        self._inflight[mid] = raw
        # JetStream counts this delivery too; ``attempts`` counts past failures.
        attempts = raw.metadata.num_delivered - 1
        return Message(id=mid, body=json.loads(raw.data), attempts=attempts)

    def _settle(self, msg: Message, what: str, send: Callable[[Any], Any]) -> None:
        def settle() -> None:
            self._check_open()
            raw = self._inflight.pop(msg.id, None)
            if raw is not None:
                self._run(send(raw), what=what)

        self._call(what, settle)

    def ack(self, msg: Message) -> None:
        self._settle(msg, "ack", lambda raw: raw.ack())

    def nack(self, msg: Message, requeue: bool = True) -> None:
        self._settle(msg, "nack", lambda raw: raw.nak() if requeue else raw.term())

    def dead_letter(self, msg: Message) -> None:
        def settle() -> None:
            self._check_open()
            raw = self._inflight.pop(msg.id, None)
            if raw is None:
                return
            try:
                self._loop.run_until_complete(
                    self._js.publish(self._dlq, json.dumps(msg.body).encode())
                )
            except Exception:
                self._check_open()
                # Not through _run: acking after a failed publish would lose the message.
                logger.exception(
                    "NatsBroker: dead_letter publish to %r failed; a JetStream stream must "
                    "cover that subject. The message is not acked and will be redelivered.",
                    self._dlq,
                )
                self._run(
                    raw.nak(delay=_NATS_DEAD_LETTER_RETRY_SECONDS),
                    what="dead_letter nak",
                )
                return
            self._run(raw.ack(), what="dead_letter ack")

        self._call("dead_letter", settle)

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
