import asyncio

from app.core.circuit_breaker import CircuitBreaker, CircuitBreakerRegistry, CircuitState


def test_circuit_breaker_opens_after_3_failures_and_recovers():
    async def run():
        cb = CircuitBreaker(name="gemini", failure_threshold=3, recovery_seconds=1.0)
        assert cb.snapshot().state == CircuitState.CLOSED

        assert await cb.record_failure() is False
        assert await cb.record_failure() is False
        assert await cb.record_failure() is True  # opens on 3rd
        assert cb.snapshot().state == CircuitState.OPEN

        allowed, retry_after = await cb.allow_request()
        assert allowed is False
        assert retry_after > 0

        await asyncio.sleep(1.05)
        allowed, _ = await cb.allow_request()
        assert allowed is True
        assert cb.snapshot().state == CircuitState.HALF_OPEN

        await cb.record_success()
        assert cb.snapshot().state == CircuitState.CLOSED
        assert cb.snapshot().failure_count == 0

    asyncio.run(run())


def test_tenant_circuit_breaker_isolation():
    async def run():
        reg = CircuitBreakerRegistry(failure_threshold=2, recovery_seconds=30.0)
        t1 = reg.get("tenant-1")
        t2 = reg.get("tenant-2")

        await t1.record_failure()
        await t1.record_failure()

        assert (await t1.allow_request())[0] is False
        assert (await t2.allow_request())[0] is True  # unaffected!

    asyncio.run(run())
