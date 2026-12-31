import uuid
from datetime import datetime, timedelta, timezone

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    status,
)
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthenticatedTenant, get_authenticated_tenant
from app.core.config import get_settings
from app.db.models import CrawlSource, Document, IngestionJob, QAOverride, UnansweredQuestion
from app.db.repositories import write_audit_log
from app.db.session import get_db
from app.schemas.knowledge import (
    CrawlSourceResponse,
    CrawlSourceUpdateRequest,
    CrawlStartRequest,
    IngestionJobResponse,
    QAOverrideCreateRequest,
    QAOverrideResponse,
    QAOverrideUpdateRequest,
    UnansweredQuestionResponse,
    UnansweredResolveRequest,
    UnansweredStatusUpdateRequest,
)
from app.services.crawler import is_safe_public_url, normalize_url
from app.services.ingestion_worker import IngestionTask
from app.services.rag import upsert_document_with_chunks

router = APIRouter(prefix="/knowledge", tags=["knowledge"])


def _source_to_response(src: CrawlSource) -> CrawlSourceResponse:
    return CrawlSourceResponse(
        id=src.id,
        tenant_id=src.tenant_id,
        root_url=src.root_url,
        max_pages=src.max_pages,
        max_text_mb=src.max_text_mb,
        auto_refresh_enabled=src.auto_refresh_enabled,
        refresh_interval_hours=src.refresh_interval_hours,
        status=src.status,
        last_crawled_at=src.last_crawled_at,
        next_crawl_at=src.next_crawl_at,
        created_at=src.created_at,
    )


def _job_to_response(job: IngestionJob) -> IngestionJobResponse:
    return IngestionJobResponse(
        id=job.id,
        tenant_id=job.tenant_id,
        crawl_source_id=job.crawl_source_id,
        job_type=job.job_type,
        status=job.status,
        target_url=job.target_url,
        pages_crawled=job.pages_crawled,
        pages_skipped=job.pages_skipped,
        chunks_created=job.chunks_created,
        chunks_skipped=job.chunks_skipped,
        chunks_deleted=job.chunks_deleted,
        bytes_processed=job.bytes_processed,
        error_message=job.error_message,
        started_at=job.started_at,
        finished_at=job.finished_at,
        created_at=job.created_at,
    )


def _override_to_response(ov: QAOverride) -> QAOverrideResponse:
    return QAOverrideResponse(
        id=ov.id,
        tenant_id=ov.tenant_id,
        document_id=ov.document_id,
        question=ov.question,
        answer=ov.answer,
        source_url=ov.source_url,
        priority=ov.priority,
        is_active=ov.is_active,
        created_at=ov.created_at,
        updated_at=ov.updated_at,
    )


def _unanswered_to_response(row: UnansweredQuestion) -> UnansweredQuestionResponse:
    return UnansweredQuestionResponse(
        id=row.id,
        tenant_id=row.tenant_id,
        session_id=row.session_id,
        question=row.question,
        best_score=row.best_score,
        reason=row.reason,
        occurrence_count=row.occurrence_count,
        status=row.status,
        resolved_qa_override_id=row.resolved_qa_override_id,
        first_seen_at=row.first_seen_at,
        last_seen_at=row.last_seen_at,
    )


async def _sync_override_document(
    db: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    override: QAOverride,
) -> None:
    """Mirror an active Approved Q&A Override into documents/chunks for vector retrieval."""
    if not override.is_active:
        if override.document_id is not None:
            await db.execute(
                delete(Document).where(
                    Document.tenant_id == tenant_id,
                    Document.id == override.document_id,
                )
            )
            override.document_id = None
        return

    content = f"Q: {override.question}\nA: {override.answer}"
    canonical_url = override.source_url or f"qa-override://{override.id}"
    stats = await upsert_document_with_chunks(
        db,
        tenant_id=tenant_id,
        title=f"Approved Q&A: {override.question[:200]}",
        content=content,
        source_url=canonical_url,
        source_type="qa_override",
        metadata={"qa_override_id": str(override.id), "priority": override.priority},
    )
    override.document_id = stats.document.id


async def _read_upload_bounded(upload: UploadFile, max_mb: float) -> bytes:
    max_bytes = int(max(0.5, max_mb) * 1024 * 1024)
    data = await upload.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=f"Upload exceeds {max_mb} MB limit.",
        )
    if not data:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    return data


# --- Website Crawl Sources & 1-Click Re-Crawl ---

