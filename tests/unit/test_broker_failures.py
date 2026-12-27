# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# __creation__ = 2026-12-05
# __author__ = "jndjama (Joy Ndjama)"
# __copyright__ = "Copyright 2026 ALTIKVA."
# __licence__ = "Apache-2.0 (https://www.apache.org/licenses/LICENSE-2.0)"
# -#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#-#
# Description: Unit tests for the broker adapters' failure paths: connect
#              errors, ack and nack after the handler, the retry count across
#              redeliveries, reconnection after a dropped connection, and close.

import asyncio
import json
import sys
import types

import pytest

from elpio.dispatcher import brokers
from elpio.dispatcher.brokers import Backoff, TLSConfig
from elpio.dispatcher.core import Dispatcher, Message


def _step(broker, status, **kwargs):
    """Run one dispatch cycle with a handler that answers ``status``."""
    dispatcher = Dispatcher(broker, "http://handler", poster=lambda url, body: status, **kwargs)
    return dispatcher.step()


def _errors(tree):
    """Exception classes mirroring a client library's, from ``name -> parent``."""
    classes = {}
    for name, parent in tree.items():
        classes[name] = type(name, (classes[parent] if parent else Exception,), {})
    return types.SimpleNamespace(**classes)


# ---- Redis ------------------------------------------------------------------

REDIS_ERRORS = _errors(
    {
        "RedisError": None,
        "ConnectionError": "RedisError",
        "TimeoutError": "RedisError",
        "AuthenticationError": "ConnectionError",
        "AuthorizationError": "ConnectionError",
        "BusyLoadingError": "ConnectionError",
        "ResponseError": "RedisError",
        "ReadOnlyError": "ResponseError",
        "OutOfMemoryError": "ResponseError",
        "NoPermissionError": "ResponseError",
        "ClusterDownError": "ResponseError",
        "MasterDownError": "ClusterDownError",
        "TryAgainError": "ResponseError",
    }
)


class FakePool:
    def __init__(self):
        self.disconnects = 0

    def disconnect(self):
        self.disconnects += 1


class FakeRedis:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.lists = {}
        self.failures = []  # raised by the next calls, one each
        self.closed = 0
        self.connection_pool = FakePool()

    def _maybe_fail(self):
        if self.failures:
            raise self.failures.pop(0)

    def close(self):
        self.closed += 1
        self._maybe_fail()

    def lpop(self, key):
        self._maybe_fail()
        items = self.lists.get(key)
        return items.pop(0) if items else None

    def rpush(self, key, value):
        self._maybe_fail()
        self.lists.setdefault(key, []).append(value)


@pytest.fixture
def redis_module(monkeypatch):
    module = types.ModuleType("redis")
    module.Redis = FakeRedis
    module.exceptions = REDIS_ERRORS
    monkeypatch.setitem(sys.modules, "redis", module)
    return module


def _redis_broker(*bodies, **kwargs):
    broker = brokers.RedisBroker("redis.infra", "jobs", **kwargs)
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


def test_redis_failure_requeues_the_body_with_its_retry_count(redis_module):
    broker = _redis_broker('{"n": 1}')
    _step(broker, 500)
    again = broker.poll()
    assert (again.body, again.attempts) == ({"n": 1}, 1)


def test_redis_requeue_without_a_failure_keeps_the_raw_body(redis_module):
    broker = _redis_broker('{"n": 1}')
    broker.nack(broker.poll())
    assert broker._client.lists == {"jobs": ['{"n": 1}']}


@pytest.mark.parametrize(
    "body",
    [
        {"attempts": 2, "body": {"n": 1}},
        {"elpio-envelope": {"attempts": 2}},
        "elpio-envelope:v1:{}",
        [1, 2],
    ],
)
def test_redis_producer_body_is_never_read_as_an_envelope(redis_module, body):
    msg = _redis_broker(json.dumps(body)).poll()
    assert (msg.body, msg.attempts) == (body, 0)


def test_redis_reads_an_envelope_returned_as_bytes(redis_module):
    broker = _redis_broker('{"n": 1}')
    _step(broker, 500)
    items = broker._client.lists["jobs"]
    items[0] = items[0].encode() if isinstance(items[0], str) else items[0]
    assert broker.poll().attempts == 1


def test_redis_exhausted_failure_goes_to_the_dead_letter_list(redis_module):
    broker = _redis_broker('{"n": 1}')
    _step(broker, 500, max_attempts=1)
    assert broker._client.lists == {"jobs": [], "jobs:dead": ['{"n": 1}']}


def test_redis_nack_without_requeue_drops_the_message(redis_module):
    broker = _redis_broker('{"n": 1}')
    broker.nack(broker.poll(), requeue=False)
    assert broker._client.lists == {"jobs": []}


