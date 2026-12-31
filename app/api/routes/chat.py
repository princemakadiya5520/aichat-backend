import logging
import time

from fastapi import APIRouter, BackgroundTasks, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthenticatedTenant, enforce_ip_rate_limit, get_authenticated_tenant
from app.core.config import get_settings
from app.core.exceptions import PromptInjectionError
from app.core.prompt_guard import check_prompt_injection
from app.db.repositories import TenantRepository, write_audit_log
from app.db.session import get_db
from app.schemas.chat import ChatRequest, ChatResponse, QuotaSnapshot, UsageStats
from app.services.alerts import dispatch_quota_alert
from app.services.quota import atomic_consume_tokens, atomic_quota_check
from app.services.rag import (
    build_rag_system_prompt,
    detect_and_strip_unanswered,
    format_citations,
    record_unanswered_question,
    retrieve_context,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/chat", tags=["chat"])

QUOTA_EXHAUSTED_REPLY = (
    "Our AI support assistant has reached its monthly usage limit. "
    "Please leave your email and message below and our team will respond directly."
)

PLAN_EXPIRED_REPLY = (
    "Our AI support assistant is temporarily paused. "
    "Please leave your email and message below and our team will respond directly."
)


@router.post("", response_model=ChatResponse)
async def chat_endpoint(
    payload: ChatRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> ChatResponse:
    settings = get_settings()
    enforce_ip_rate_limit(request, scope="chat", max_requests=30, window_seconds=60.0)
    tenant = auth.tenant
    trace_id = auth.trace_id
    tenant_cb = request.app.state.tenant_breakers.get(str(tenant.id))
    req_start = time.perf_counter()

    # 1. Prompt-injection guard
    guard = check_prompt_injection(payload.message, max_chars=settings.max_user_message_chars)
    if not guard.safe:
        await write_audit_log(
            db,
            tenant_id=tenant.id,
            actor_type="widget_user",
            actor_id=payload.session_id,
            action="security.prompt_injection_blocked",
            ip_address=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
            trace_id=trace_id,
            payload={"matched_rules": guard.matched_rules, "score": guard.score},
        )
        await db.commit()
        raise PromptInjectionError(guard.matched_rules)

    # 2. Atomic quota check BEFORE calling any LLM
    quota_check = await atomic_quota_check(db, tenant.id, trace_id=trace_id)
    for alert_type in quota_check.alerts_to_send:
        background_tasks.add_task(
            dispatch_quota_alert,
            tenant_id=str(tenant.id),
            tenant_name=tenant.name,
            alert_type=alert_type,
            tokens_used=quota_check.state.tokens_used,
            monthly_quota=quota_check.state.monthly_quota,
            alert_email=tenant.alert_email,
            alert_webhook_url=tenant.alert_webhook_url,
            alert_telegram_chat_id=tenant.alert_telegram_chat_id,
            trace_id=trace_id,
        )

    if not quota_check.allowed:
        fallback_msg = (
            PLAN_EXPIRED_REPLY if quota_check.reason == "plan_expired" else QUOTA_EXHAUSTED_REPLY
        )
        return ChatResponse(
            reply=fallback_msg,
            session_id=payload.session_id,
            provider="quota_guard",
            fallback_triggered=True,
            require_lead_capture=True,
            fallback_reason=quota_check.reason,
            latency_ms=int((time.perf_counter() - req_start) * 1000),
            quota=QuotaSnapshot(**quota_check.state.to_dict()),
            trace_id=trace_id,
        )

    try:
        repo = TenantRepository(db, tenant.id)

        # 3. Tenant-scoped RAG context retrieval + short chat history
        context_items = await retrieve_context(
            db, tenant_id=tenant.id, query=guard.sanitized_text, top_k=settings.rag_top_k
        )
        best_score = max((item["score"] for item in context_items), default=None)
        has_override_match = any(
            item.get("source_type") == "qa_override" and item["effective_score"] >= settings.rag_min_relevance_score
            for item in context_items
        )
        low_confidence = (
            not context_items
            or (best_score is not None and best_score < settings.rag_min_relevance_score and not has_override_match)
        )

        context_texts = [item["content"] for item in context_items]
        recent_rows = await repo.get_recent_messages(payload.session_id, limit=6)
        history = [{"role": m.role, "content": m.content} for m in recent_rows if m.role in ("user", "assistant")]

        system_prompt = build_rag_system_prompt(tenant.system_prompt, [] if low_confidence else context_items)

        # 4. Sequential LLM fallback chain: Cache -> Gemini -> Groq -> OpenAI/OpenRouter -> Safe Mode
        llm_chain = request.app.state.llm_chain
        llm_resp = await llm_chain.generate(
            tenant_id=str(tenant.id),
            system_prompt=system_prompt,
            user_message=guard.sanitized_text,
            context_texts=context_texts,
            history=history,
            max_tokens=settings.llm_max_output_tokens,
            temperature=settings.llm_temperature,
            trace_id=trace_id,
            tenant_telegram_chat_id=tenant.alert_telegram_chat_id,
        )

        # Check grounding marker & track unanswered questions for client dashboard
        model_marked_unknown, cleaned_reply = detect_and_strip_unanswered(llm_resp.text)
        is_unanswered = (not llm_resp.safe_mode) and (low_confidence or model_marked_unknown)
        if is_unanswered:
            reason = "no_context" if not context_items else ("low_relevance" if low_confidence else "model_unknown")
            await record_unanswered_question(
                db,
                tenant_id=tenant.id,
                question=guard.sanitized_text,
                session_id=payload.session_id,
                best_score=best_score,
                reason=reason,
                trace_id=trace_id,
            )

        # 5. Persist chat messages (user + assistant)
        await repo.add_chat_message(
            session_id=payload.session_id,
            role="user",
            content=guard.sanitized_text,
            trace_id=trace_id,
        )
        await repo.add_chat_message(
            session_id=payload.session_id,
            role="assistant",
            content=cleaned_reply,
            provider=llm_resp.provider,
            model=llm_resp.model,
            prompt_tokens=llm_resp.prompt_tokens,
            completion_tokens=llm_resp.completion_tokens,
            total_tokens=llm_resp.total_tokens,
            latency_ms=llm_resp.latency_ms,
            cached=llm_resp.cached,
            fallback_triggered=llm_resp.fallback_triggered,
            trace_id=trace_id,
        )

        # 6. Atomic unified token accounting & threshold alerts
        consumption = await atomic_consume_tokens(
            db,
            tenant.id,
            llm_resp.total_tokens,
            provider=llm_resp.provider,
            model=llm_resp.model,
            trace_id=trace_id,
        )
        await db.commit()
        await tenant_cb.record_success()

        for alert_type in consumption.alerts_to_send:
            background_tasks.add_task(
                dispatch_quota_alert,
                tenant_id=str(tenant.id),
                tenant_name=tenant.name,
                alert_type=alert_type,
                tokens_used=consumption.state.tokens_used,
                monthly_quota=consumption.state.monthly_quota,
                alert_email=tenant.alert_email,
                alert_webhook_url=tenant.alert_webhook_url,
                alert_telegram_chat_id=tenant.alert_telegram_chat_id,
                trace_id=trace_id,
            )

        sources = [] if (low_confidence or is_unanswered) else format_citations(context_items)
        fallback_reason = (
            "safe_mode"
            if llm_resp.safe_mode
            else ("unanswered" if is_unanswered else None)
        )

        return ChatResponse(
            reply=cleaned_reply,
            session_id=payload.session_id,
            provider=llm_resp.provider,
            model=llm_resp.model,
            cached=llm_resp.cached,
            fallback_triggered=llm_resp.fallback_triggered or is_unanswered,
            require_lead_capture=llm_resp.safe_mode or is_unanswered,
            fallback_reason=fallback_reason,
            latency_ms=int((time.perf_counter() - req_start) * 1000),
            usage=UsageStats(
                prompt_tokens=llm_resp.prompt_tokens,
                completion_tokens=llm_resp.completion_tokens,
                total_tokens=llm_resp.total_tokens,
            ),
            quota=QuotaSnapshot(**consumption.state.to_dict()),
            sources=sources,
            trace_id=trace_id,
        )
    except Exception:
        await db.rollback()
        await tenant_cb.record_failure()
        raise