@router.post("/crawl", response_model=IngestionJobResponse, status_code=status.HTTP_202_ACCEPTED)
async def start_website_crawl(
    payload: CrawlStartRequest,
    request: Request,
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> IngestionJobResponse:
    settings = get_settings()
    normalized = normalize_url(payload.root_url)
    if not normalized:
        raise HTTPException(status_code=400, detail="Invalid HTTP(S) root_url.")
    if settings.crawl_block_private_ips and not is_safe_public_url(normalized):
        raise HTTPException(status_code=400, detail="Target URL is not permitted by SSRF policy.")

    stmt = select(CrawlSource).where(
        CrawlSource.tenant_id == auth.tenant.id,
        CrawlSource.root_url == normalized,
    )
    source = (await db.execute(stmt)).scalar_one_or_none()
    now = datetime.now(timezone.utc)

    if source is None:
        next_at = (
            now + timedelta(hours=payload.refresh_interval_hours)
            if payload.auto_refresh_enabled and payload.refresh_interval_hours
            else None
        )
        source = CrawlSource(
            tenant_id=auth.tenant.id,
            root_url=normalized,
            max_pages=payload.max_pages,
            max_text_mb=payload.max_text_mb,
            auto_refresh_enabled=payload.auto_refresh_enabled,
            refresh_interval_hours=payload.refresh_interval_hours,
            status="queued",
            next_crawl_at=next_at,
        )
        db.add(source)
        await db.flush()
    else:
        source.max_pages = payload.max_pages
        source.max_text_mb = payload.max_text_mb
        source.auto_refresh_enabled = payload.auto_refresh_enabled
        source.refresh_interval_hours = payload.refresh_interval_hours
        source.status = "queued"
        source.next_crawl_at = (
            now + timedelta(hours=payload.refresh_interval_hours)
            if payload.auto_refresh_enabled and payload.refresh_interval_hours
            else None
        )

    job = IngestionJob(
        tenant_id=auth.tenant.id,
        crawl_source_id=source.id,
        job_type="website_crawl",
        status="queued",
        target_url=normalized,
    )
    db.add(job)
    await db.flush()

    await write_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type="api_key",
        actor_id=str(auth.api_key.id),
        action="knowledge.crawl_queued",
        resource_type="crawl_source",
        resource_id=str(source.id),
        trace_id=auth.trace_id,
        payload={"root_url": normalized, "max_pages": payload.max_pages, "max_text_mb": payload.max_text_mb},
    )
    await db.commit()
    await db.refresh(job)

    await request.app.state.ingestion_worker.enqueue(
        IngestionTask(
            job_id=job.id,
            tenant_id=auth.tenant.id,
            job_type="website_crawl",
            trace_id=auth.trace_id,
            crawl_source_id=source.id,
            target_url=normalized,
            max_pages=payload.max_pages,
            max_text_mb=payload.max_text_mb,
        )
    )
    return _job_to_response(job)