_REDIS_PUSHES = [("nack", "jobs"), ("dead_letter", "jobs:dead")]


@pytest.mark.parametrize("method, key", _REDIS_PUSHES)
@pytest.mark.parametrize(
    "error, text",
    [
        ("ReadOnlyError", "You can't write against a read only replica."),
        ("OutOfMemoryError", "command not allowed when used memory > 'maxmemory'."),
        ("BusyLoadingError", "Redis is loading the dataset in memory"),
        ("ClusterDownError", "The cluster is down"),
        ("MasterDownError", "Link with MASTER is down"),
        ("TryAgainError", "Multiple keys request during rehashing of slot"),
        # redis 5 has no dedicated class for these on a standalone client.
        ("ResponseError", "CLUSTERDOWN The cluster is down"),
        ("ResponseError", "MASTERDOWN Link with MASTER is down"),
        ("ResponseError", "TRYAGAIN Multiple keys request during rehashing of slot"),
    ],
)
def test_redis_push_is_retried_on_a_temporary_error(redis_module, method, key, error, text):
    delays = []
    broker = _redis_broker('{"n": 1}', backoff=Backoff(attempts=2, sleep=delays.append))
    msg = broker.poll()
    # More failures than ``attempts``: a held message is never given up on.
    broker._client.failures = [getattr(REDIS_ERRORS, error)(text) for _ in range(3)]
    getattr(broker, method)(msg)
    assert broker._client.lists[key] == ['{"n": 1}']
    assert delays == [0.5, 1.0, 1.0, 1.0]  # 0.5s, 1s, then 2s slept a second at a time
    assert broker._client.connection_pool.disconnects == (3 if error == "ReadOnlyError" else 0)


@pytest.mark.parametrize("method, key", _REDIS_PUSHES)
@pytest.mark.parametrize(
    "error, text",
    [
        ("ResponseError", "WRONGTYPE Operation against a key holding the wrong kind of value"),
        ("NoPermissionError", "this user has no permissions to run the 'rpush' command"),
        ("AuthenticationError", "invalid username-password pair"),
    ],
)
def test_redis_push_surfaces_a_permanent_error_and_logs_the_message(
    redis_module, caplog, method, key, error, text
):
    delays = []
    broker = _redis_broker('{"n": 1}', backoff=Backoff(sleep=delays.append))
    msg = broker.poll()
    broker._client.failures = [getattr(REDIS_ERRORS, error)(text)]
    with pytest.raises(getattr(REDIS_ERRORS, error)):
        getattr(broker, method)(msg)
    assert delays == []
    [record] = [r for r in caplog.records if r.levelname == "ERROR"]
    assert f"RPUSH to '{key}' to recover: " + '{"n": 1}' in record.getMessage()


def test_redis_poll_does_not_retry_a_server_error(redis_module):
    broker = _redis_broker('{"n": 1}')
    broker._client.failures = [REDIS_ERRORS.ReadOnlyError("read only replica")]
    with pytest.raises(REDIS_ERRORS.ReadOnlyError):
        broker.poll()
    assert broker._client.lists == {"jobs": ['{"n": 1}']}


@pytest.mark.parametrize(
    "reply, temporary",
    [
        ("READONLY You can't write against a read only replica.", True),
        ("OOM command not allowed when used memory > 'maxmemory'.", True),
        ("CLUSTERDOWN The cluster is down", True),
        ("MASTERDOWN Link with MASTER is down", True),
        ("TRYAGAIN Multiple keys request during rehashing of slot", True),
        ("WRONGTYPE Operation against a key holding the wrong kind of value", False),
        ("NOPERM this user has no permissions", False),
    ],
)
def test_redis_classifies_the_installed_client_errors(reply, temporary):
    base = pytest.importorskip("redis._parsers.base")
    broker = brokers.RedisBroker("redis.infra", "jobs")  # connects on first command only
    assert broker._is_temporary(base.BaseParser.parse_error(reply)) is temporary


# ---- RabbitMQ ---------------------------------------------------------------


def _properties(
    headers=None, user_id=None, content_type=None, delivery_mode=None, expiration=None
):
    return types.SimpleNamespace(
        headers=headers,
        user_id=user_id,
        content_type=content_type,
        delivery_mode=delivery_mode,
        expiration=expiration,
    )


def _connection_closed_init(self, reply_code, reply_text):
    self.reply_code = reply_code
    Exception.__init__(self, reply_code, reply_text)


