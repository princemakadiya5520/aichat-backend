from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.db.models import Tenant, WebhookEvent
from app.db.repositories import TenantRepository, write_audit_log
from app.schemas.webhooks import PaymentWebhookPayload, PaymentWebhookResponse

PLAN_DURATION_DAYS: dict[str, int] = {
    "1d": 1,
    "1m": 30,
    "3m": 90,
    "6m": 180,
    "1y": 365,
}


def get_plan_quota(plan_code: str, settings: Settings | None = None) -> int:
    cfg = settings or get_settings()
    quotas = {
        "1d": cfg.plan_quota_1d,
        "1m": cfg.plan_quota_1m,
        "3m": cfg.plan_quota_3m,
        "6m": cfg.plan_quota_6m,
        "1y": cfg.plan_quota_1y,
    }
    if plan_code not in quotas:
        raise ValueError(f"Unsupported plan_code: {plan_code}")
    return quotas[plan_code]


def compute_new_plan_expiry(
    current_expiry: datetime | None,
    plan_code: str,
    now: datetime | None = None,
) -> datetime:
    """Extend plan from max(now, current_expiry) so early renewals keep remaining days."""
    if plan_code not in PLAN_DURATION_DAYS:
        raise ValueError(f"Unsupported plan_code: {plan_code}")
    ref_now = now or datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    base = ref_now
    if current_expiry is not None:
        exp = current_expiry if current_expiry.tzinfo else current_expiry.replace(tzinfo=timezone.utc)
        if exp > ref_now:
            base = exp

    return base + timedelta(days=PLAN_DURATION_DAYS[plan_code])


async def process_payment_webhook(
    session: AsyncSession,
    payload: PaymentWebhookPayload,
    *,
    raw_body_dict: dict,
    trace_id: str | None = None,
) -> PaymentWebhookResponse:
    """Idempotently process a verified payment webhook.

    On a new event_id for a valid tenant:
      - Records event in webhook_events (enforcing UNIQUE(provider, event_id))
      - Activates or extends plan_expiry (1d / 1m / 3m / 6m / 1y)
      - Resets monthly tokens_used=0, warned_90=False, exhausted_100=False
      - Writes quota_events ('quota_reset') and audit_logs
    """
    # Fast idempotency check
    existing_stmt = select(WebhookEvent).where(
        WebhookEvent.provider == payload.provider,
        WebhookEvent.event_id == payload.event_id,
    )
    if (await session.execute(existing_stmt)).scalar_one_or_none() is not None:
        return PaymentWebhookResponse(
            status="duplicate",
            event_id=payload.event_id,
            tenant_id=payload.tenant_id,
        )

    repo = TenantRepository(session, payload.tenant_id)
    tenant = await repo.get_tenant(for_update=True)
    if tenant is None:
        raise ValueError(f"Tenant {payload.tenant_id} not found")

    if payload.event_type not in {"payment.succeeded", "subscription.active", "subscription.renewed", "invoice.paid"}:
        event_row = WebhookEvent(
            tenant_id=tenant.id,
            provider=payload.provider,
            event_id=payload.event_id,
            event_type=payload.event_type,
            signature_valid=True,
            status="ignored",
            payload=raw_body_dict,
        )
        session.add(event_row)
        try:
            await session.commit()
        except IntegrityError:
            await session.rollback()
            return PaymentWebhookResponse(
                status="duplicate",
                event_id=payload.event_id,
                tenant_id=payload.tenant_id,
            )
        return PaymentWebhookResponse(
            status="ignored",
            event_id=payload.event_id,
            tenant_id=tenant.id,
        )

    event_row = WebhookEvent(
        tenant_id=tenant.id,
        provider=payload.provider,
        event_id=payload.event_id,
        event_type=payload.event_type,
        signature_valid=True,
        status="processed",
        payload=raw_body_dict,
    )
    session.add(event_row)

    new_expiry = compute_new_plan_expiry(tenant.plan_expiry, payload.plan_code)
    new_quota = payload.custom_monthly_quota or get_plan_quota(payload.plan_code)
    previous_tokens = int(tenant.tokens_used)

    tenant.status = "active"
    tenant.plan_code = payload.plan_code
    tenant.plan_expiry = new_expiry
    tenant.monthly_quota = new_quota
    tenant.tokens_used = 0
    tenant.warned_90 = False
    tenant.exhausted_100 = False

    await repo.add_quota_event(
        event_type="quota_reset",
        delta_tokens=-previous_tokens,
        tokens_used_after=0,
        monthly_quota_snapshot=new_quota,
        details={
            "event_id": payload.event_id,
            "plan_code": payload.plan_code,
            "new_plan_expiry": new_expiry.isoformat(),
        },
        trace_id=trace_id,
    )

    await write_audit_log(
        session,
        tenant_id=tenant.id,
        actor_type="webhook",
        actor_id=payload.provider,
        action="billing.plan_extended_and_quota_reset",
        resource_type="tenant",
        resource_id=str(tenant.id),
        trace_id=trace_id,
        payload={
            "event_id": payload.event_id,
            "plan_code": payload.plan_code,
            "monthly_quota": new_quota,
            "plan_expiry": new_expiry.isoformat(),
            "amount_cents": payload.amount_cents,
            "currency": payload.currency,
        },
    )

    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return PaymentWebhookResponse(
            status="duplicate",
            event_id=payload.event_id,
            tenant_id=payload.tenant_id,
        )

    return PaymentWebhookResponse(
        status="processed",
        event_id=payload.event_id,
        tenant_id=tenant.id,
        plan_code=tenant.plan_code,
        plan_expiry=tenant.plan_expiry.isoformat(),
        monthly_quota=int(tenant.monthly_quota),
        tokens_used=int(tenant.tokens_used),
    )