@router.get("/sources", response_model=list[CrawlSourceResponse])
async def list_crawl_sources(
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> list[CrawlSourceResponse]:
    stmt = (
        select(CrawlSource)
        .where(CrawlSource.tenant_id == auth.tenant.id)
        .order_by(CrawlSource.created_at.desc())
    )
    rows = list((await db.execute(stmt)).scalars().all())
    return [_source_to_response(r) for r in rows]


@router.post(
    "/sources/{source_id}/recrawl",
    response_model=IngestionJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def recrawl_source(
    source_id: uuid.UUID,
    request: Request,
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> IngestionJobResponse:
    """1-click re-crawl that skips unchanged chunks and prunes stale pages."""
    stmt = select(CrawlSource).where(
        CrawlSource.tenant_id == auth.tenant.id,
        CrawlSource.id == source_id,
    )
    source = (await db.execute(stmt)).scalar_one_or_none()
    if source is None:
        raise HTTPException(status_code=404, detail="Crawl source not found.")

    source.status = "queued"
    job = IngestionJob(
        tenant_id=auth.tenant.id,
        crawl_source_id=source.id,
        job_type="website_crawl",
        status="queued",
        target_url=source.root_url,
    )
    db.add(job)
    await db.flush()

    await write_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type="api_key",
        actor_id=str(auth.api_key.id),
        action="knowledge.recrawl_triggered",
        resource_type="crawl_source",
        resource_id=str(source.id),
        trace_id=auth.trace_id,
    )
    await db.commit()
    await db.refresh(job)

    await request.app.state.ingestion_worker.enqueue(
        IngestionTask(
            job_id=job.id,
            tenant_id=auth.tenant.id,
            job_type="website_crawl",
            trace_id=auth.trace_id,
            crawl_source_id=source.id,
            target_url=source.root_url,
            max_pages=source.max_pages,
            max_text_mb=source.max_text_mb,
        )
    )
    return _job_to_response(job)


@router.patch("/sources/{source_id}", response_model=CrawlSourceResponse)
async def update_crawl_source(
    source_id: uuid.UUID,
    payload: CrawlSourceUpdateRequest,
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> CrawlSourceResponse:
    stmt = select(CrawlSource).where(
        CrawlSource.tenant_id == auth.tenant.id,
        CrawlSource.id == source_id,
    )
    source = (await db.execute(stmt)).scalar_one_or_none()
    if source is None:
        raise HTTPException(status_code=404, detail="Crawl source not found.")

    if payload.max_pages is not None:
        source.max_pages = payload.max_pages
    if payload.max_text_mb is not None:
        source.max_text_mb = payload.max_text_mb
    if payload.refresh_interval_hours is not None:
        source.refresh_interval_hours = payload.refresh_interval_hours
    if payload.auto_refresh_enabled is not None:
        source.auto_refresh_enabled = payload.auto_refresh_enabled

    if source.auto_refresh_enabled and source.refresh_interval_hours:
        source.next_crawl_at = datetime.now(timezone.utc) + timedelta(
            hours=int(source.refresh_interval_hours)
        )
    elif not source.auto_refresh_enabled:
        source.next_crawl_at = None

    await db.commit()
    await db.refresh(source)
    return _source_to_response(source)


@router.delete("/sources/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_crawl_source(
    source_id: uuid.UUID,
    purge_documents: bool = Query(default=True),
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> None:
    stmt = select(CrawlSource).where(
        CrawlSource.tenant_id == auth.tenant.id,
        CrawlSource.id == source_id,
    )
    source = (await db.execute(stmt)).scalar_one_or_none()
    if source is None:
        raise HTTPException(status_code=404, detail="Crawl source not found.")

    if purge_documents:
        await db.execute(
            delete(Document).where(
                Document.tenant_id == auth.tenant.id,
                Document.crawl_source_id == source.id,
            )
        )
    await db.delete(source)
    await write_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type="api_key",
        actor_id=str(auth.api_key.id),
        action="knowledge.source_deleted",
        resource_type="crawl_source",
        resource_id=str(source_id),
        trace_id=auth.trace_id,
        payload={"purge_documents": purge_documents},
    )
    await db.commit()


# --- Ingestion Job Status ---

@router.get("/jobs", response_model=list[IngestionJobResponse])
async def list_ingestion_jobs(
    limit: int = Query(default=50, ge=1, le=200),
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> list[IngestionJobResponse]:
    stmt = (
        select(IngestionJob)
        .where(IngestionJob.tenant_id == auth.tenant.id)
        .order_by(IngestionJob.created_at.desc())
        .limit(limit)
    )
    rows = list((await db.execute(stmt)).scalars().all())
    return [_job_to_response(r) for r in rows]


@router.get("/jobs/{job_id}", response_model=IngestionJobResponse)
async def get_ingestion_job(
    job_id: uuid.UUID,
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> IngestionJobResponse:
    stmt = select(IngestionJob).where(
        IngestionJob.tenant_id == auth.tenant.id,
        IngestionJob.id == job_id,
    )
    job = (await db.execute(stmt)).scalar_one_or_none()
    if job is None:
        raise HTTPException(status_code=404, detail="Ingestion job not found.")
    return _job_to_response(job)


# --- Async PDF / TXT / FAQ Uploads ---

@router.post("/upload/pdf", response_model=IngestionJobResponse, status_code=status.HTTP_202_ACCEPTED)
async def upload_pdf(
    request: Request,
    file: UploadFile = File(...),
    title: str | None = Form(default=None),
    source_url: str | None = Form(default=None),
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> IngestionJobResponse:
    settings = get_settings()
    data = await _read_upload_bounded(file, settings.max_upload_size_mb)
    job = IngestionJob(
        tenant_id=auth.tenant.id,
        job_type="pdf_upload",
        status="queued",
        target_url=source_url,
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)

    await request.app.state.ingestion_worker.enqueue(
        IngestionTask(
            job_id=job.id,
            tenant_id=auth.tenant.id,
            job_type="pdf_upload",
            trace_id=auth.trace_id,
            target_url=source_url,
            filename=file.filename or "upload.pdf",
            title=title,
            raw_bytes=data,
        )
    )
    return _job_to_response(job)


@router.post("/upload/txt", response_model=IngestionJobResponse, status_code=status.HTTP_202_ACCEPTED)
async def upload_txt(
    request: Request,
    file: UploadFile = File(...),
    title: str | None = Form(default=None),
    source_url: str | None = Form(default=None),
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> IngestionJobResponse:
    settings = get_settings()
    data = await _read_upload_bounded(file, settings.max_upload_size_mb)
    job = IngestionJob(
        tenant_id=auth.tenant.id,
        job_type="txt_upload",
        status="queued",
        target_url=source_url,
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)

    await request.app.state.ingestion_worker.enqueue(
        IngestionTask(
            job_id=job.id,
            tenant_id=auth.tenant.id,
            job_type="txt_upload",
            trace_id=auth.trace_id,
            target_url=source_url,
            filename=file.filename or "upload.txt",
            title=title,
            raw_bytes=data,
        )
    )
    return _job_to_response(job)


@router.post("/upload/faq", response_model=IngestionJobResponse, status_code=status.HTTP_202_ACCEPTED)
async def upload_faq(
    request: Request,
    file: UploadFile = File(...),
    title: str | None = Form(default=None),
    source_url: str | None = Form(default=None),
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> IngestionJobResponse:
    settings = get_settings()
    data = await _read_upload_bounded(file, settings.max_upload_size_mb)
    job = IngestionJob(
        tenant_id=auth.tenant.id,
        job_type="faq_upload",
        status="queued",
        target_url=source_url,
    )
    db.add(job)
    await db.commit()
    await db.refresh(job)

    await request.app.state.ingestion_worker.enqueue(
        IngestionTask(
            job_id=job.id,
            tenant_id=auth.tenant.id,
            job_type="faq_upload",
            trace_id=auth.trace_id,
            target_url=source_url,
            filename=file.filename or "faq.json",
            title=title,
            raw_bytes=data,
        )
    )
    return _job_to_response(job)


# --- Manual Approved Q&A Overrides ---

@router.get("/qa-overrides", response_model=list[QAOverrideResponse])
async def list_qa_overrides(
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> list[QAOverrideResponse]:
    stmt = (
        select(QAOverride)
        .where(QAOverride.tenant_id == auth.tenant.id)
        .order_by(QAOverride.priority.desc(), QAOverride.updated_at.desc())
    )
    rows = list((await db.execute(stmt)).scalars().all())
    return [_override_to_response(r) for r in rows]


@router.post("/qa-overrides", response_model=QAOverrideResponse, status_code=status.HTTP_201_CREATED)
async def create_qa_override(
    payload: QAOverrideCreateRequest,
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> QAOverrideResponse:
    ov = QAOverride(
        tenant_id=auth.tenant.id,
        question=payload.question.strip(),
        answer=payload.answer.strip(),
        source_url=payload.source_url,
        priority=payload.priority,
        is_active=payload.is_active,
    )
    db.add(ov)
    await db.flush()
    await _sync_override_document(db, tenant_id=auth.tenant.id, override=ov)

    await write_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type="api_key",
        actor_id=str(auth.api_key.id),
        action="knowledge.qa_override_created",
        resource_type="qa_override",
        resource_id=str(ov.id),
        trace_id=auth.trace_id,
    )
    await db.commit()
    await db.refresh(ov)
    return _override_to_response(ov)


@router.put("/qa-overrides/{override_id}", response_model=QAOverrideResponse)
async def update_qa_override(
    override_id: uuid.UUID,
    payload: QAOverrideUpdateRequest,
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> QAOverrideResponse:
    stmt = select(QAOverride).where(
        QAOverride.tenant_id == auth.tenant.id,
        QAOverride.id == override_id,
    )
    ov = (await db.execute(stmt)).scalar_one_or_none()
    if ov is None:
        raise HTTPException(status_code=404, detail="Q&A override not found.")

    if payload.question is not None:
        ov.question = payload.question.strip()
    if payload.answer is not None:
        ov.answer = payload.answer.strip()
    if payload.source_url is not None:
        ov.source_url = payload.source_url
    if payload.priority is not None:
        ov.priority = payload.priority
    if payload.is_active is not None:
        ov.is_active = payload.is_active

    await _sync_override_document(db, tenant_id=auth.tenant.id, override=ov)
    await write_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type="api_key",
        actor_id=str(auth.api_key.id),
        action="knowledge.qa_override_updated",
        resource_type="qa_override",
        resource_id=str(ov.id),
        trace_id=auth.trace_id,
    )
    await db.commit()
    await db.refresh(ov)
    return _override_to_response(ov)


@router.delete("/qa-overrides/{override_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_qa_override(
    override_id: uuid.UUID,
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> None:
    stmt = select(QAOverride).where(
        QAOverride.tenant_id == auth.tenant.id,
        QAOverride.id == override_id,
    )
    ov = (await db.execute(stmt)).scalar_one_or_none()
    if ov is None:
        raise HTTPException(status_code=404, detail="Q&A override not found.")

    if ov.document_id is not None:
        await db.execute(
            delete(Document).where(
                Document.tenant_id == auth.tenant.id,
                Document.id == ov.document_id,
            )
        )
    await db.delete(ov)
    await write_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type="api_key",
        actor_id=str(auth.api_key.id),
        action="knowledge.qa_override_deleted",
        resource_type="qa_override",
        resource_id=str(override_id),
        trace_id=auth.trace_id,
    )
    await db.commit()


# --- Unanswered Questions Dashboard ---

@router.get("/unanswered", response_model=list[UnansweredQuestionResponse])
async def list_unanswered_questions(
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> list[UnansweredQuestionResponse]:
    stmt = select(UnansweredQuestion).where(UnansweredQuestion.tenant_id == auth.tenant.id)
    if status_filter:
        stmt = stmt.where(UnansweredQuestion.status == status_filter)
    stmt = stmt.order_by(
        UnansweredQuestion.occurrence_count.desc(),
        UnansweredQuestion.last_seen_at.desc(),
    ).limit(limit)
    rows = list((await db.execute(stmt)).scalars().all())
    return [_unanswered_to_response(r) for r in rows]


@router.post("/unanswered/{question_id}/resolve", response_model=QAOverrideResponse)
async def resolve_unanswered_with_override(
    question_id: uuid.UUID,
    payload: UnansweredResolveRequest,
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> QAOverrideResponse:
    """1-click convert an unanswered dashboard question into an Approved Q&A Override."""
    stmt = select(UnansweredQuestion).where(
        UnansweredQuestion.tenant_id == auth.tenant.id,
        UnansweredQuestion.id == question_id,
    )
    uq = (await db.execute(stmt)).scalar_one_or_none()
    if uq is None:
        raise HTTPException(status_code=404, detail="Unanswered question not found.")

    ov = QAOverride(
        tenant_id=auth.tenant.id,
        question=uq.question,
        answer=payload.answer.strip(),
        source_url=payload.source_url,
        priority=payload.priority,
        is_active=True,
    )
    db.add(ov)
    await db.flush()
    await _sync_override_document(db, tenant_id=auth.tenant.id, override=ov)

    uq.status = "resolved"
    uq.resolved_qa_override_id = ov.id

    await write_audit_log(
        db,
        tenant_id=auth.tenant.id,
        actor_type="api_key",
        actor_id=str(auth.api_key.id),
        action="knowledge.unanswered_resolved",
        resource_type="unanswered_question",
        resource_id=str(uq.id),
        trace_id=auth.trace_id,
        payload={"qa_override_id": str(ov.id)},
    )
    await db.commit()
    await db.refresh(ov)
    return _override_to_response(ov)


@router.patch("/unanswered/{question_id}", response_model=UnansweredQuestionResponse)
async def update_unanswered_status(
    question_id: uuid.UUID,
    payload: UnansweredStatusUpdateRequest,
    auth: AuthenticatedTenant = Depends(get_authenticated_tenant),
    db: AsyncSession = Depends(get_db),
) -> UnansweredQuestionResponse:
    stmt = select(UnansweredQuestion).where(
        UnansweredQuestion.tenant_id == auth.tenant.id,
        UnansweredQuestion.id == question_id,
    )
    uq = (await db.execute(stmt)).scalar_one_or_none()
    if uq is None:
        raise HTTPException(status_code=404, detail="Unanswered question not found.")
    uq.status = payload.status
    await db.commit()
    await db.refresh(uq)
    return _unanswered_to_response(uq)