PIKA_ERRORS = _errors(
    {
        "AMQPError": None,
        "AMQPConnectionError": "AMQPError",
        "StreamLostError": "AMQPConnectionError",
        "AuthenticationError": "AMQPConnectionError",
        "ProbableAuthenticationError": "AMQPConnectionError",
        "ProbableAccessDeniedError": "AMQPConnectionError",
        "IncompatibleProtocolError": "AMQPConnectionError",
        "ConnectionClosedByBroker": "AMQPConnectionError",
        "AMQPChannelError": "AMQPError",
        "ChannelWrongStateError": "AMQPChannelError",
        "UnroutableError": "AMQPChannelError",
        "NackError": "AMQPChannelError",
    }
)
PIKA_ERRORS.ConnectionClosedByBroker.__init__ = _connection_closed_init


class FakeChannel:
    """The ``jobs`` queue plus a record of every call made on the channel."""

    def __init__(self):
        self.deliveries = []  # (tag, body) or (tag, body, properties)
        self.unacked = {}
        self.calls = []
        self.publishes = []  # (routing_key, body, properties, mandatory)
        self.confirms = False
        self._tag = 100
        self.failures = {}  # method name -> raised by its next call
        self.connection = None

    def _maybe_fail(self, method):
        error = self.failures.pop(method, None)
        if error is not None:
            if isinstance(error, PIKA_ERRORS.AMQPConnectionError):
                self.connection.is_open = False
            raise error

    def redeliveries(self):
        """What the broker holds once this channel is gone, tags starting over."""
        held = list(self.unacked.values())
        held += [(body, rest[0] if rest else _properties()) for _, body, *rest in self.deliveries]
        return [(tag, body, props) for tag, (body, props) in enumerate(held, start=1)]

    def queue_declare(self, queue, durable):
        pass

    def confirm_delivery(self):
        self.confirms = True

    def _enqueue(self, body, properties):
        self._tag += 1
        self.deliveries.append((self._tag, body, properties))

    def basic_get(self, queue, auto_ack):
        self._maybe_fail("basic_get")
        if not self.deliveries:
            return None, None, None
        tag, body, *rest = self.deliveries.pop(0)
        properties = rest[0] if rest else _properties()
        self.unacked[tag] = (body, properties)
        return types.SimpleNamespace(delivery_tag=tag), properties, body

    def basic_ack(self, tag):
        self._maybe_fail("basic_ack")
        self.calls.append(("ack", tag))
        self.unacked.pop(tag, None)

    def basic_nack(self, tag, requeue):
        self.calls.append(("nack", tag, requeue))
        delivery = self.unacked.pop(tag, None)
        if requeue and delivery:
            self._enqueue(*delivery)

    def basic_publish(self, exchange, routing_key, body, properties=None, mandatory=False):
        self._maybe_fail("basic_publish")
        self.calls.append(("publish", routing_key, body))
        self.publishes.append((routing_key, body, properties, mandatory))
        if routing_key == "jobs":
            self._enqueue(body, properties)


class FakeConnection:
    def __init__(self, params):
        self.params = params
        self._channel = FakeChannel()
        self._channel.connection = self
        self.is_open = True
        self.closed = 0
        self.close_error = None

    def channel(self):
        return self._channel

    def close(self):
        self.closed += 1
        if self.close_error:
            raise self.close_error
        self.is_open = False


@pytest.fixture
def pika_module(monkeypatch):
    module = types.ModuleType("pika")
    module.ConnectionParameters = lambda **kwargs: kwargs
    module.exceptions = PIKA_ERRORS
    module.connections = []
    module.refusals = []  # raised by the next connection attempts, one each

    def connect(params):
        if module.refusals:
            raise module.refusals.pop(0)
        conn = FakeConnection(params)
        if module.connections:
            conn._channel.deliveries = module.connections[-1]._channel.redeliveries()
        module.connections.append(conn)
        return conn

    module.BlockingConnection = connect
    module.SSLOptions = lambda context, server_hostname: context
    monkeypatch.setitem(sys.modules, "pika", module)
    return module


def _rabbit_broker(*deliveries, **kwargs):
    broker = brokers.RabbitMQBroker("rabbit.infra", "jobs", **kwargs)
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


def test_rabbitmq_failure_republishes_then_acks(pika_module):
    broker = _rabbit_broker((7, b'{"n": 1}'))
    _step(broker, 500)
    broker.nack(Message(id="7"))  # no longer in flight
    assert broker._ch.calls == [("publish", "jobs", b'{"n": 1}'), ("ack", 7)]


def test_rabbitmq_republish_is_confirmed_and_must_be_routable(pika_module):
    broker = _rabbit_broker((7, b'{"n": 1}'))
    _step(broker, 500)
    assert broker._ch.confirms is True
    assert broker._ch.publishes[0][3] is True


