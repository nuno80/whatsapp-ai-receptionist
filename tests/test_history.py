from unittest.mock import MagicMock
import redis
from redis.exceptions import RedisError

import core.history as history_mod
from core.history import (
    InMemoryHistory,
    REDIS_CONNECT_TIMEOUT,
    REDIS_RETRY_COOLDOWN,
    REDIS_SOCKET_TIMEOUT,
    RedisHistory,
    get_history,
    get_redis_client,
)

MAX = 20


def test_in_memory_add_and_get():
    h = InMemoryHistory()
    h.add("phone1", "user", "hello")
    h.add("phone1", "assistant", "hi")
    msgs = h.get("phone1")
    assert len(msgs) == 2
    assert msgs[0] == {"role": "user", "content": "hello"}
    assert msgs[1] == {"role": "assistant", "content": "hi"}


def test_in_memory_max_messages():
    h = InMemoryHistory(max_messages=MAX)
    for i in range(25):
        h.add("phone1", "user", f"msg {i}")
    assert len(h.get("phone1")) == MAX


def test_in_memory_different_phones_isolated():
    h = InMemoryHistory()
    h.add("phone1", "user", "msg for 1")
    h.add("phone2", "user", "msg for 2")
    assert len(h.get("phone1")) == 1
    assert h.get("phone1")[0]["content"] == "msg for 1"


def test_get_history_returns_in_memory_without_redis(monkeypatch):
    monkeypatch.delenv("REDIS_URL", raising=False)
    h = get_history()
    assert isinstance(h, InMemoryHistory)


def test_get_redis_client_retries_after_cooldown_and_sets_timeouts(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    monkeypatch.setattr(history_mod, "_redis_client", None)
    monkeypatch.setattr(history_mod, "_redis_retry_after", 0.0)

    now = [100.0]
    monkeypatch.setattr(history_mod.time, "monotonic", lambda: now[0])

    failing_client = MagicMock()
    failing_client.ping.side_effect = RedisError("boot timeout")
    healthy_client = MagicMock()
    healthy_client.ping.return_value = True

    calls = []

    def fake_from_url(url, **kwargs):
        calls.append((url, kwargs))
        return failing_client if len(calls) == 1 else healthy_client

    monkeypatch.setattr(redis, "from_url", fake_from_url)

    # First attempt fails at t=100
    assert get_redis_client() is None
    assert len(calls) == 1
    assert calls[0][1]["socket_connect_timeout"] == REDIS_CONNECT_TIMEOUT
    assert calls[0][1]["socket_timeout"] == REDIS_SOCKET_TIMEOUT

    # Within cooldown -> does not hammer Redis
    now[0] = 100.0 + REDIS_RETRY_COOLDOWN - 1
    assert get_redis_client() is None
    assert len(calls) == 1

    # After cooldown expires -> retries and recovers
    now[0] = 100.0 + REDIS_RETRY_COOLDOWN + 1
    assert get_redis_client() is healthy_client
    assert len(calls) == 2


def test_redis_history_falls_back_gracefully_on_redis_error():
    broken = MagicMock()
    broken.get.side_effect = RedisError("connection reset")
    broken.setex.side_effect = RedisError("connection reset")
    broken.delete.side_effect = RedisError("connection reset")

    h = RedisHistory(broken)
    h.add("393331234567", "user", "ciao")
    assert h.get("393331234567") == [{"role": "user", "content": "ciao"}]
    assert h.clear("393331234567") is True
    assert h.get("393331234567") == []
