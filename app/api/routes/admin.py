import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_admin_key
from app.core.config import get_settings
from app.core.context import tenant_id_ctx, trace_id_ctx
from app.core.security import generate_api_key, hash_api_key
from app.db.models import APIKey, AuditLog, Tenant
from app.db.repositories import write_audit_log
from app.db.session import get_db, set_tenant_context
from app.schemas.tenants import (
    APIKeyCreateRequest,
    APIKeyCreateResponse,
    TenantCreateRequest,
    TenantCreateWithKeyResponse,
    TenantResponse,
)
from app.services.billing import compute_new_plan_expiry, get_plan_quota
from app.services.retention import run_chat_retention_job

router = APIRouter(
    prefix="/admin/tenants",
    tags=["admin"],
    dependencies=[Depends(require_admin_key)],
)


@router.post("", response_model=TenantCreateWithKeyResponse, status_code=status.HTTP_201_CREATED)
async def create_tenant(
    payload: TenantCreateRequest,
    db: AsyncSession = Depends(get_db),
) -> TenantCreateWithKeyResponse:
    settings = get_settings()
    trace_id = trace_id_ctx.get()

    monthly_quota = payload.monthly_quota or get_plan_quota(payload.plan_code, settings)
    expiry = compute_new_plan_expiry(None, payload.plan_code)

    tenant = Tenant(
        name=payload.name,
        slug=payload.slug,
        status="active",
        plan_code=payload.plan_code,
        allowed_origins=payload.allowed_origins,
        system_prompt=payload.system_prompt
        or "You are a helpful website support assistant. Answer concisely using the provided context.",
        monthly_quota=monthly_quota,
        tokens_used=0,
        warned_90=False,
        exhausted_100=False,
        plan_expiry=expiry,
        alert_email=str(payload.alert_email) if payload.alert_email else None,
        alert_webhook_url=payload.alert_webhook_url,
        alert_telegram_chat_id=payload.alert_telegram_chat_id,
        retention_days=payload.retention_days,
    )
    db.add(tenant)
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Tenant slug already exists.")

    tenant_id_ctx.set(str(tenant.id))
    await set_tenant_context(db, tenant.id)

    raw_key, key_prefix = generate_api_key("live")
    api_key = APIKey(
        tenant_id=tenant.id,
        name="default",
        key_prefix=key_prefix,
        key_hash=hash_api_key(raw_key, settings.api_key_pepper),
        is_active=True,
    )
    db.add(api_key)
    await db.flush()

    await write_audit_log(
        db,
        tenant_id=tenant.id,
        actor_type="admin",
        action="tenant.created",
        resource_type="tenant",
        resource_id=str(tenant.id),
        trace_id=trace_id,
        payload={"slug": tenant.slug, "plan_code": tenant.plan_code, "monthly_quota": monthly_quota},
    )
    await db.commit()
    await db.refresh(tenant)

    return TenantCreateWithKeyResponse(
        tenant=TenantResponse(
            id=tenant.id,
            name=tenant.name,
            slug=tenant.slug,
            status=tenant.status,
            plan_code=tenant.plan_code,
            allowed_origins=list(tenant.allowed_origins or []),
            monthly_quota=tenant.monthly_quota,
            tokens_used=tenant.tokens_used,
            warned_90=tenant.warned_90,
            exhausted_100=tenant.exhausted_100,
            plan_expiry=tenant.plan_expiry,
            retention_days=tenant.retention_days,
            created_at=tenant.created_at,
        ),
        api_key=raw_key,
        api_key_prefix=key_prefix,
    )