def test_rabbitmq_republish_keeps_the_producer_properties(pika_module):
    original = _properties(
        headers={"trace": "abc", "CC": ["audit"]},
        user_id="producer",
        content_type="application/json",
    )
    broker = _rabbit_broker((7, b'{"n": 1}', original))
    _step(broker, 500)
    sent = broker._ch.publishes[0][2]
    # CC would copy each retry to other queues; a foreign user_id is refused.
    assert sent.headers == {"trace": "abc", "x-elpio-attempts": 1}
    assert sent.user_id is None
    assert sent.content_type == "application/json"
    assert original.headers == {"trace": "abc", "CC": ["audit"]}


def test_rabbitmq_nack_without_requeue_rejects_the_delivery(pika_module):
    broker = _rabbit_broker((7, b'{"n": 1}'))
    broker.nack(broker.poll(), requeue=False)
    assert broker._ch.calls == [("nack", 7, False)]


def test_rabbitmq_failed_republish_leaves_the_delivery_unacked(pika_module):
    broker = _rabbit_broker((7, b'{"n": 1}'))
    broker._ch.failures["basic_publish"] = PIKA_ERRORS.AMQPChannelError("unroutable")
    with pytest.raises(PIKA_ERRORS.AMQPChannelError):
        _step(broker, 500)
    assert broker._ch.calls == []
    assert list(broker._inflight) == ["1-7"]


def test_rabbitmq_exhausted_failure_publishes_then_acks(pika_module):
    broker = _rabbit_broker((7, b'{"n": 1}'))
    _step(broker, 500, max_attempts=1)
    assert broker._ch.calls == [("publish", "jobs.dead", b'{"n": 1}'), ("ack", 7)]


def test_rabbitmq_dead_letter_is_persistent_and_must_be_routable(pika_module):
    broker = _rabbit_broker((7, b'{"n": 1}'))
    _step(broker, 500, max_attempts=1)
    _, _, properties, mandatory = broker._ch.publishes[0]
    assert broker._ch.confirms is True
    assert properties.delivery_mode == 2
    assert mandatory is True


def test_rabbitmq_dead_letter_keeps_the_producer_properties(pika_module):
    headers = {"trace": "abc", "CC": ["audit"], "x-elpio-attempts": 2}
    original = _properties(
        headers=dict(headers),
        user_id="producer",
        content_type="application/json",
        delivery_mode=1,
        expiration="60000",
    )
    broker = _rabbit_broker((7, b'{"n": 1}', original))
    _step(broker, 500, max_attempts=1)
    sent = broker._ch.publishes[0][2]
    assert sent.headers == {"trace": "abc"}
    assert sent.user_id is None
    assert sent.expiration is None
    assert sent.content_type == "application/json"
    assert sent.delivery_mode == 2
    assert original.headers == headers
    assert original.delivery_mode == 1


@pytest.mark.parametrize("error", ["UnroutableError", "NackError"])
def test_rabbitmq_failed_dead_letter_publish_leaves_the_delivery_unacked(pika_module, error):
    slept = []
    broker = _rabbit_broker((7, b'{"n": 1}'), backoff=_backoff(slept))
    msg = broker.poll()
    broker._ch.failures["basic_publish"] = getattr(PIKA_ERRORS, error)(error)
    with pytest.raises(getattr(PIKA_ERRORS, error)):
        broker.dead_letter(msg)
    assert broker._ch.calls == []
    assert list(broker._inflight) == [msg.id]
    # Not a lost connection: no wait and no second connection.
    assert slept == []
    assert len(pika_module.connections) == 1


# ---- NATS -------------------------------------------------------------------


NATS_ERRORS = _errors(
    {
        "Error": None,
        "ConnectionClosedError": "Error",
        "NoServersError": "Error",
        "StaleConnectionError": "Error",
        "AuthorizationError": "Error",
    }
)


class FakeNatsMsg:
    def __init__(self, data=b'{"n": 1}', error=None, num_delivered=1):
        self.data = data
        self.error = error
        self.calls = []
        self.nak_delays = []
        self.num_delivered = num_delivered
        self.queue = None

    @property
    def metadata(self):
        return types.SimpleNamespace(num_delivered=self.num_delivered)

    async def _record(self, name):
        if self.error:
            raise self.error
        self.calls.append(name)

    async def ack(self):
        await self._record("ack")

    async def nak(self, delay=None):
        await self._record("nak")
        self.nak_delays.append(delay)
        if self.queue is not None:
            self.num_delivered += 1
            self.queue.append(self)

    async def term(self):
        await self._record("term")


class FakeSubscription:
    def __init__(self):
        self.messages = []
        self.error = None

    async def fetch(self, batch, timeout):
        if self.error:
            raise self.error
        if not self.messages:
            return []
        msg = self.messages.pop(0)
        msg.queue = self.messages
        return [msg]


class FakeJetStream:
    def __init__(self):
        self.subscription = FakeSubscription()
        self.subscribed = None
        self.published = []
        self.publish_error = None
        self.on_publish = None

    async def pull_subscribe(self, subject, durable):
        self.subscribed = (subject, durable)
        return self.subscription

    async def publish(self, subject, data):
        if self.on_publish:
            self.on_publish()
        if self.publish_error:
            raise self.publish_error
        self.published.append((subject, data))


