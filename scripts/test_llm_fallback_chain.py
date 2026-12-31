"""Local verification script for the sequential LLM fallback chain.

Never touches real production API keys. Drives the real FastAPI /v1/chat route,
real LLMFallbackChain (sequential, 6s timeout budget, per-provider circuit breakers),
and real PostgreSQL 19 accounting (tenants, chat_messages, quota_events).

Usage:
    .venv\\Scripts\\python scripts\\test_llm_fallback_chain.py
"""
import asyncio
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx
from sqlalchemy import delete, select

from app.core.circuit_breaker import CircuitBreakerRegistry
from app.core.config import get_settings
from app.core.rate_limiter import TenantRateLimiter
from app.core.security import generate_api_key, hash_api_key
from app.db.models import APIKey, ChatMessage, QuotaEvent, Tenant
from app.db.session import AsyncSessionLocal, engine, set_tenant_context
from app.main import create_app
from app.services.cache import TenantScopedCache
from app.services.llm_chain import LLMFallbackChain
from app.services.llm_providers import BaseLLMProvider, LLMProviderError, LLMResponse


class SimulatedProvider(BaseLLMProvider):
    def __init__(
        self,
        name: str,
        *,
        mode: str = "ok",  # ok | 429 | timeout | 503 | unconfigured
        reply: str = "",
        tokens: int = 0,
        delay: float = 0.0,
        call_order: list[str] | None = None,
    ) -> None:
        self.name = name
        self.model = f"sim-{name}"
        self.timeout_seconds = 6.0
        self.mode = mode
        self.reply = reply
        self.tokens = tokens
        self.delay = delay
        self.call_order = call_order if call_order is not None else []

    def is_configured(self) -> bool:
        return self.mode != "unconfigured"

    async def generate(self, *, system_prompt, user_message, history=None, max_tokens=512, temperature=0.2):
        self.call_order.append(self.name)
        if self.delay > 0:
            await asyncio.sleep(self.delay)
        if self.mode == "429":
            raise LLMProviderError(self.name, "HTTP 429: simulated rate limit exceeded")
        if self.mode == "503":
            raise LLMProviderError(self.name, "HTTP 503: simulated upstream outage")
        if self.mode == "timeout":
            await asyncio.sleep(10.0)
        return LLMResponse(
            text=self.reply or f"Simulated reply from {self.name}",
            provider=self.name,
            model=self.model,
            prompt_tokens=self.tokens // 2,
            completion_tokens=self.tokens - (self.tokens // 2),
            total_tokens=self.tokens,
            latency_ms=int(self.delay * 1000) + 12,
        )


async def run_test() -> int:
    settings = get_settings()
    slug = f"llm-fallback-test-{int(time.time())}"
    raw_key, key_prefix = generate_api_key("live")
    tenant_id: uuid.UUID | None = None
    alerts: list[str] = []
    checks: list[tuple[str, str, str]] = []

    def record(name: str, ok: bool, detail: str) -> None:
        checks.append((name, "PASS" if ok else "FAIL", detail))

    async def spy_alert(message: str, **kwargs) -> bool:
        alerts.append(message)
        print(f"   [ALERT SPY] {message}")
        return True

    # Stub embed_text locally so we don't even touch Gemini embeddings key
    from app.services import rag as rag_module

    async def fake_retrieve_context(session, *, tenant_id, query, top_k=None):
        return [
            {
                "chunk_id": str(uuid.uuid4()),
                "document_id": str(uuid.uuid4()),
                "content": "Simulated KB: SupportBot Pro costs $49/month.",
                "score": 0.91,
                "effective_score": 0.91,
                "title": "Simulated Pricing",
                "source_url": "https://sim.example.com/pricing",
                "source_type": "manual",
                "metadata": {"title": "Simulated Pricing", "source_url": "https://sim.example.com/pricing"},
            }
        ]

    orig_retrieve = rag_module.retrieve_context
    try:
        async with AsyncSessionLocal() as db:
            tenant = Tenant(
                name="LLM Fallback Test Tenant",
                slug=slug,
                status="active",
                plan_code="1m",
                allowed_origins=["https://fallback-test.example.com"],
                monthly_quota=10_000,
                tokens_used=0,
                warned_90=False,
                exhausted_100=False,
                plan_expiry=datetime.now(timezone.utc) + timedelta(days=30),
            )
            db.add(tenant)
            await db.flush()
            tenant_id = tenant.id
            await set_tenant_context(db, tenant_id)
            db.add(
                APIKey(
                    tenant_id=tenant_id,
                    name="fallback-test-key",
                    key_prefix=key_prefix,
                    key_hash=hash_api_key(raw_key, settings.api_key_pepper),
                    is_active=True,
                )
            )
            await db.commit()

        app = create_app()
        app.state.rate_limiter = TenantRateLimiter(requests_per_minute=100)
        app.state.tenant_breakers = CircuitBreakerRegistry(failure_threshold=5, recovery_seconds=30.0)
        hdrs = {"X-API-Key": raw_key, "Origin": "https://fallback-test.example.com"}

        # Patch retrieve_context on chat route (avoid real embedding call / key use)
        import app.api.routes.chat as chat_route

        chat_route.retrieve_context = fake_retrieve_context

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            # --- Case 1: Gemini 429 -> sequential switch to Groq ---
            order_1: list[str] = []
            app.state.llm_chain = LLMFallbackChain(
                providers=[
                    SimulatedProvider("gemini", mode="429", call_order=order_1),
                    SimulatedProvider(
                        "groq",
                        mode="ok",
                        reply="SupportBot Pro costs $49/month (served by Groq backup).",
                        tokens=42,
                        delay=0.05,
                        call_order=order_1,
                    ),
                    SimulatedProvider("openrouter", mode="unconfigured", call_order=order_1),
                ],
                cache=TenantScopedCache(ttl_seconds=60),
                timeout_seconds=1.5,
                failure_threshold=3,
                alert_fn=spy_alert,
            )

            t0 = time.perf_counter()
            r1 = await client.post(
                "/v1/chat",
                headers=hdrs,
                json={"session_id": "fb-sess-1", "message": "How much is SupportBot Pro?"},
            )
            lat1_ms = int((time.perf_counter() - t0) * 1000)
            d1 = r1.json()
            record(
                "1. Gemini 429 -> Groq backup",
                r1.status_code == 200
                and order_1 == ["gemini", "groq"]
                and d1["provider"] == "groq"
                and d1["fallback_triggered"] is True
                and d1["usage"]["total_tokens"] == 42
                and lat1_ms < 6000,
                f"http={r1.status_code}, order={order_1}, handler={d1['provider']}, tokens={d1['usage']['total_tokens']}, latency={lat1_ms}ms",
            )

            # --- Case 2: Gemini timeout + Groq 503 -> Safe Mode (no HTTP 500!) ---
            order_2: list[str] = []
            alerts_before = len(alerts)
            app.state.llm_chain = LLMFallbackChain(
                providers=[
                    SimulatedProvider("gemini", mode="timeout", call_order=order_2),
                    SimulatedProvider("groq", mode="503", call_order=order_2),
                    SimulatedProvider("openrouter", mode="unconfigured", call_order=order_2),
                ],
                cache=TenantScopedCache(ttl_seconds=60),
                timeout_seconds=0.2,  # short local simulation of hard per-provider timeout
                failure_threshold=3,
                alert_fn=spy_alert,
            )

            t1 = time.perf_counter()
            r2 = await client.post(
                "/v1/chat",
                headers=hdrs,
                json={"session_id": "fb-sess-2", "message": "What about Enterprise SLA?"},
            )
            lat2_ms = int((time.perf_counter() - t1) * 1000)
            d2 = r2.json()
            safe_alert_fired = any("Safe Mode" in a for a in alerts[alerts_before:])
            record(
                "2. Gemini timeout + Groq 503 -> Safe Mode",
                r2.status_code == 200
                and order_2 == ["gemini", "groq"]
                and d2["provider"] == "safe_mode"
                and d2["require_lead_capture"] is True
                and d2["fallback_reason"] == "safe_mode"
                and safe_alert_fired,
                f"http={r2.status_code}, order={order_2}, handler={d2['provider']}, require_lead={d2['require_lead_capture']}, alert_fired={safe_alert_fired}, latency={lat2_ms}ms",
            )

        # --- Case 3: Verify unified token accounting under same tenant_id ---
        async with AsyncSessionLocal() as db:
            tenant_row = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one()
            msgs = list(
                (
                    await db.execute(
                        select(ChatMessage)
                        .where(ChatMessage.tenant_id == tenant_id, ChatMessage.role == "assistant")
                        .order_by(ChatMessage.created_at.asc())
                    )
                )
                .scalars()
                .all()
            )
            qevs = list(
                (
                    await db.execute(
                        select(QuotaEvent)
                        .where(QuotaEvent.tenant_id == tenant_id)
                        .order_by(QuotaEvent.created_at.asc())
                    )
                )
                .scalars()
                .all()
            )

        msg_summary = [(m.provider, m.total_tokens, m.fallback_triggered) for m in msgs]
        ev_sum = sum(e.delta_tokens for e in qevs)
        record(
            "3. Unified token accounting (same tenant_id)",
            tenant_row.tokens_used == 42 and ev_sum == 42 and len(msgs) == 2,
            f"tenant_id={tenant_id}, tenants.tokens_used={tenant_row.tokens_used}, quota_events_sum={ev_sum}, assistant_msgs={msg_summary}",
        )

    finally:
        import app.api.routes.chat as chat_route

        chat_route.retrieve_context = orig_retrieve
        if tenant_id is not None:
            async with AsyncSessionLocal() as db:
                await db.execute(delete(Tenant).where(Tenant.id == tenant_id))
                await db.commit()
            record("4. Temporary tenant cleanup", True, f"removed {tenant_id}")
        await engine.dispose()

    print("\n================ LLM FALLBACK CHAIN SUMMARY ================")
    all_ok = True
    for name, status, detail in checks:
        print(f"[{status}] {name}")
        print(f"       {detail}")
        if status != "PASS":
            all_ok = False
    print("============================================================")
    print("OVERALL:", "ALL CHECKS PASSED" if all_ok else "SOME CHECKS FAILED")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_test()))
