import uuid
from datetime import datetime, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    APIKey,
    AuditLog,
    ChatMessage,
    Chunk,
    Document,
    Lead,
    QuotaEvent,
    Tenant,
)


async def write_audit_log(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    actor_type: str,
    action: str,
    actor_id: str | None = None,
    resource_type: str | None = None,
    resource_id: str | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
    trace_id: str | None = None,
    payload: dict | None = None,
) -> AuditLog:
    entry = AuditLog(
        tenant_id=tenant_id,
        actor_type=actor_type,
        actor_id=actor_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        ip_address=ip_address,
        user_agent=user_agent,
        trace_id=trace_id,
        payload=payload or {},
    )
    session.add(entry)
    return entry


class TenantRepository:
    """Strictly tenant-scoped data access helper.

    Every method binds `self.tenant_id` in its WHERE clause so cross-tenant
    reads or mutations are impossible by construction.
    """

    def __init__(self, session: AsyncSession, tenant_id: uuid.UUID) -> None:
        self.session = session
        self.tenant_id = tenant_id

    async def get_tenant(self, for_update: bool = False) -> Tenant | None:
        stmt = select(Tenant).where(Tenant.id == self.tenant_id)
        if for_update:
            stmt = stmt.with_for_update()
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_recent_messages(
        self, session_id: str, limit: int = 8
    ) -> list[ChatMessage]:
        stmt = (
            select(ChatMessage)
            .where(
                ChatMessage.tenant_id == self.tenant_id,
                ChatMessage.session_id == session_id,
            )
            .order_by(ChatMessage.created_at.desc())
            .limit(limit)
        )
        rows = list((await self.session.execute(stmt)).scalars().all())
        rows.reverse()
        return rows

    async def add_chat_message(
        self,
        *,
        session_id: str,
        role: str,
        content: str,
        provider: str | None = None,
        model: str | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        latency_ms: int | None = None,
        cached: bool = False,
        fallback_triggered: bool = False,
        trace_id: str | None = None,
    ) -> ChatMessage:
        msg = ChatMessage(
            tenant_id=self.tenant_id,
            session_id=session_id,
            role=role,
            content=content,
            provider=provider,
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            latency_ms=latency_ms,
            cached=cached,
            fallback_triggered=fallback_triggered,
            trace_id=trace_id,
        )
        self.session.add(msg)
        return msg

    async def search_similar_chunks(
        self, query_embedding: list[float], top_k: int = 4
    ) -> list[tuple[Chunk, float]]:
        distance_expr = Chunk.embedding.cosine_distance(query_embedding).label("distance")
        stmt = (
            select(Chunk, distance_expr)
            .where(Chunk.tenant_id == self.tenant_id)
            .order_by(distance_expr.asc())
            .limit(top_k)
        )
        result = await self.session.execute(stmt)
        return [(row[0], float(row[1])) for row in result.all()]

    async def list_documents(self, limit: int = 50) -> list[Document]:
        stmt = (
            select(Document)
            .where(Document.tenant_id == self.tenant_id)
            .order_by(Document.created_at.desc())
            .limit(limit)
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def delete_document(self, document_id: uuid.UUID) -> int:
        stmt = delete(Document).where(
            Document.tenant_id == self.tenant_id,
            Document.id == document_id,
        )
        result = await self.session.execute(stmt)
        return result.rowcount or 0

    async def create_lead(
        self,
        *,
        email: str,
        name: str | None = None,
        phone: str | None = None,
        company: str | None = None,
        message: str | None = None,
        session_id: str | None = None,
        source_reason: str = "widget",
        metadata: dict | None = None,
    ) -> Lead:
        lead = Lead(
            tenant_id=self.tenant_id,
            email=email,
            name=name,
            phone=phone,
            company=company,
            message=message,
            session_id=session_id,
            source_reason=source_reason,
            metadata_=metadata or {},
        )
        self.session.add(lead)
        await self.session.flush()
        return lead

    async def add_quota_event(
        self,
        *,
        event_type: str,
        delta_tokens: int,
        tokens_used_after: int,
        monthly_quota_snapshot: int,
        details: dict | None = None,
        trace_id: str | None = None,
    ) -> QuotaEvent:
        ev = QuotaEvent(
            tenant_id=self.tenant_id,
            event_type=event_type,
            delta_tokens=delta_tokens,
            tokens_used_after=tokens_used_after,
            monthly_quota_snapshot=monthly_quota_snapshot,
            details=details or {},
            trace_id=trace_id,
        )
        self.session.add(ev)
        return ev

    async def list_api_keys(self) -> list[APIKey]:
        stmt = (
            select(APIKey)
            .where(APIKey.tenant_id == self.tenant_id)
            .order_by(APIKey.created_at.desc())
        )
        return list((await self.session.execute(stmt)).scalars().all())


async def lookup_active_api_keys_by_prefix(
    session: AsyncSession, key_prefix: str
) -> list[tuple[APIKey, Tenant]]:
    """Lookup candidate active API keys by prefix with their owning tenant."""
    now = datetime.now(timezone.utc)
    stmt = (
        select(APIKey, Tenant)
        .join(Tenant, APIKey.tenant_id == Tenant.id)
        .where(
            APIKey.key_prefix == key_prefix,
            APIKey.is_active.is_(True),
            (APIKey.expires_at.is_(None) | (APIKey.expires_at > now)),
        )
    )
    return list((await session.execute(stmt)).all())