class FakeNatsClient:
    def __init__(self):
        self.js = FakeJetStream()
        self.closed = 0
        self.close_error = None
        self.is_closed = False

    def jetstream(self):
        return self.js

    async def close(self):
        self.closed += 1
        if self.close_error:
            raise self.close_error
        self.is_closed = True


@pytest.fixture
def nats_module(monkeypatch):
    module = types.ModuleType("nats")
    module.client = FakeNatsClient()
    module.errors = NATS_ERRORS
    module.connects = 0
    module.refusals = []  # raised by the next connection attempts, one each

    async def connect(**kwargs):
        module.kwargs = kwargs
        module.connects += 1
        if module.refusals:
            raise module.refusals.pop(0)
        if module.client.is_closed:
            module.client = FakeNatsClient()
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


def test_nats_gives_up_at_startup_when_the_server_keeps_refusing(nats_module, monkeypatch):
    monkeypatch.setattr(brokers, "_NATS_START_TIMEOUT_SECONDS", 0.01)

    async def keep_trying(**kwargs):
        await asyncio.sleep(60)

    nats_module.connect = keep_trying
    with pytest.raises(ConnectionError, match="credentials"):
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


def test_nats_failed_dead_letter_publish_naks_with_a_delay(nats_module, nats_broker, caplog):
    nats_module.client.js.publish_error = ConnectionError("lost")
    raw = _deliver(nats_broker, FakeNatsMsg())
    _step(nats_broker, 500, max_attempts=1)
    assert raw.calls == ["nak"]
    assert raw.nak_delays == [brokers._NATS_DEAD_LETTER_RETRY_SECONDS]
    assert nats_broker._inflight == {}
    assert "dead_letter publish to 'jobs.dead' failed" in caplog.text
    assert "stream must cover that subject" in caplog.text


def test_nats_redelivery_goes_to_the_dead_letter_subject_again(nats_module, nats_broker):
    js = nats_module.client.js
    js.publish_error = ConnectionError("lost")
    raw = _deliver(nats_broker, FakeNatsMsg())
    _step(nats_broker, 500, max_attempts=3)
    _step(nats_broker, 500, max_attempts=3)
    _step(nats_broker, 500, max_attempts=3)
    assert js.published == []

    js.publish_error = None
    _step(nats_broker, 500, max_attempts=3)
    assert js.published == [("jobs.dead", b'{"n": 1}')]
    assert raw.calls == ["nak", "nak", "nak", "ack"]
    assert nats_broker._sub.messages == []


def test_nats_failed_dead_letter_nak_is_logged_not_raised(nats_module, nats_broker, caplog):
    nats_module.client.js.publish_error = ConnectionError("lost")
    _deliver(nats_broker, FakeNatsMsg(error=ConnectionError("lost")))
    assert _step(nats_broker, 500, max_attempts=1) is True
    assert "NatsBroker: dead_letter nak failed" in caplog.text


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


# ---- Retries across redeliveries, every adapter ------------------------------


@pytest.fixture(params=["redis", "rabbitmq", "nats"])
def adapter(request):
    """A broker holding one message, with readers for both of its queues."""
    if request.param == "redis":
        request.getfixturevalue("redis_module")
        broker = _redis_broker('{"n": 1}')
        lists = broker._client.lists
        yield broker, lambda: lists.get("jobs", []), lambda: lists.get("jobs:dead", [])
    elif request.param == "rabbitmq":
        request.getfixturevalue("pika_module")
        broker = _rabbit_broker((7, b'{"n": 1}'))
        channel = broker._ch
        yield (
            broker,
            lambda: channel.deliveries,
            lambda: [body for key, body, _, _ in channel.publishes if key == "jobs.dead"],
        )
    else:
        module = request.getfixturevalue("nats_module")
        broker = request.getfixturevalue("nats_broker")
        _deliver(broker, FakeNatsMsg())
        published = module.client.js.published
        yield broker, lambda: broker._sub.messages, lambda: [data for _, data in published]


def _drain(broker, statuses, max_attempts):
    """Dispatch for ten steps, the handler answering ``statuses`` then its last one."""
    bodies = []

    def poster(url, body):
        bodies.append(body)
        return statuses[min(len(bodies), len(statuses)) - 1]

    dispatcher = Dispatcher(broker, "http://handler", poster=poster, max_attempts=max_attempts)
    for _ in range(10):
        dispatcher.step()
    return bodies


