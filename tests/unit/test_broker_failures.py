# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-05
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Unit tests for the broker adapters' failure paths: connect
#              errors, ack and nack after the handler, and close.

import sys
import types

import pytest

from elpio.dispatcher import brokers
from elpio.dispatcher.brokers import TLSConfig
from elpio.dispatcher.core import Dispatcher, Message


def _step(broker, status, **kwargs):
    """Run one dispatch cycle with a handler that answers ``status``."""
    dispatcher = Dispatcher(broker, "http://handler", poster=lambda url, body: status, **kwargs)
    return dispatcher.step()


# ---- Redis ------------------------------------------------------------------


class FakeRedis:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.lists = {}

    def lpop(self, key):
        items = self.lists.get(key)
        return items.pop(0) if items else None

    def rpush(self, key, value):
        self.lists.setdefault(key, []).append(value)


@pytest.fixture
def redis_module(monkeypatch):
    module = types.ModuleType("redis")
    module.Redis = FakeRedis
    monkeypatch.setitem(sys.modules, "redis", module)
    return module


def _redis_broker(*bodies):
    broker = brokers.RedisBroker("redis.infra", "jobs")
    broker._client.lists["jobs"] = list(bodies)
    return broker


def test_redis_connect_failure_propagates(redis_module):
    def refuse(**kwargs):
        raise ConnectionError("refused")

    redis_module.Redis = refuse
    with pytest.raises(ConnectionError):
        brokers.RedisBroker("redis.infra", "jobs")


def test_redis_defaults_the_port_and_can_skip_verification(redis_module):
    broker = brokers.RedisBroker(
        "redis.infra", "jobs", tls=TLSConfig(enabled=True, insecure_skip_verify=True)
    )
    assert broker._client.kwargs == {
        "host": "redis.infra",
        "port": 6379,
        "ssl": True,
        "ssl_cert_reqs": None,
    }


def test_redis_empty_queue_polls_none(redis_module):
    assert _step(_redis_broker(), 200) is False


def test_redis_success_consumes_the_message(redis_module):
    broker = _redis_broker('{"n": 1}')
    assert _step(broker, 200) is True
    assert broker._client.lists == {"jobs": []}


def test_redis_failure_requeues_the_body(redis_module):
    broker = _redis_broker('{"n": 1}')
    _step(broker, 500)
    assert broker._client.lists == {"jobs": ['{"n": 1}']}


def test_redis_exhausted_failure_goes_to_the_dead_letter_list(redis_module):
    broker = _redis_broker('{"n": 1}')
    _step(broker, 500, max_attempts=1)
    assert broker._client.lists == {"jobs": [], "jobs:dead": ['{"n": 1}']}


def test_redis_nack_without_requeue_drops_the_message(redis_module):
    broker = _redis_broker('{"n": 1}')
    broker.nack(broker.poll(), requeue=False)
    assert broker._client.lists == {"jobs": []}


# ---- RabbitMQ ---------------------------------------------------------------


class FakeChannel:
    def __init__(self):
        self.deliveries = []
        self.calls = []

    def queue_declare(self, queue, durable):
        pass

    def basic_get(self, queue, auto_ack):
        if not self.deliveries:
            return None, None, None
        tag, body = self.deliveries.pop(0)
        return types.SimpleNamespace(delivery_tag=tag), None, body

    def basic_ack(self, tag):
        self.calls.append(("ack", tag))

    def basic_nack(self, tag, requeue):
        self.calls.append(("nack", tag, requeue))

    def basic_publish(self, exchange, routing_key, body):
        self.calls.append(("publish", routing_key, body))


class FakeConnection:
    def __init__(self, params):
        self.params = params
        self._channel = FakeChannel()

    def channel(self):
        return self._channel


@pytest.fixture
def pika_module(monkeypatch):
    module = types.ModuleType("pika")
    module.ConnectionParameters = lambda **kwargs: kwargs
    module.BlockingConnection = FakeConnection
    module.SSLOptions = lambda context, server_hostname: context
    monkeypatch.setitem(sys.modules, "pika", module)
    return module


