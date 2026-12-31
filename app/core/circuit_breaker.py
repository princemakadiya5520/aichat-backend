import asyncio
import time
from dataclasses import dataclass
from enum import Enum


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class CircuitSnapshot:
    name: str
    state: CircuitState
    failure_count: int
    failure_threshold: int
    recovery_seconds: float
    retry_after_seconds: float


class CircuitBreaker:
    """Async-safe circuit breaker (CLOSED -> OPEN -> HALF_OPEN -> CLOSED)."""

    def __init__(
        self,
        name: str,
        failure_threshold: int = 3,
        recovery_seconds: float = 60.0,
    ) -> None:
        self.name = name
        self.failure_threshold = max(1, failure_threshold)
        self.recovery_seconds = max(1.0, recovery_seconds)
        self._state: CircuitState = CircuitState.CLOSED
        self._failure_count: int = 0
        self._opened_at: float | None = None
        self._half_open_in_flight: bool = False
        self._lock = asyncio.Lock()

    async def allow_request(self) -> tuple[bool, float]:
        """Check whether a call is permitted. Returns (allowed, retry_after_s)."""
        async with self._lock:
            if self._state == CircuitState.CLOSED:
                return True, 0.0

            now = time.monotonic()
            if self._state == CircuitState.OPEN:
                elapsed = now - (self._opened_at or now)
                if elapsed >= self.recovery_seconds:
                    self._state = CircuitState.HALF_OPEN
                    self._half_open_in_flight = True
                    return True, 0.0
                return False, max(0.1, self.recovery_seconds - elapsed)

            # HALF_OPEN: allow only a single probe request at a time
            if not self._half_open_in_flight:
                self._half_open_in_flight = True
                return True, 0.0
            return False, 1.0

    async def record_success(self) -> None:
        async with self._lock:
            self._state = CircuitState.CLOSED
            self._failure_count = 0
            self._opened_at = None
            self._half_open_in_flight = False

    async def record_failure(self) -> bool:
        """Record a failure. Returns True if this failure opened the circuit."""
        async with self._lock:
            self._failure_count += 1
            self._half_open_in_flight = False
            if (
                self._state == CircuitState.HALF_OPEN
                or self._failure_count >= self.failure_threshold
            ):
                just_opened = self._state != CircuitState.OPEN
                self._state = CircuitState.OPEN
                self._opened_at = time.monotonic()
                return just_opened
            return False

    async def reset(self) -> None:
        async with self._lock:
            self._state = CircuitState.CLOSED
            self._failure_count = 0
            self._opened_at = None
            self._half_open_in_flight = False

    def snapshot(self) -> CircuitSnapshot:
        retry_after = 0.0
        if self._state == CircuitState.OPEN and self._opened_at is not None:
            retry_after = max(0.0, self.recovery_seconds - (time.monotonic() - self._opened_at))
        return CircuitSnapshot(
            name=self.name,
            state=self._state,
            failure_count=self._failure_count,
            failure_threshold=self.failure_threshold,
            recovery_seconds=self.recovery_seconds,
            retry_after_seconds=round(retry_after, 2),
        )


class CircuitBreakerRegistry:
    """Manages independent circuit breakers per key (e.g. per tenant_id)."""

    def __init__(self, failure_threshold: int = 5, recovery_seconds: float = 30.0) -> None:
        self.failure_threshold = failure_threshold
        self.recovery_seconds = recovery_seconds
        self._breakers: dict[str, CircuitBreaker] = {}

    def get(self, key: str) -> CircuitBreaker:
        breaker = self._breakers.get(key)
        if breaker is None:
            breaker = CircuitBreaker(
                name=key,
                failure_threshold=self.failure_threshold,
                recovery_seconds=self.recovery_seconds,
            )
            self._breakers[key] = breaker
        return breaker

    def snapshots(self) -> dict[str, dict]:
        result: dict[str, dict] = {}
        for key, breaker in self._breakers.items():
            snap = breaker.snapshot()
            result[key] = {
                "state": snap.state.value,
                "failure_count": snap.failure_count,
                "failure_threshold": snap.failure_threshold,
                "retry_after_seconds": snap.retry_after_seconds,
            }
        return result
