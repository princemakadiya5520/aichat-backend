import asyncio
import logging
import time
from typing import Awaitable, Callable

from app.core.circuit_breaker import CircuitBreaker
from app.services.alerts import send_telegram_alert
from app.services.cache import TenantScopedCache, build_cache_key
from app.services.llm_providers import BaseLLMProvider, LLMResponse

logger = logging.getLogger(__name__)

SAFE_MODE_REPLY = (
    "I'm having temporary trouble reaching our AI service right now. "
    "Please leave your email and message below and our support team will get back to you shortly."
)


class LLMFallbackChain:
    """Strictly sequential LLM fallback chain.

    Order:
        1. Tenant-scoped cache lookup
        2. Primary provider (Google Gemini)
        3. Backup 1 (Groq)
        4. Backup 2 (OpenAI / OpenRouter)
        5. Safe Mode (lead capture message + async Telegram alert)

    Enforces:
        - Hard timeout per provider (default 6.0s)
        - Per-provider circuit breaker (opens after 3 consecutive failures)
        - Unified token accounting across all providers
    """

    def __init__(
        self,
        *,
        providers: list[BaseLLMProvider],
        cache: TenantScopedCache,
        timeout_seconds: float = 6.0,
        failure_threshold: int = 3,
        recovery_seconds: float = 60.0,
        alert_fn: Callable[..., Awaitable[bool]] = send_telegram_alert,
    ) -> None:
        self.providers = providers
        self.cache = cache
        self.timeout_seconds = timeout_seconds
        self.alert_fn = alert_fn
        self.breakers: dict[str, CircuitBreaker] = {
            p.name: CircuitBreaker(
                name=p.name,
                failure_threshold=failure_threshold,
                recovery_seconds=recovery_seconds,
            )
            for p in providers
        }

    def provider_health(self) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for p in self.providers:
            snap = self.breakers[p.name].snapshot()
            out[p.name] = {
                "configured": p.is_configured(),
                "model": p.model,
                "circuit_state": snap.state.value,
                "failure_count": snap.failure_count,
                "retry_after_seconds": snap.retry_after_seconds,
            }
        return out

    async def generate(
        self,
        *,
        tenant_id: str,
        system_prompt: str,
        user_message: str,
        context_texts: list[str] | None = None,
        history: list[dict[str, str]] | None = None,
        max_tokens: int = 512,
        temperature: float = 0.2,
        trace_id: str | None = None,
        use_cache: bool = True,
        tenant_telegram_chat_id: str | None = None,
    ) -> LLMResponse:
        ctx = context_texts or []
        cache_key = build_cache_key(tenant_id, user_message, ctx)

        # Step 1: Cache lookup (only when no multi-turn history skews the answer, or keyed cleanly)
        if use_cache and not history:
            cached = await self.cache.get(cache_key)
            if cached is not None:
                logger.info(
                    "llm_cache_hit",
                    extra={"tenant_id": tenant_id, "provider": cached.get("provider"), "trace_id": trace_id},
                )
                return LLMResponse(
                    text=cached["text"],
                    provider="cache",
                    model=cached.get("model", "cache"),
                    prompt_tokens=0,
                    completion_tokens=0,
                    total_tokens=0,
                    latency_ms=0,
                    cached=True,
                    fallback_triggered=False,
                    safe_mode=False,
                )

        # Steps 2-4: Strictly sequential provider calls (NEVER parallel)
        errors: list[str] = []
        attempted_any = False

        for idx, provider in enumerate(self.providers):
            if not provider.is_configured():
                errors.append(f"{provider.name}: unconfigured")
                continue

            breaker = self.breakers[provider.name]
            allowed, retry_after = await breaker.allow_request()
            if not allowed:
                errors.append(f"{provider.name}: circuit_open (retry in {retry_after:.1f}s)")
                logger.warning(
                    "llm_provider_skipped_circuit_open",
                    extra={
                        "tenant_id": tenant_id,
                        "provider": provider.name,
                        "retry_after_s": round(retry_after, 2),
                        "trace_id": trace_id,
                    },
                )
                continue

            attempted_any = True
            start = time.perf_counter()
            try:
                response = await asyncio.wait_for(
                    provider.generate(
                        system_prompt=system_prompt,
                        user_message=user_message,
                        history=history,
                        max_tokens=max_tokens,
                        temperature=temperature,
                    ),
                    timeout=self.timeout_seconds,
                )
                await breaker.record_success()
                response.fallback_triggered = idx > 0

                if use_cache and not history:
                    await self.cache.set(
                        cache_key,
                        {
                            "text": response.text,
                            "provider": response.provider,
                            "model": response.model,
                        },
                    )

                logger.info(
                    "llm_provider_success",
                    extra={
                        "tenant_id": tenant_id,
                        "provider": response.provider,
                        "model": response.model,
                        "total_tokens": response.total_tokens,
                        "latency_ms": response.latency_ms,
                        "fallback_triggered": response.fallback_triggered,
                        "trace_id": trace_id,
                    },
                )
                return response

            except asyncio.TimeoutError:
                elapsed_ms = int((time.perf_counter() - start) * 1000)
                just_opened = await breaker.record_failure()
                errors.append(f"{provider.name}: timeout after {self.timeout_seconds:.1f}s")
                logger.error(
                    "llm_provider_timeout",
                    extra={
                        "tenant_id": tenant_id,
                        "provider": provider.name,
                        "latency_ms": elapsed_ms,
                        "circuit_opened": just_opened,
                        "trace_id": trace_id,
                    },
                )
                if just_opened:
                    await self.alert_fn(
                        f"Circuit breaker OPENED for LLM provider '{provider.name}'",
                        severity="CRITICAL",
                        metadata={"provider": provider.name, "tenant_id": tenant_id, "trace_id": trace_id},
                    )

            except Exception as exc:
                elapsed_ms = int((time.perf_counter() - start) * 1000)
                just_opened = await breaker.record_failure()
                errors.append(f"{provider.name}: {exc}")
                logger.error(
                    "llm_provider_error",
                    extra={
                        "tenant_id": tenant_id,
                        "provider": provider.name,
                        "error": str(exc),
                        "latency_ms": elapsed_ms,
                        "circuit_opened": just_opened,
                        "trace_id": trace_id,
                    },
                )
                if just_opened:
                    await self.alert_fn(
                        f"Circuit breaker OPENED for LLM provider '{provider.name}'",
                        severity="CRITICAL",
                        metadata={"provider": provider.name, "error": str(exc)[:200], "trace_id": trace_id},
                    )

        # Step 5: Safe Mode (lead capture + critical Telegram alert)
        reason = "; ".join(errors) if errors else "No providers attempted"
        logger.critical(
            "llm_safe_mode_activated",
            extra={
                "tenant_id": tenant_id,
                "attempted_any": attempted_any,
                "errors": reason,
                "trace_id": trace_id,
            },
        )
        await self.alert_fn(
            f"Safe Mode activated for tenant {tenant_id} — all LLM providers unavailable",
            chat_id=tenant_telegram_chat_id,
            severity="CRITICAL",
            metadata={"tenant_id": tenant_id, "trace_id": trace_id, "errors": reason[:500]},
        )

        return LLMResponse(
            text=SAFE_MODE_REPLY,
            provider="safe_mode",
            model="fallback",
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
            latency_ms=0,
            cached=False,
            fallback_triggered=True,
            safe_mode=True,
        )
