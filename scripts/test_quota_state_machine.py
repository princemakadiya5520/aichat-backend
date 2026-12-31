"""Local verification script for the atomic quota & alert state machine.

Tests against REAL PostgreSQL 19 (tenants + quota_events + chat_messages) using
an in-process ASGI FastAPI app with a deterministic stub LLM & mocked alert spy
so every threshold boundary (430 -> 460 -> 485 -> 510 -> blocked) is exact.

Usage:
    .venv\\Scripts\\python scripts\\test_quota_state_machine.py
"""
import asyncio
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx
from sqlalchemy import delete, select

from app.core.config import get_settings
from app.core.security import generate_api_key, hash_api_key
from app.db.models import APIKey, QuotaEvent, Tenant
from app.db.session import AsyncSessionLocal, engine, set_tenant_context
from app.main import create_app
from app.services.llm_providers import LLMResponse


async def run_test() -> int:
    settings = get_settings()
    slug = f"quota-sm-test-{int(time.time())}"
    raw_key, key_prefix = generate_api_key("live")
    tenant_id: uuid.UUID | None = None
    alerts_fired: list[dict] = []
    llm_call_count = 0
    checks: list[tuple[str, str, str]] = []

    def record(name: str, ok: bool, detail: str) -> None:
        checks.append((name, "PASS" if ok else "FAIL", detail))

    async def fake_dispatch_alert(**kwargs) -> None:
        alerts_fired.append(kwargs)
        print(
            f"   [MOCK ALERT] type={kwargs['alert_type']} "
            f"tokens={kwargs['tokens_used']}/{kwargs['monthly_quota']} "
            f"tenant={kwargs['tenant_id']}"
        )

    # Scripted token usage per LLM call:
    #   start = 430 / 500 (86%)
    #   call 1: +30 -> 460 (92%)  => warned_90 MUST fire ONCE
    #   call 2: +25 -> 485 (97%)  => NO duplicate warned_90
    #   call 3: +25 -> 510 (102%) => exhausted_100 MUST fire ONCE
    #   call 4: blocked BEFORE LLM => llm_call_count stays 3, require_lead_capture=True
    token_script = iter([30, 25, 25])

    class DeterministicLLMChain:
        breakers = {}

        def provider_health(self):
            return {}

        async def generate(self, **kwargs):
            nonlocal llm_call_count
            llm_call_count += 1
            toks = next(token_script)
            return LLMResponse(
                text=f"Mock grounded reply #{llm_call_count}.",
                provider="gemini",
                model="gemini-3.5-flash-lite",
                prompt_tokens=toks // 2,
                completion_tokens=toks - (toks // 2),
                total_tokens=toks,
                latency_ms=10,
            )

    try:
        # 1. Create test tenant: monthly_quota=500, tokens_used=430, warned_90=False, exhausted_100=False
        async with AsyncSessionLocal() as db:
            tenant = Tenant(
                name="Quota State Machine Test",
                slug=slug,
                status="active",
                plan_code="1m",
                allowed_origins=["https://quota-test.example.com"],
                monthly_quota=500,
                tokens_used=430,
                warned_90=False,
                exhausted_100=False,
                plan_expiry=datetime.now(timezone.utc) + timedelta(days=30),
                alert_email="alerts@quota-test.example.com",
            )
            db.add(tenant)
            await db.flush()
            tenant_id = tenant.id
            await set_tenant_context(db, tenant_id)
            db.add(
                APIKey(
                    tenant_id=tenant_id,
                    name="quota-test-key",
                    key_prefix=key_prefix,
                    key_hash=hash_api_key(raw_key, settings.api_key_pepper),
                    is_active=True,
                )
            )
            await db.commit()

        record(
            "1. Seed tenant (430/500, flags False)",
            True,
            f"tenant_id={tenant_id}, monthly_quota=500, tokens_used=430, warned_90=False, exhausted_100=False",
        )

        app = create_app()
        # Attach fake LLM chain & runtime state directly (avoid spinning background crawl scheduler)
        from app.core.circuit_breaker import CircuitBreakerRegistry
        from app.core.rate_limiter import TenantRateLimiter

        app.state.rate_limiter = TenantRateLimiter(requests_per_minute=100)
        app.state.tenant_breakers = CircuitBreakerRegistry(failure_threshold=5, recovery_seconds=30.0)
        app.state.llm_chain = DeterministicLLMChain()

        hdrs = {"X-API-Key": raw_key, "Origin": "https://quota-test.example.com"}

        async def fetch_tenant_state():
            async with AsyncSessionLocal() as db:
                t = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one()
                evs = list(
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
                return t, evs

        with patch("app.api.routes.chat.dispatch_quota_alert", side_effect=fake_dispatch_alert):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                # 2a. Push 430 -> 460 (92%): warned_90 fires ONCE
                r1 = await client.post(
                    "/v1/chat",
                    headers=hdrs,
                    json={"session_id": "qs-1", "message": "First question pushing past 90 percent"},
                )
                assert r1.status_code == 200, r1.text
                t1, _ = await fetch_tenant_state()
                warned_alerts_after_1 = [a for a in alerts_fired if a["alert_type"] == "warned_90"]
                record(
                    "2a. Cross 90% (430 -> 460 tokens)",
                    t1.tokens_used == 460
                    and t1.warned_90 is True
                    and t1.exhausted_100 is False
                    and len(warned_alerts_after_1) == 1,
                    f"tokens={t1.tokens_used}/500, warned_90={t1.warned_90}, exhausted_100={t1.exhausted_100}, warned_90_alerts={len(warned_alerts_after_1)}",
                )

                # 2b. Push 460 -> 485 (97%): NO duplicate warned_90 alert
                r2 = await client.post(
                    "/v1/chat",
                    headers=hdrs,
                    json={"session_id": "qs-2", "message": "Second question staying between 90 and 99 percent"},
                )
                assert r2.status_code == 200, r2.text
                t2, _ = await fetch_tenant_state()
                warned_alerts_after_2 = [a for a in alerts_fired if a["alert_type"] == "warned_90"]
                record(
                    "2b. No duplicate 90% alert (460 -> 485)",
                    t2.tokens_used == 485
                    and t2.warned_90 is True
                    and t2.exhausted_100 is False
                    and len(warned_alerts_after_2) == 1,
                    f"tokens={t2.tokens_used}/500, warned_90_alerts_total={len(warned_alerts_after_2)}",
                )

                # 3a. Push 485 -> 510 (102%): exhausted_100 flips True & fires ONCE
                r3 = await client.post(
                    "/v1/chat",
                    headers=hdrs,
                    json={"session_id": "qs-3", "message": "Third question crossing 100 percent"},
                )
                assert r3.status_code == 200, r3.text
                t3, _ = await fetch_tenant_state()
                exhaust_alerts_after_3 = [a for a in alerts_fired if a["alert_type"] == "exhausted_100"]
                record(
                    "3a. Cross 100% (485 -> 510 tokens)",
                    t3.tokens_used == 510
                    and t3.exhausted_100 is True
                    and len(exhaust_alerts_after_3) == 1,
                    f"tokens={t3.tokens_used}/500, exhausted_100={t3.exhausted_100}, exhausted_100_alerts={len(exhaust_alerts_after_3)}",
                )

                # 3b. Subsequent request at >=100% MUST stop AI generation & return lead-capture fallback
                llm_calls_before = llm_call_count
                r4 = await client.post(
                    "/v1/chat",
                    headers=hdrs,
                    json={"session_id": "qs-4", "message": "Fourth question after quota exhausted"},
                )
                assert r4.status_code == 200, r4.text
                d4 = r4.json()
                t4, evs4 = await fetch_tenant_state()
                exhaust_alerts_after_4 = [a for a in alerts_fired if a["alert_type"] == "exhausted_100"]
                record(
                    "3b. Block AI & return lead-capture fallback",
                    llm_call_count == llm_calls_before
                    and d4["provider"] == "quota_guard"
                    and d4["require_lead_capture"] is True
                    and d4["fallback_reason"] == "quota_exhausted"
                    and len(exhaust_alerts_after_4) == 1,
                    f"llm_called={llm_call_count != llm_calls_before}, provider={d4['provider']}, require_lead_capture={d4['require_lead_capture']}, reason={d4['fallback_reason']}, exhausted_alerts_total={len(exhaust_alerts_after_4)}",
                )

                ev_types = [e.event_type for e in evs4]
                record(
                    "3c. quota_events audit ledger accurate",
                    ev_types.count("warned_90") == 1 and ev_types.count("exhausted_100") == 1,
                    f"events={ev_types}",
                )

    finally:
        # 4. Reset / remove temporary test tenant cleanly
        if tenant_id is not None:
            async with AsyncSessionLocal() as db:
                await db.execute(delete(Tenant).where(Tenant.id == tenant_id))
                await db.commit()
            record("4. Reset/cleanup test tenant", True, f"removed temporary tenant {tenant_id}")
        await engine.dispose()

    print("\n================ QUOTA & ALERT STATE MACHINE SUMMARY ================")
    all_ok = True
    for name, status, detail in checks:
        print(f"[{status}] {name}")
        print(f"       {detail}")
        if status != "PASS":
            all_ok = False
    print("=====================================================================")
    print("OVERALL:", "ALL CHECKS PASSED" if all_ok else "SOME CHECKS FAILED")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(run_test()))
