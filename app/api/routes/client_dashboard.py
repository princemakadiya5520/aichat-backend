from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthenticatedTenant, get_authenticated_tenant
from app.db.models import RetentionJob
from app.db.repositories import write_audit_log
from app.db.session import get_db

router = APIRouter(tags=["client-dashboard"])


@router.get("/usage")
async def get_tenant_usage(
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
) -> dict:
    t = auth.tenant
    quota = int(t.monthly_quota)
    used = int(t.tokens_used)
    pct = round((used / quota) * 100.0, 2) if quota > 0 else 100.0
    return {
        "tenant_id": str(t.id),
        "tenant_name": t.name,
        "monthly_quota": quota,
        "tokens_used": used,
        "remaining_tokens": max(0, quota - used),
        "usage_percent": pct,
        "warned_90": bool(t.warned_90),
        "exhausted_100": bool(t.exhausted_100),
        "plan_code": t.plan_code,
        "plan_expiry": t.plan_expiry.isoformat(),
        "retention_days": int(t.retention_days),
        "alert_email": t.alert_email,
    }


class RetentionUpdatePayload(BaseModel):
    retention_days: int | None = Field(default=None, ge=1, le=3650)
    alert_email: str | None = Field(default=None, max_length=255)


@router.get("/retention")
async def get_retention_status(
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> dict:
    t = auth.tenant
    stmt = (
        select(RetentionJob)
        .where(RetentionJob.tenant_id == t.id)
        .order_by(RetentionJob.created_at.desc())
        .limit(1)
    )
    last_job = (await db.execute(stmt)).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    created = t.created_at if t.created_at.tzinfo else t.created_at.replace(tzinfo=timezone.utc)
    cycle_day = min(int(t.retention_days), max(1, (now - created).days + 1))

    return {
        "retention_days": int(t.retention_days),
        "auto_export_enabled": bool(t.alert_webhook_url),
        "destination": "webhook" if t.alert_webhook_url else "signed_link",
        "destination_target": t.alert_webhook_url or "",
        "notify_email": t.alert_email or "ops@example.com",
        "day_83_status": "sent" if cycle_day >= 83 else "pending",
        "day_83_timestamp": (created + timedelta(days=83)).isoformat() if cycle_day >= 83 else None,
        "day_89_status": "pending",
        "day_89_timestamp": None,
        "day_90_status": "scheduled",
        "grace_period_ends_at": None,
        "last_export_url": None,
        "last_export_error": last_job.error_message if last_job and last_job.status == "failed" else None,
        "current_cycle_day": cycle_day,
    }


@router.patch("/retention")
async def update_retention_settings(
    payload: RetentionUpdatePayload,
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> dict:
    t = auth.tenant
    if payload.retention_days is not None:
        t.retention_days = payload.retention_days
    if payload.alert_email is not None:
        t.alert_email = payload.alert_email
    await write_audit_log(
        db,
        tenant_id=t.id,
        actor_type="api_key",
        actor_id=str(auth.api_key.id),
        action="retention.settings_updated",
        resource_type="tenant",
        resource_id=str(t.id),
        trace_id=auth.trace_id,
        payload={"retention_days": t.retention_days},
    )
    await db.commit()
    return await get_retention_status(auth=auth, db=db)