@pytest.mark.parametrize("max_attempts", [1, 3])
def test_failing_message_is_dead_lettered_after_max_attempts(adapter, max_attempts):
    broker, pending, dead = adapter
    assert _drain(broker, [500], max_attempts) == [{"n": 1}] * max_attempts
    assert list(pending()) == []
    assert [json.loads(body) for body in dead()] == [{"n": 1}]


def test_success_after_one_failure_is_not_dead_lettered(adapter):
    broker, pending, dead = adapter
    assert _drain(broker, [500, 200], 3) == [{"n": 1}] * 2
    assert list(pending()) == []
    assert list(dead()) == []


@pytest.mark.parametrize("num_delivered, attempts", [(1, 0), (2, 1), (3, 2)])
def test_nats_attempts_count_the_earlier_deliveries(nats_broker, num_delivered, attempts):
    _deliver(nats_broker, FakeNatsMsg(num_delivered=num_delivered))
    assert nats_broker.poll().attempts == attempts


# ---- Reconnection after a dropped connection ---------------------------------


def _backoff(slept, **kwargs):
    """A backoff that records its sleeps instead of sleeping."""
    return Backoff(sleep=slept.append, **kwargs)


def test_backoff_doubles_up_to_its_cap():
    backoff = Backoff(first=0.5, cap=3.0)
    assert [backoff.delay(n) for n in range(1, 6)] == [0.5, 1.0, 2.0, 3.0, 3.0]
    assert backoff.delay(100_000) == 3.0


def test_redis_poll_retries_after_a_drop(redis_module, caplog):
    slept = []
    broker = _redis_broker('{"n": 1}', backoff=_backoff(slept))
    broker._client.failures = [REDIS_ERRORS.ConnectionError("lost")]
    assert broker.poll().body == {"n": 1}
    assert slept == [0.5]
    assert "RedisBroker: poll lost the connection" in caplog.text


@pytest.mark.parametrize("error", ["ConnectionError", "TimeoutError"])
@pytest.mark.parametrize("max_attempts, queue", [(3, "jobs"), (1, "jobs:dead")])
def test_redis_retries_a_nack_or_dead_letter_after_a_drop(
    redis_module, error, max_attempts, queue
):
    broker = _redis_broker('{"n": 1}', backoff=_backoff([]))
    msg = broker.poll()
    broker._client.failures = [getattr(REDIS_ERRORS, error)("lost")]
    if max_attempts == 1:
        broker.dead_letter(msg)
    else:
        broker.nack(msg)
    assert len(broker._client.lists[queue]) == 1


@pytest.mark.parametrize("call", ["nack", "dead_letter"])
def test_redis_never_gives_up_a_message_it_holds(redis_module, call):
    slept = []
    broker = _redis_broker('{"n": 1}', backoff=_backoff(slept, attempts=2, cap=1.0))
    msg = broker.poll()
    broker._client.failures = [REDIS_ERRORS.ConnectionError("lost")] * 5
    broker.stop()
    getattr(broker, call)(msg)
    queue = "jobs" if call == "nack" else "jobs:dead"
    assert len(broker._client.lists[queue]) == 1
    assert slept == [0.5, 1.0, 1.0, 1.0, 1.0]


def test_redis_poll_gives_up_after_its_attempts(redis_module, caplog):
    slept = []
    broker = _redis_broker(backoff=_backoff(slept, attempts=3))
    broker._client.failures = [REDIS_ERRORS.ConnectionError("lost")] * 3
    with pytest.raises(REDIS_ERRORS.ConnectionError):
        broker.poll()
    assert slept == [0.5, 1.0]
    assert "gave up after 3 attempts" in caplog.text


def test_a_shutdown_cuts_a_long_backoff_short(redis_module):
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        broker.stop()

    broker = _redis_broker(backoff=Backoff(first=30.0, sleep=sleep))
    broker._client.failures = [REDIS_ERRORS.ConnectionError("lost")] * 2
    assert broker.poll() is None
    assert slept == [1.0]


@pytest.mark.parametrize(
    "error", ["AuthenticationError", "AuthorizationError", "ResponseError"]
)
def test_redis_errors_a_retry_cannot_fix_surface(redis_module, error):
    slept = []
    broker = _redis_broker(backoff=_backoff(slept))
    broker._client.failures = [getattr(REDIS_ERRORS, error)("no")]
    with pytest.raises(getattr(REDIS_ERRORS, error)):
        broker.poll()
    assert slept == []


def test_a_bad_certificate_surfaces_even_wrapped_as_a_connection_error(redis_module):
    import ssl

    slept = []
    broker = _redis_broker(backoff=_backoff(slept))

    def refuse(key):
        try:
            raise ssl.SSLCertVerificationError("self signed certificate")
        except ssl.SSLError:
            raise REDIS_ERRORS.ConnectionError("error connecting")

    broker._client.lpop = refuse
    with pytest.raises(REDIS_ERRORS.ConnectionError):
        broker.poll()
    assert slept == []


