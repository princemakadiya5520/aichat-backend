import asyncio

from app.services.cache import TenantScopedCache
from app.services.llm_chain import LLMFallbackChain
from app.services.llm_providers import BaseLLMProvider, LLMProviderError, LLMResponse


class StubProvider(BaseLLMProvider):
    def __init__(self, name: str, mode: str = "ok", delay: float = 0.0, call_log: list[str] | None = None):
        self.name = name
        self.model = f"{name}-model"
        self.timeout_seconds = 6.0
        self.mode = mode
        self.delay = delay
        self.call_log = call_log if call_log is not None else []

    def is_configured(self) -> bool:
        return self.mode != "unconfigured"

    async def generate(self, *, system_prompt, user_message, history=None, max_tokens=512, temperature=0.2):
        self.call_log.append(self.name)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.mode == "error":
            raise LLMProviderError(self.name, "simulated outage")
        return LLMResponse(
            text=f"reply from {self.name}",
            provider=self.name,
            model=self.model,
            prompt_tokens=10,
            completion_tokens=20,
            total_tokens=30,
            latency_ms=5,
        )


def test_sequential_primary_success_and_cache_hit():
    async def run():
        calls: list[str] = []
        alerts: list[str] = []

        async def fake_alert(msg, **kwargs):
            alerts.append(msg)
            return True

        chain = LLMFallbackChain(
            providers=[
                StubProvider("gemini", "ok", call_log=calls),
                StubProvider("groq", "ok", call_log=calls),
                StubProvider("openai", "ok", call_log=calls),
            ],
            cache=TenantScopedCache(ttl_seconds=60),
            timeout_seconds=1.0,
            failure_threshold=3,
            alert_fn=fake_alert,
        )

        # First call hits gemini ONLY (not parallel)
        r1 = await chain.generate(
            tenant_id="t1", system_prompt="sys", user_message="hello", context_texts=["ctx"]
        )
        assert r1.provider == "gemini"
        assert r1.cached is False
        assert r1.fallback_triggered is False
        assert calls == ["gemini"]

        # Second identical call for same tenant hits cache
        r2 = await chain.generate(
            tenant_id="t1", system_prompt="sys", user_message="hello", context_texts=["ctx"]
        )
        assert r2.provider == "cache"
        assert r2.cached is True
        assert r2.total_tokens == 0
        assert calls == ["gemini"]

        # Different tenant MUST NOT read tenant t1's cache
        r3 = await chain.generate(
            tenant_id="t2", system_prompt="sys", user_message="hello", context_texts=["ctx"]
        )
        assert r3.provider == "gemini"
        assert r3.cached is False
        assert calls == ["gemini", "gemini"]
        assert alerts == []

    asyncio.run(run())


def test_sequential_fallback_order_and_safe_mode():
    async def run():
        calls: list[str] = []
        alerts: list[str] = []

        async def fake_alert(msg, **kwargs):
            alerts.append(msg)
            return True

        chain = LLMFallbackChain(
            providers=[
                StubProvider("gemini", "ok", delay=0.25, call_log=calls),  # will time out at 0.08s
                StubProvider("groq", "error", call_log=calls),
                StubProvider("openai", "ok", call_log=calls),
            ],
            cache=TenantScopedCache(ttl_seconds=60),
            timeout_seconds=0.08,
            failure_threshold=3,
            alert_fn=fake_alert,
        )

        resp = await chain.generate(tenant_id="t1", system_prompt="sys", user_message="help")
        assert resp.provider == "openai"
        assert resp.fallback_triggered is True
        assert calls == ["gemini", "groq", "openai"]

        # Now test Safe Mode when every provider fails
        all_fail_calls: list[str] = []
        all_fail_alerts: list[str] = []

        async def fail_alert(msg, **kwargs):
            all_fail_alerts.append(msg)
            return True

        down_chain = LLMFallbackChain(
            providers=[
                StubProvider("gemini", "error", call_log=all_fail_calls),
                StubProvider("groq", "error", call_log=all_fail_calls),
                StubProvider("openai", "error", call_log=all_fail_calls),
            ],
            cache=TenantScopedCache(ttl_seconds=60),
            timeout_seconds=0.5,
            failure_threshold=3,
            alert_fn=fail_alert,
        )

        safe_resp = await down_chain.generate(tenant_id="t9", system_prompt="sys", user_message="hi")
        assert safe_resp.provider == "safe_mode"
        assert safe_resp.safe_mode is True
        assert all_fail_calls == ["gemini", "groq", "openai"]
        assert any("Safe Mode" in a for a in all_fail_alerts)

        # Trigger 2 more failures to open provider circuit breakers (threshold=3)
        await down_chain.generate(tenant_id="t9", system_prompt="sys", user_message="hi2")
        await down_chain.generate(tenant_id="t9", system_prompt="sys", user_message="hi3")
        assert down_chain.provider_health()["gemini"]["circuit_state"] == "open"
        assert down_chain.provider_health()["groq"]["circuit_state"] == "open"
        assert down_chain.provider_health()["openai"]["circuit_state"] == "open"

        # Next call skips open breakers immediately
        before = len(all_fail_calls)
        await down_chain.generate(tenant_id="t9", system_prompt="sys", user_message="hi4")
        assert len(all_fail_calls) == before

    asyncio.run(run())