@router.post(
    "/{tenant_id}/api-keys",
    response_model=APIKeyCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_api_key(
    tenant_id: uuid.UUID,
    payload: APIKeyCreateRequest,
    db: AsyncSession = Depends(get_db),
) -> APIKeyCreateResponse:
    settings = get_settings()
    await set_tenant_context(db, tenant_id)
    tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found.")

    raw_key, key_prefix = generate_api_key("live")
    api_key = APIKey(
        tenant_id=tenant.id,
        name=payload.name,
        key_prefix=key_prefix,
        key_hash=hash_api_key(raw_key, settings.api_key_pepper),
        is_active=True,
        expires_at=payload.expires_at,
    )
    db.add(api_key)
    await db.flush()

    await write_audit_log(
        db,
        tenant_id=tenant.id,
        actor_type="admin",
        action="api_key.created",
        resource_type="api_key",
        resource_id=str(api_key.id),
        trace_id=trace_id_ctx.get(),
        payload={"name": api_key.name, "key_prefix": key_prefix},
    )
    await db.commit()
    await db.refresh(api_key)

    return APIKeyCreateResponse(
        id=api_key.id,
        tenant_id=api_key.tenant_id,
        name=api_key.name,
        key_prefix=api_key.key_prefix,
        api_key=raw_key,
        created_at=api_key.created_at,
    )


@router.post("/{tenant_id}/retention")
async def trigger_retention_job(
    tenant_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict:
    await set_tenant_context(db, tenant_id)
    tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found.")

    job = await run_chat_retention_job(
        db,
        tenant_id=tenant.id,
        retention_days=tenant.retention_days,
        trace_id=trace_id_ctx.get(),
    )
    return {
        "job_id": str(job.id),
        "tenant_id": str(job.tenant_id),
        "status": job.status,
        "retention_days": job.retention_days,
        "records_deleted": job.records_deleted,
    }


@router.get("")
async def list_tenants(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    rows = list((await db.execute(select(Tenant).order_by(Tenant.created_at.desc()))).scalars().all())
    breakers = request.app.state.tenant_breakers.snapshots()
    out: list[dict] = []
    for t in rows:
        cb = breakers.get(str(t.id)) or {"state": "closed", "failure_count": 0}
        out.append(
            {
                "id": str(t.id),
                "name": t.name,
                "slug": t.slug,
                "status": "quarantined" if t.status == "suspended" else t.status,
                "plan_code": t.plan_code,
                "allowed_origins": list(t.allowed_origins or []),
                "monthly_quota": int(t.monthly_quota),
                "tokens_used": int(t.tokens_used),
                "warned_90": bool(t.warned_90),
                "exhausted_100": bool(t.exhausted_100),
                "circuit_state": cb["state"],
                "failure_count": cb["failure_count"],
                "retention_days": int(t.retention_days),
                "last_active_at": t.updated_at.isoformat(),
            }
        )
    return out


@router.post("/{tenant_id}/quarantine")
async def toggle_tenant_quarantine(
    tenant_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict:
    await set_tenant_context(db, tenant_id)
    tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found.")

    prev = tenant.status
    tenant.status = "active" if prev == "suspended" else "suspended"
    action = "security.tenant_released" if tenant.status == "active" else "security.tenant_quarantined"
    await write_audit_log(
        db,
        tenant_id=tenant.id,
        actor_type="admin",
        actor_id="owner_dashboard",
        action=action,
        resource_type="tenant",
        resource_id=str(tenant.id),
        trace_id=trace_id_ctx.get(),
        payload={"previous_status": prev, "new_status": tenant.status},
    )
    await db.commit()
    return {
        "tenant_id": str(tenant.id),
        "status": "quarantined" if tenant.status == "suspended" else tenant.status,
    }


@router.post("/{tenant_id}/reset-breaker")
async def reset_tenant_circuit_breaker(
    tenant_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    await set_tenant_context(db, tenant_id)
    tenant = (await db.execute(select(Tenant).where(Tenant.id == tenant_id))).scalar_one_or_none()
    if tenant is None:
        raise HTTPException(status_code=404, detail="Tenant not found.")
    cb = request.app.state.tenant_breakers.get(str(tenant_id))
    prev_fails = cb.snapshot().failure_count
    await cb.reset()
    await write_audit_log(
        db,
        tenant_id=tenant.id,
        actor_type="admin",
        actor_id="owner_dashboard",
        action="security.tenant_circuit_reset",
        resource_type="tenant",
        resource_id=str(tenant.id),
        trace_id=trace_id_ctx.get(),
        payload={"previous_failures": prev_fails},
    )
    await db.commit()
    return {"tenant_id": str(tenant_id), "circuit_state": "closed", "failure_count": 0}


ops_router = APIRouter(
    prefix="/admin",
    tags=["admin"],
    dependencies=[Depends(require_admin_key)],
)


@ops_router.post("/providers/{provider_name}/reset-breaker")
async def reset_provider_circuit_breaker(provider_name: str, request: Request) -> dict:
    breaker = request.app.state.llm_chain.breakers.get(provider_name)
    if breaker is None:
        raise HTTPException(status_code=404, detail=f"Unknown provider '{provider_name}'.")
    await breaker.reset()
    return {"provider": provider_name, "circuit_state": "closed", "failure_count": 0}


@ops_router.get("/audit-logs")
async def list_audit_logs(
    limit: int = Query(default=100, ge=1, le=500),
    db: AsyncSession = Depends(get_db),
) -> list[dict]:
    stmt = (
        select(AuditLog, Tenant.name)
        .join(Tenant, AuditLog.tenant_id == Tenant.id)
        .order_by(AuditLog.created_at.desc())
        .limit(limit)
    )
    rows = (await db.execute(stmt)).all()
    return [
        {
            "id": str(log.id),
            "tenant_id": str(log.tenant_id),
            "tenant_name": tenant_name,
            "actor_type": log.actor_type,
            "actor_id": log.actor_id,
            "action": log.action,
            "resource_type": log.resource_type,
            "trace_id": log.trace_id,
            "payload": log.payload or {},
            "created_at": log.created_at.isoformat(),
        }
        for log, tenant_name in rows
    ]