def test_redis_close_can_be_repeated_and_does_not_raise(redis_module, caplog):
    broker = _redis_broker()
    broker.close()
    broker._client.failures = [REDIS_ERRORS.ConnectionError("lost")]
    broker.close()
    assert broker._client.closed == 2
    assert "RedisBroker: close failed" in caplog.text


def _lost():
    return PIKA_ERRORS.StreamLostError("lost")


def test_rabbitmq_poll_reconnects_after_a_drop(pika_module):
    slept = []
    broker = _rabbit_broker((7, b'{"n": 1}'), backoff=_backoff(slept))
    broker._ch.failures["basic_get"] = _lost()
    assert broker.poll().body == {"n": 1}
    assert len(pika_module.connections) == 2
    assert broker._ch.confirms is True
    assert slept == [0.5]


@pytest.mark.parametrize(
    "status, max_attempts, method",
    [
        (200, 3, "basic_ack"),
        (500, 3, "basic_publish"),
        (500, 3, "basic_ack"),
        (500, 1, "basic_publish"),
        (500, 1, "basic_ack"),
    ],
)
def test_rabbitmq_never_settles_an_old_tag_on_the_new_channel(
    pika_module, status, max_attempts, method
):
    broker = _rabbit_broker((7, b'{"n": 1}'), backoff=_backoff([]))
    broker._ch.failures[method] = _lost()
    _step(broker, status, max_attempts=max_attempts)
    assert len(pika_module.connections) == 2
    assert broker._ch.calls == []
    assert broker._inflight == {}
    # The broker redelivers what was never acked.
    assert broker.poll().body == {"n": 1}


def test_rabbitmq_message_ids_do_not_repeat_across_connections(pika_module):
    broker = _rabbit_broker((1, b'{"n": 1}'), backoff=_backoff([]))
    before = broker.poll()
    broker._ch.failures["basic_get"] = _lost()
    after = broker.poll()
    broker.ack(before)
    assert before.id != after.id
    assert broker._ch.calls == []


def test_rabbitmq_reconnect_backs_off_until_the_broker_is_back(pika_module):
    slept = []
    broker = _rabbit_broker((7, b'{"n": 1}'), backoff=_backoff(slept))
    broker._ch.failures["basic_get"] = _lost()
    pika_module.refusals = [
        PIKA_ERRORS.AMQPConnectionError("refused"),
        PIKA_ERRORS.ConnectionClosedByBroker(320, "CONNECTION_FORCED"),
    ]
    assert broker.poll().body == {"n": 1}
    assert slept == [0.5, 1.0, 1.0, 1.0]  # 0.5, 1 and 2 seconds, in steps of at most 1


@pytest.mark.parametrize(
    "error",
    [
        PIKA_ERRORS.AuthenticationError("no"),
        PIKA_ERRORS.ProbableAuthenticationError("no"),
        PIKA_ERRORS.ProbableAccessDeniedError("no"),
        PIKA_ERRORS.ConnectionClosedByBroker(403, "ACCESS_REFUSED"),
        PIKA_ERRORS.ConnectionClosedByBroker(530, "NOT_ALLOWED"),
    ],
)
def test_rabbitmq_refusals_surface_on_reconnect(pika_module, error):
    broker = _rabbit_broker(backoff=_backoff([]))
    broker._ch.failures["basic_get"] = _lost()
    pika_module.refusals = [error]
    with pytest.raises(type(error)):
        broker.poll()


def test_rabbitmq_closed_channel_on_a_live_connection_surfaces(pika_module):
    broker = _rabbit_broker(backoff=_backoff([]))
    broker._ch.failures["basic_get"] = PIKA_ERRORS.ChannelWrongStateError("closed")
    with pytest.raises(PIKA_ERRORS.ChannelWrongStateError):
        broker.poll()
    assert len(pika_module.connections) == 1


def test_rabbitmq_close_can_be_repeated(pika_module):
    broker = _rabbit_broker()
    broker.close()
    broker.close()
    assert broker._conn.closed == 1


def test_rabbitmq_close_error_is_logged_not_raised(pika_module, caplog):
    broker = _rabbit_broker()
    broker._conn.close_error = PIKA_ERRORS.StreamLostError("lost")
    broker.close()
    assert "RabbitMQBroker: close failed" in caplog.text


@pytest.fixture
def reconnecting_nats(nats_module):
    slept = []
    broker = brokers.NatsBroker("nats.infra:4222", "jobs", backoff=_backoff(slept, attempts=3))
    yield nats_module, broker, slept
    broker.close()


def test_nats_leaves_a_client_that_is_still_reconnecting_alone(reconnecting_nats, caplog):
    module, broker, _ = reconnecting_nats
    broker._sub.error = asyncio.TimeoutError()
    assert broker.poll() is None
    assert module.connects == 1
    assert "poll failed" not in caplog.text