def _rabbit_broker(*deliveries):
    broker = brokers.RabbitMQBroker("rabbit.infra", "jobs")
    broker._ch.deliveries = list(deliveries)
    return broker


def test_rabbitmq_connect_failure_propagates(pika_module):
    def refuse(params):
        raise ConnectionError("refused")

    pika_module.BlockingConnection = refuse
    with pytest.raises(ConnectionError):
        brokers.RabbitMQBroker("rabbit.infra", "jobs")


def test_rabbitmq_insecure_tls_disables_verification(pika_module):
    import ssl

    broker = brokers.RabbitMQBroker(
        "rabbit.infra", "jobs", tls=TLSConfig(enabled=True, insecure_skip_verify=True)
    )
    context = broker._conn.params["ssl_options"]
    assert context.check_hostname is False
    assert context.verify_mode == ssl.CERT_NONE


def test_rabbitmq_empty_queue_polls_none(pika_module):
    assert _step(_rabbit_broker(), 200) is False


def test_rabbitmq_success_acks_the_delivery_once(pika_module):
    broker = _rabbit_broker((7, b'{"n": 1}'))
    _step(broker, 200)
    broker.ack(Message(id="7"))  # no longer in flight
    assert broker._ch.calls == [("ack", 7)]


def test_rabbitmq_failure_nacks_with_requeue(pika_module):
    broker = _rabbit_broker((7, b'{"n": 1}'))
    _step(broker, 500)
    broker.nack(Message(id="7"))  # no longer in flight
    assert broker._ch.calls == [("nack", 7, True)]


def test_rabbitmq_exhausted_failure_publishes_then_acks(pika_module):
    broker = _rabbit_broker((7, b'{"n": 1}'))
    _step(broker, 500, max_attempts=1)
    assert broker._ch.calls == [("publish", "jobs.dead", '{"n": 1}'), ("ack", 7)]


def test_rabbitmq_failed_dead_letter_publish_leaves_the_delivery_unacked(pika_module):
    broker = _rabbit_broker((7, b'{"n": 1}'))
    msg = broker.poll()

    def lose_connection(**kwargs):
        raise ConnectionError("lost")

    broker._ch.basic_publish = lose_connection
    with pytest.raises(ConnectionError):
        broker.dead_letter(msg)
    assert broker._ch.calls == []
    assert broker._inflight == {"7": 7}


# ---- NATS -------------------------------------------------------------------


class FakeNatsMsg:
    def __init__(self, data=b'{"n": 1}', error=None):
        self.data = data
        self.error = error
        self.calls = []

    async def _record(self, name):
        if self.error:
            raise self.error
        self.calls.append(name)

    async def ack(self):
        await self._record("ack")

    async def nak(self):
        await self._record("nak")

    async def term(self):
        await self._record("term")


class FakeSubscription:
    def __init__(self):
        self.messages = []
        self.error = None

    async def fetch(self, batch, timeout):
        if self.error:
            raise self.error
        return [self.messages.pop(0)] if self.messages else []


class FakeJetStream:
    def __init__(self):
        self.subscription = FakeSubscription()
        self.subscribed = None
        self.published = []
        self.publish_error = None

    async def pull_subscribe(self, subject, durable):
        self.subscribed = (subject, durable)
        return self.subscription

    async def publish(self, subject, data):
        if self.publish_error:
            raise self.publish_error
        self.published.append((subject, data))


class FakeNatsClient:
    def __init__(self):
        self.js = FakeJetStream()
        self.closed = 0
        self.close_error = None

    def jetstream(self):
        return self.js

    async def close(self):
        self.closed += 1
        if self.close_error:
            raise self.close_error


@pytest.fixture
def nats_module(monkeypatch):
    module = types.ModuleType("nats")
    module.client = FakeNatsClient()

    async def connect(**kwargs):
        module.kwargs = kwargs
        return module.client

    module.connect = connect
    monkeypatch.setitem(sys.modules, "nats", module)
    return module


@pytest.fixture
def nats_broker(nats_module):
    broker = brokers.NatsBroker("nats.infra:4222", "jobs")
    yield broker
    broker.close()


