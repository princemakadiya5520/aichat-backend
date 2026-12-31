import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import ChatMessage, RetentionJob
from app.db.repositories import write_audit_log
from app.db.session import set_tenant_context


async def run_chat_retention_job(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    retention_days: int,
    trace_id: str | None = None,
) -> RetentionJob:
    """Delete chat_messages older than retention_days for a single tenant."""
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(days=max(1, retention_days))

    job = RetentionJob(
        tenant_id=tenant_id,
        job_type="chat_messages_purge",
        retention_days=retention_days,
        status="running",
        started_at=now,
    )
    session.add(job)
    await session.flush()

    try:
        stmt = delete(ChatMessage).where(
            ChatMessage.tenant_id == tenant_id,
            ChatMessage.created_at < cutoff,
        )
        result = await session.execute(stmt)
        deleted = int(result.rowcount or 0)
        job.status = "completed"
        job.records_deleted = deleted
        job.finished_at = datetime.now(timezone.utc)

        await write_audit_log(
            session,
            tenant_id=tenant_id,
            actor_type="system",
            action="retention.chat_messages_purged",
            resource_type="retention_job",
            resource_id=str(job.id),
            trace_id=trace_id,
            payload={"retention_days": retention_days, "records_deleted": deleted},
        )
        await session.commit()
    except Exception as exc:
        await session.rollback()
        await set_tenant_context(session, tenant_id)
        job.status = "failed"
        job.error_message = str(exc)[:1000]
        job.finished_at = datetime.now(timezone.utc)
        session.add(job)
        await session.commit()
        raise

    await session.refresh(job)
    return job