def test_nats_rebuilds_the_connection_once_the_client_gave_up(reconnecting_nats):
    module, broker, _ = reconnecting_nats
    old = module.client
    old.is_closed = True
    assert broker.poll() is None
    assert module.client is not old
    assert module.client.js.subscribed == ("jobs", "jobs-workers")
    _deliver(broker, FakeNatsMsg())
    assert broker.poll().body == {"n": 1}


@pytest.mark.parametrize("settle", ["ack", "nack", "dead_letter"])
def test_nats_leaves_a_closed_connections_message_to_redelivery(reconnecting_nats, settle):
    module, broker, _ = reconnecting_nats
    raw = _deliver(broker, FakeNatsMsg())
    msg = broker.poll()
    module.client.is_closed = True
    getattr(broker, settle)(msg)
    assert module.connects == 2
    assert raw.calls == []
    assert module.client.js.published == []
    assert broker._inflight == {}


def test_nats_connection_closing_during_a_dead_letter_reconnects(reconnecting_nats):
    module, broker, _ = reconnecting_nats
    old = module.client
    raw = _deliver(broker, FakeNatsMsg())
    msg = broker.poll()

    def close_for_good():
        old.is_closed = True

    old.js.on_publish = close_for_good
    old.js.publish_error = NATS_ERRORS.ConnectionClosedError()
    broker.dead_letter(msg)
    assert module.client is not old
    assert raw.calls == []


def test_nats_reconnect_backs_off_then_gives_up(reconnecting_nats):
    module, broker, slept = reconnecting_nats
    module.client.is_closed = True
    module.refusals = [NATS_ERRORS.NoServersError()]
    assert broker.poll() is None
    assert slept == [0.5, 1.0]

    module.client.is_closed = True
    module.refusals = [NATS_ERRORS.NoServersError(), asyncio.TimeoutError()]
    with pytest.raises(asyncio.TimeoutError):
        broker.poll()


def test_nats_authorization_error_surfaces_on_reconnect(reconnecting_nats):
    module, broker, slept = reconnecting_nats
    module.client.is_closed = True
    module.refusals = [NATS_ERRORS.AuthorizationError()]
    with pytest.raises(NATS_ERRORS.AuthorizationError):
        broker.poll()
    assert slept == [0.5]  # for the closed client, none for the refusal


# ---- Against the installed client libraries ----------------------------------
# Skipped without the ``dispatcher`` extra: they hold the fakes above to the
# real exception classes.


def _classifier(cls, attribute, module):
    broker = object.__new__(cls)
    setattr(broker, attribute, module)
    return broker


def test_real_redis_exceptions_are_classified():
    redis = pytest.importorskip("redis")
    broker = _classifier(brokers.RedisBroker, "_redis", redis)
    errors = redis.exceptions
    assert broker._is_lost(errors.ConnectionError())
    assert broker._is_lost(errors.TimeoutError())
    assert not broker._is_lost(errors.AuthenticationError())
    assert not broker._is_lost(errors.AuthorizationError())
    assert not broker._is_lost(errors.ResponseError())


def test_real_pika_exceptions_are_classified():
    pika = pytest.importorskip("pika")
    broker = _classifier(brokers.RabbitMQBroker, "_pika", pika)
    broker._conn = types.SimpleNamespace(is_open=False)
    errors = pika.exceptions
    assert broker._is_lost(errors.StreamLostError())
    assert broker._is_lost(errors.AMQPConnectionError())
    assert broker._is_lost(errors.ConnectionWrongStateError())
    assert broker._is_lost(errors.ChannelWrongStateError())
    assert broker._is_lost(errors.ConnectionClosedByBroker(320, "forced"))
    assert not broker._is_lost(errors.ConnectionClosedByBroker(403, "refused"))
    assert not broker._is_lost(errors.ProbableAuthenticationError())
    assert not broker._is_lost(errors.ProbableAccessDeniedError())
    assert not broker._is_lost(errors.UnroutableError([]))
    assert not broker._is_lost(errors.NackError([]))
    broker._conn.is_open = True
    assert not broker._is_lost(errors.ChannelWrongStateError())


def test_real_nats_exceptions_are_classified():
    nats = pytest.importorskip("nats")
    broker = _classifier(brokers.NatsBroker, "_nats", nats)
    broker._loop = types.SimpleNamespace(is_closed=lambda: True)  # for __del__
    broker._closed = True
    errors = nats.errors
    assert broker._is_lost(errors.ConnectionClosedError())
    assert broker._is_lost(errors.NoServersError())
    assert broker._is_lost(errors.TimeoutError())
    assert not broker._is_lost(errors.AuthorizationError())