def _deliver(broker, msg):
    broker._sub.messages.append(msg)
    return msg


def test_nats_connect_failure_propagates(nats_module):
    async def refuse(**kwargs):
        raise ConnectionError("refused")

    nats_module.connect = refuse
    with pytest.raises(ConnectionError):
        brokers.NatsBroker("nats.infra:4222", "jobs")


def test_nats_subscribes_with_a_durable_consumer(nats_module, nats_broker):
    assert nats_module.client.js.subscribed == ("jobs", "jobs-workers")


def test_nats_insecure_tls_disables_verification(nats_module):
    import ssl

    broker = brokers.NatsBroker(
        "nats.infra:4222", "jobs", tls=TLSConfig(enabled=True, insecure_skip_verify=True)
    )
    broker.close()
    context = nats_module.kwargs["tls"]
    assert context.check_hostname is False
    assert context.verify_mode == ssl.CERT_NONE


def test_nats_empty_queue_polls_none(nats_broker):
    assert _step(nats_broker, 200) is False


def test_nats_poll_error_is_logged_and_the_next_poll_works(nats_broker, caplog):
    nats_broker._sub.error = ConnectionError("lost")
    assert nats_broker.poll() is None
    assert "NatsBroker: poll failed" in caplog.text

    nats_broker._sub.error = None
    _deliver(nats_broker, FakeNatsMsg())
    assert nats_broker.poll().body == {"n": 1}


@pytest.mark.parametrize("status, expected", [(200, "ack"), (500, "nak")])
def test_nats_handler_result_settles_the_message(nats_broker, status, expected):
    raw = _deliver(nats_broker, FakeNatsMsg())
    _step(nats_broker, status)
    assert raw.calls == [expected]
    assert nats_broker._inflight == {}


def test_nats_nack_without_requeue_terminates(nats_broker):
    raw = _deliver(nats_broker, FakeNatsMsg())
    nats_broker.nack(nats_broker.poll(), requeue=False)
    assert raw.calls == ["term"]


def test_nats_settling_an_unknown_message_does_nothing(nats_broker):
    nats_broker.ack(Message(id="404"))
    nats_broker.nack(Message(id="404"))
    assert nats_broker._inflight == {}


@pytest.mark.parametrize("status, what", [(200, "ack"), (500, "nack")])
def test_nats_settle_error_is_logged_not_raised(nats_broker, caplog, status, what):
    _deliver(nats_broker, FakeNatsMsg(error=ConnectionError("lost")))
    assert _step(nats_broker, status) is True
    assert f"NatsBroker: {what} failed" in caplog.text


def test_nats_exhausted_failure_publishes_then_acks(nats_module, nats_broker):
    raw = _deliver(nats_broker, FakeNatsMsg())
    _step(nats_broker, 500, max_attempts=1)
    assert nats_module.client.js.published == [("jobs.dead", b'{"n": 1}')]
    assert raw.calls == ["ack"]


def test_nats_failed_dead_letter_publish_is_logged_and_still_acks(
    nats_module, nats_broker, caplog
):
    # Pins today's behaviour: the message is acked although the dead-letter
    # publish failed, so it is lost.
    nats_module.client.js.publish_error = ConnectionError("lost")
    raw = _deliver(nats_broker, FakeNatsMsg())
    _step(nats_broker, 500, max_attempts=1)
    assert "NatsBroker: dead_letter publish failed" in caplog.text
    assert raw.calls == ["ack"]


def test_nats_clean_close_closes_connection_and_loop(nats_module):
    broker = brokers.NatsBroker("nats.infra:4222", "jobs")
    broker.close()
    broker.close()
    assert nats_module.client.closed == 1
    assert broker._loop.is_closed()


def test_nats_close_error_is_logged_and_the_loop_still_closes(nats_module, caplog):
    broker = brokers.NatsBroker("nats.infra:4222", "jobs")
    nats_module.client.close_error = ConnectionError("lost")
    broker.close()
    assert "NatsBroker: close failed" in caplog.text
    assert broker._loop.is_closed()
