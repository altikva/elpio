# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-06-05
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Round-trip the real broker backends against live services.

"""Round-trip the real broker backends against live services.

Skipped unless ELPIO_INTEGRATION=1 (see conftest). `task integration` and the CI
integration job provide redis/rabbitmq/nats. Once the variable is set, a missing
client library or an unreachable broker fails the test: a skip there would leave
CI green without testing anything.

Every test gets its own queue names and removes them afterwards.
"""

import asyncio
import json
import os
import time
import uuid

import pytest

from elpio.dispatcher.core import Dispatcher

pytestmark = pytest.mark.integration

MAX_ATTEMPTS = 3
DEADLINE_SECONDS = 30


def _queue_name():
    return f"elpio-it-{uuid.uuid4().hex[:8]}"


class RedisBackend:
    def __init__(self):
        import redis

        from elpio.dispatcher.brokers import RedisBroker

        self.queue = _queue_name()
        self.dlq = f"{self.queue}:dead"
        addr = os.getenv("ELPIO_REDIS_ADDRESS", "localhost:6379")
        host, _, port = addr.partition(":")
        self._client = redis.Redis(host=host, port=int(port or 6379), socket_connect_timeout=5)
        self._client.ping()
        self.broker = RedisBroker(addr, self.queue)

    def publish(self, body):
        self._client.rpush(self.queue, json.dumps(body))

    def close_broker(self):
        pass

    def pending(self):
        return self._client.llen(self.queue)

    def dead_letters(self):
        return [json.loads(raw) for raw in self._client.lrange(self.dlq, 0, -1)]

    def cleanup(self):
        self._client.delete(self.queue, self.dlq)
        self._client.close()


class RabbitMQBackend:
    def __init__(self):
        import pika

        from elpio.dispatcher.brokers import RabbitMQBroker

        self.queue = _queue_name()
        self.dlq = f"{self.queue}.dead"
        addr = os.getenv("ELPIO_RABBITMQ_ADDRESS", "localhost:5672")
        host, _, port = addr.partition(":")
        # The broker declares both queues.
        self.broker = RabbitMQBroker(addr, self.queue)
        self._conn = pika.BlockingConnection(
            pika.ConnectionParameters(host=host, port=int(port or 5672))
        )
        self._ch = self._conn.channel()
        self._ch.confirm_delivery()

    def publish(self, body):
        self._ch.basic_publish(exchange="", routing_key=self.queue, body=json.dumps(body))

    def close_broker(self):
        # Closing returns any unacked delivery to its queue, so pending() sees it.
        if self.broker._conn.is_open:
            self.broker._conn.close()

    def pending(self):
        return self._ch.queue_declare(queue=self.queue, passive=True).method.message_count

    def dead_letters(self):
        bodies = []
        while True:
            method, props, body = self._ch.basic_get(self.dlq, auto_ack=True)
            if method is None:
                return bodies
            # Persistent, though the test publishes the original without it.
            assert props.delivery_mode == 2
            bodies.append(json.loads(body))

    def cleanup(self):
        self.close_broker()
        self._ch.queue_delete(queue=self.queue)
        self._ch.queue_delete(queue=self.dlq)
        self._conn.close()


def _with_jetstream(action):
    """Run ``action(js)`` on a short-lived connection that fails fast."""
    import nats

    addr = os.getenv("ELPIO_NATS_ADDRESS", "localhost:4222")

    async def run():
        # The first connection still retries with reconnects off; cap it. 0 means no limit.
        nc = await nats.connect(
            f"nats://{addr}",
            allow_reconnect=False,
            max_reconnect_attempts=1,
            connect_timeout=5,
        )
        try:
            return await action(nc.jetstream())
        finally:
            await nc.close()

    return asyncio.run(run())


