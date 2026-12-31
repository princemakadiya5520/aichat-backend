from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthenticatedTenant, enforce_ip_rate_limit, get_authenticated_tenant
from app.db.models import Lead
from app.db.repositories import TenantRepository, write_audit_log
from app.db.session import get_db
from app.schemas.leads import LeadCreateRequest, LeadDetailResponse, LeadResponse

router = APIRouter(prefix="/leads", tags=["leads"])


@router.get("", response_model=list[LeadDetailResponse])
async def list_leads(
    limit: int = Query(default=100, ge=1, le=500),
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> list[LeadDetailResponse]:
    stmt = (
        select(Lead)
        .where(Lead.tenant_id == auth.tenant.id)
        .order_by(Lead.created_at.desc())
        .limit(limit)
    )
    rows = list((await db.execute(stmt)).scalars().all())
    return [
        LeadDetailResponse(
            id=r.id,
            tenant_id=r.tenant_id,
            name=r.name,
            email=r.email,
            phone=r.phone,
            company=r.company,
            message=r.message,
            session_id=r.session_id,
            source_reason=r.source_reason,
            created_at=r.created_at,
        )
        for r in rows
    ]


@router.post("", response_model=LeadResponse, status_code=status.HTTP_201_CREATED)
async def capture_lead(
    payload: LeadCreateRequest,
    request: Request,
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> LeadResponse:
    enforce_ip_rate_limit(request, scope="leads", max_requests=10, window_seconds=60.0)
    repo = TenantRepository(db, auth.tenant.id)
    lead = await repo.create_lead(
        email=str(payload.email),
        name=payload.name,
        phone=payload.phone,
        company=payload.company,
        message=payload.message,
        session_id=payload.session_id,
        source_reason=payload.source_reason,
        metadata=payload.metadata,
    )
    await write_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type="widget_user",
        actor_id=payload.session_id,
        action="lead.captured",
        resource_type="lead",
        resource_id=str(lead.id),
        trace_id=auth.trace_id,
        payload={"source_reason": lead.source_reason},
    )
    await db.commit()
    await db.refresh(lead)
    return LeadResponse(
        id=lead.id,
        tenant_id=lead.tenant_id,
        email=lead.email,
        source_reason=lead.source_reason,
        created_at=lead.created_at,
    )
