import asyncio
import hashlib
import json
import time
from collections import OrderedDict
from typing import Any


def build_cache_key(tenant_id: str, query: str, context_texts: list[str]) -> str:
    """Build a strictly tenant-scoped deterministic cache key."""
    normalized_query = " ".join(query.lower().strip().split())
    ctx_hash = hashlib.sha256("||".join(context_texts).encode("utf-8")).hexdigest()[:16]
    q_hash = hashlib.sha256(normalized_query.encode("utf-8")).hexdigest()[:24]
    return f"llm_cache:{tenant_id}:{q_hash}:{ctx_hash}"


class TenantScopedCache:
    """TTL cache with strict tenant-scoped keys.

    Uses Redis when `redis_url` is configured and reachable; otherwise uses a
    bounded async-safe LRU in-memory cache.
    """

    def __init__(
        self,
        ttl_seconds: int = 300,
        max_entries: int = 1000,
        redis_url: str | None = None,
    ) -> None:
        self.ttl_seconds = max(1, ttl_seconds)
        self.max_entries = max(10, max_entries)
        self.redis_url = redis_url
        self._redis = None
        self._store: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._lock = asyncio.Lock()

    async def _get_redis(self):
        if not self.redis_url:
            return None
        if self._redis is None:
            try:
                import redis.asyncio as aioredis

                self._redis = aioredis.from_url(
                    self.redis_url, encoding="utf-8", decode_responses=True
                )
            except Exception:
                return None
        return self._redis

    async def get(self, key: str) -> dict[str, Any] | None:
        client = await self._get_redis()
        if client is not None:
            try:
                raw = await client.get(key)
                if raw:
                    return json.loads(raw)
                return None
            except Exception:
                pass

        async with self._lock:
            item = self._store.get(key)
            if item is None:
                return None
            expires_at, value = item
            if time.monotonic() >= expires_at:
                self._store.pop(key, None)
                return None
            self._store.move_to_end(key)
            return value

    async def set(self, key: str, value: dict[str, Any]) -> None:
        client = await self._get_redis()
        if client is not None:
            try:
                await client.setex(key, self.ttl_seconds, json.dumps(value))
                return
            except Exception:
                pass

        async with self._lock:
            self._store[key] = (time.monotonic() + self.ttl_seconds, value)
            self._store.move_to_end(key)
            while len(self._store) > self.max_entries:
                self._store.popitem(last=False)

    async def clear(self) -> None:
        async with self._lock:
            self._store.clear()
