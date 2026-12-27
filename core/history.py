import json
import os
from collections import defaultdict

MAX_MESSAGES = 20

_redis_client = None
_redis_checked = False


def get_redis_client():
    """Return a single shared Redis client (or None if REDIS_URL is unset/unreachable)."""
    global _redis_client, _redis_checked
    if _redis_checked:
        return _redis_client
    _redis_checked = True
    redis_url = os.environ.get("REDIS_URL")
    if not redis_url:
        return None
    try:
        import redis
        client = redis.from_url(redis_url, decode_responses=True)
        client.ping()
        _redis_client = client
    except Exception:
        _redis_client = None
    return _redis_client


class InMemoryHistory:
    def __init__(self, max_messages: int = MAX_MESSAGES):
        self._store: dict[str, list] = defaultdict(list)
        self._max = max_messages

    def add(self, phone: str, role: str, content: str) -> None:
        self._store[phone].append({"role": role, "content": content})
        if len(self._store[phone]) > self._max:
            self._store[phone] = self._store[phone][-self._max:]

    def get(self, phone: str) -> list[dict]:
        return list(self._store[phone])

    def clear(self, phone: str) -> bool:
        return self._store.pop(phone, None) is not None


class RedisHistory:
    def __init__(self, redis_client_or_url, max_messages: int = MAX_MESSAGES, ttl_seconds: int = 7 * 24 * 3600):
        if isinstance(redis_client_or_url, str):
            import redis
            self._redis = redis.from_url(redis_client_or_url, decode_responses=True)
        else:
            self._redis = redis_client_or_url
        self._max = max_messages
        self._ttl = ttl_seconds

    def _key(self, phone: str) -> str:
        return f"history:{phone}"

    def add(self, phone: str, role: str, content: str) -> None:
        key = self._key(phone)
        msgs = self.get(phone)
        msgs.append({"role": role, "content": content})
        if len(msgs) > self._max:
            msgs = msgs[-self._max:]
        self._redis.setex(key, self._ttl, json.dumps(msgs))

    def get(self, phone: str) -> list[dict]:
        key = self._key(phone)
        raw = self._redis.get(key)
        if not raw:
            return []
        return json.loads(raw)

    def clear(self, phone: str) -> bool:
        return bool(self._redis.delete(self._key(phone)))


def get_history() -> InMemoryHistory | RedisHistory:
    if not os.environ.get("REDIS_URL"):
        return InMemoryHistory()
    client = get_redis_client()
    if client is not None:
        return RedisHistory(client)
    return InMemoryHistory()
