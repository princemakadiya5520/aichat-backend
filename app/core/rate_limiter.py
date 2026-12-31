import asyncio
import time
from collections import defaultdict, deque


class TenantRateLimiter:
    """Async per-tenant sliding-window rate limiter with optional Redis backing.

    Falls back to an in-memory per-tenant deque window when Redis is not
    configured or temporarily unreachable, so rate limiting never fails open
    silently or breaks single-node deployments.
    """

    def __init__(
        self,
        requests_per_minute: int = 60,
        window_seconds: float = 60.0,
        redis_url: str | None = None,
    ) -> None:
        self.requests_per_minute = max(1, requests_per_minute)
        self.window_seconds = window_seconds
        self.redis_url = redis_url
        self._redis = None
        self._buckets: dict[str, deque[float]] = defaultdict(deque)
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

    async def check(self, tenant_id: str) -> tuple[bool, float]:
        """Return (allowed, retry_after_seconds)."""
        client = await self._get_redis()
        if client is not None:
            try:
                key = f"rl:{tenant_id}"
                now = time.time()
                window_start = now - self.window_seconds
                pipe = client.pipeline()
                pipe.zremrangebyscore(key, 0, window_start)
                pipe.zcard(key)
                pipe.zadd(key, {f"{now:.6f}": now})
                pipe.expire(key, int(self.window_seconds) + 5)
                results = await pipe.execute()
                current_count = int(results[1])
                if current_count >= self.requests_per_minute:
                    await client.zrem(key, f"{now:.6f}")
                    oldest = await client.zrange(key, 0, 0, withscores=True)
                    retry_after = (
                        max(1.0, (oldest[0][1] + self.window_seconds) - now)
                        if oldest
                        else self.window_seconds
                    )
                    return False, retry_after
                return True, 0.0
            except Exception:
                # Fall through to in-memory limiter if Redis hiccups
                pass

        async with self._lock:
            now = time.monotonic()
            cutoff = now - self.window_seconds
            bucket = self._buckets[tenant_id]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.requests_per_minute:
                retry_after = max(1.0, (bucket[0] + self.window_seconds) - now)
                return False, retry_after
            bucket.append(now)
            return True, 0.0

    async def reset(self, tenant_id: str | None = None) -> None:
        async with self._lock:
            if tenant_id is None:
                self._buckets.clear()
            else:
                self._buckets.pop(tenant_id, None)