class NatsBackend:
    def __init__(self):
        from elpio.dispatcher.brokers import NatsBroker

        self.queue = _queue_name()
        self.dlq = f"{self.queue}.dead"
        _with_jetstream(lambda js: js.add_stream(name=self.queue, subjects=[self.queue, self.dlq]))
        self.broker = NatsBroker(os.getenv("ELPIO_NATS_ADDRESS", "localhost:4222"), self.queue)

    def publish(self, body):
        _with_jetstream(lambda js: js.publish(self.queue, json.dumps(body).encode()))

    def close_broker(self):
        self.broker.close()  # drain the connection so no coroutine outlives the loop

    def pending(self):
        """Messages the work consumer has still to deliver or to see acked."""

        async def count(js):
            deadline = time.monotonic() + 5
            while True:
                info = await js.consumer_info(self.queue, f"{self.queue}-workers")
                left = info.num_pending + info.num_ack_pending
                # The server applies acks asynchronously.
                if not left or time.monotonic() > deadline:
                    return left
                await asyncio.sleep(0.1)

        return _with_jetstream(count)

    def dead_letters(self):
        from nats.errors import TimeoutError as NatsTimeout

        async def fetch(js):
            sub = await js.pull_subscribe(self.dlq, durable=f"{self.queue}-dlq")
            try:
                msgs = await sub.fetch(10, timeout=1)
            except NatsTimeout:
                return []
            return [json.loads(m.data) for m in msgs]

        return _with_jetstream(fetch)

    def cleanup(self):
        self.close_broker()
        _with_jetstream(lambda js: js.delete_stream(self.queue))


@pytest.fixture(
    params=[RedisBackend, RabbitMQBackend, NatsBackend], ids=["redis", "rabbitmq", "nats"]
)
def backend(request):
    instance = request.param()
    yield instance
    instance.cleanup()


def _dispatch(broker, statuses, expected):
    """Drive a real Dispatcher and return the bodies it delivered.

    The poster answers with ``statuses`` in turn, then repeats the last one.
    After ``expected`` deliveries a few more steps catch any extra redelivery.
    """
    delivered = []

    def poster(_url, body):
        delivered.append(body)
        return statuses[min(len(delivered), len(statuses)) - 1]

    dispatcher = Dispatcher(broker, "http://handler", poster=poster, max_attempts=MAX_ATTEMPTS)
    deadline = time.monotonic() + DEADLINE_SECONDS
    while len(delivered) < expected and time.monotonic() < deadline:
        dispatcher.step()
    for _ in range(3):
        dispatcher.step()
    return delivered


def test_exhausted_retries_reach_the_dead_letter_queue(backend):
    body = {"task": "doomed"}
    backend.publish(body)

    delivered = _dispatch(backend.broker, [500], MAX_ATTEMPTS)
    backend.close_broker()

    assert delivered == [body] * MAX_ATTEMPTS
    assert backend.dead_letters() == [body]
    assert backend.pending() == 0


def test_one_failure_then_success_is_not_dead_lettered(backend):
    body = {"task": "flaky"}
    backend.publish(body)

    delivered = _dispatch(backend.broker, [500, 200], 2)
    backend.close_broker()

    assert delivered == [body] * 2
    assert backend.dead_letters() == []
    assert backend.pending() == 0


def test_roundtrip(backend):
    backend.publish({"task": "a"})

    msg = backend.broker.poll()
    assert msg is not None and msg.body == {"task": "a"}
    backend.broker.ack(msg)
    assert backend.broker.poll() is None


@pytest.fixture
def uncovered_queue():
    """A NATS stream that covers the work subject only, not ``<queue>.dead``."""
    queue = _queue_name()
    _with_jetstream(lambda js: js.add_stream(name=queue, subjects=[queue]))
    yield queue
    _with_jetstream(lambda js: js.delete_stream(queue))


def test_nats_uncovered_dead_letter_subject_redelivers(monkeypatch, uncovered_queue):
    from elpio.dispatcher import brokers

    addr = os.getenv("ELPIO_NATS_ADDRESS", "localhost:4222")
    _with_jetstream(lambda js: js.publish(uncovered_queue, json.dumps({"task": "d"}).encode()))

    monkeypatch.setattr(brokers, "_NATS_DEAD_LETTER_RETRY_SECONDS", 1)
    broker = brokers.NatsBroker(addr, uncovered_queue)
    try:
        first = broker.poll()
        assert first is not None and first.body == {"task": "d"}
        broker.dead_letter(first)

        deadline = time.monotonic() + 15
        again = None
        while again is None and time.monotonic() < deadline:
            again = broker.poll()
        assert again is not None and again.body == {"task": "d"}
        assert again.attempts == 1
        broker.ack(again)
    finally:
        broker.close()
