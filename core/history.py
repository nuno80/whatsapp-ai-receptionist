import json
import logging
import os
import threading
import time
from collections import defaultdict

from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

MAX_MESSAGES = 20
REDIS_CONNECT_TIMEOUT = 2.0
REDIS_SOCKET_TIMEOUT = 2.0
REDIS_RETRY_COOLDOWN = 30.0

_redis_client = None
_redis_retry_after = 0.0
_redis_init_lock = threading.Lock()


def get_redis_client():
    """Return a shared Redis client (or None if REDIS_URL is unset/unreachable), retrying after a cooldown."""
    global _redis_client, _redis_retry_after
    redis_url = os.environ.get("REDIS_URL")
    if not redis_url:
        return None
    if _redis_client is not None:
        return _redis_client
    with _redis_init_lock:
        if _redis_client is not None:
            return _redis_client
        now = time.monotonic()
        if now < _redis_retry_after:
            return None
        try:
            import redis
            client = redis.from_url(
                redis_url,
                decode_responses=True,
                socket_connect_timeout=REDIS_CONNECT_TIMEOUT,
                socket_timeout=REDIS_SOCKET_TIMEOUT,
            )
            client.ping()
            _redis_client = client
            _redis_retry_after = 0.0
        except Exception as exc:
            logger.warning("Redis connection failed (retrying in %.0fs): %s", REDIS_RETRY_COOLDOWN, exc)
            _redis_client = None
            _redis_retry_after = now + REDIS_RETRY_COOLDOWN
        return _redis_client


class InMemoryHistory:
    def __init__(self, max_messages: int = MAX_MESSAGES):
        self._store: dict[str, list] = defaultdict(list)
        self._max = max_messages
        self._lock = threading.Lock()

    def add(self, phone: str, role: str, content: str) -> None:
        with self._lock:
            self._store[phone].append({"role": role, "content": content})
            if len(self._store[phone]) > self._max:
                self._store[phone] = self._store[phone][-self._max:]

    def get(self, phone: str) -> list[dict]:
        with self._lock:
            return list(self._store[phone])

    def clear(self, phone: str) -> bool:
        with self._lock:
            return self._store.pop(phone, None) is not None


class RedisHistory:
    def __init__(self, redis_client_or_url=None, max_messages: int = MAX_MESSAGES, ttl_seconds: int = 7 * 24 * 3600):
        self._fallback = InMemoryHistory(max_messages=max_messages)
        if isinstance(redis_client_or_url, str):
            import redis
            self._redis = redis.from_url(
                redis_client_or_url,
                decode_responses=True,
                socket_connect_timeout=REDIS_CONNECT_TIMEOUT,
                socket_timeout=REDIS_SOCKET_TIMEOUT,
            )
        else:
            self._redis = redis_client_or_url
        self._max = max_messages
        self._ttl = ttl_seconds

    def _client(self):
        return self._redis if self._redis is not None else get_redis_client()

    def _key(self, phone: str) -> str:
        return f"history:{phone}"

    def add(self, phone: str, role: str, content: str) -> None:
        client = self._client()
        if client is None:
            self._fallback.add(phone, role, content)
            return
        try:
            key = self._key(phone)
            raw = client.get(key)
            msgs = json.loads(raw) if raw else []
            msgs.append({"role": role, "content": content})
            if len(msgs) > self._max:
                msgs = msgs[-self._max:]
            client.setex(key, self._ttl, json.dumps(msgs))
        except (RedisError, ValueError) as exc:
            logger.warning("Redis history add failed for %s: %s", phone, exc)
            self._fallback.add(phone, role, content)

    def get(self, phone: str) -> list[dict]:
        client = self._client()
        if client is None:
            return self._fallback.get(phone)
        try:
            raw = client.get(self._key(phone))
            return json.loads(raw) if raw else []
        except (RedisError, ValueError) as exc:
            logger.warning("Redis history get failed for %s: %s", phone, exc)
            return self._fallback.get(phone)

    def clear(self, phone: str) -> bool:
        cleared_mem = self._fallback.clear(phone)
        client = self._client()
        if client is None:
            return cleared_mem
        try:
            return bool(client.delete(self._key(phone))) or cleared_mem
        except RedisError as exc:
            logger.warning("Redis history clear failed for %s: %s", phone, exc)
            return cleared_mem


def get_history() -> InMemoryHistory | RedisHistory:
    if not os.environ.get("REDIS_URL"):
        return InMemoryHistory()
    return RedisHistory(get_redis_client())
