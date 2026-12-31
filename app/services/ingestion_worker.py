import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select

from app.core.config import get_settings
from app.core.context import tenant_id_ctx, trace_id_ctx
from app.db.models import CrawlSource, IngestionJob
from app.db.repositories import write_audit_log
from app.db.session import AsyncSessionLocal, set_tenant_context
from app.services.crawler import crawl_website
from app.services.parsers import (
    format_faq_pairs_as_text,
    parse_faq_bytes,
    parse_pdf_bytes,
    parse_txt_bytes,
)
from app.services.rag import remove_stale_crawled_documents, upsert_document_with_chunks

logger = logging.getLogger(__name__)


@dataclass
class IngestionTask:
    job_id: uuid.UUID
    tenant_id: uuid.UUID
    job_type: str  # website_crawl | pdf_upload | txt_upload | faq_upload
    trace_id: str | None = None
    crawl_source_id: uuid.UUID | None = None
    target_url: str | None = None
    max_pages: int = 50
    max_text_mb: float = 10.0
    filename: str | None = None
    title: str | None = None
    raw_bytes: bytes = b""
    metadata: dict[str, Any] = field(default_factory=dict)


class IngestionWorkerPool:
    """Async background ingestion worker & scheduled re-crawl dispatcher.

    Decouples expensive crawling, PDF parsing, and embedding generation from
    live chat requests so widget latency is never impacted.
    """

    def __init__(
        self,
        *,
        concurrency: int = 2,
        scheduler_enabled: bool = True,
        scheduler_poll_seconds: float = 60.0,
    ) -> None:
        self.concurrency = max(1, concurrency)
        self.scheduler_enabled = scheduler_enabled
        self.scheduler_poll_seconds = max(5.0, scheduler_poll_seconds)
        self._queue: asyncio.Queue[IngestionTask] = asyncio.Queue()
        self._workers: list[asyncio.Task[None]] = []
        self._scheduler_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    async def start(self) -> None:
        self._stop_event.clear()
        for idx in range(self.concurrency):
            self._workers.append(
                asyncio.create_task(self._worker_loop(idx), name=f"ingestion-worker-{idx}")
            )
        if self.scheduler_enabled:
            self._scheduler_task = asyncio.create_task(
                self._scheduler_loop(), name="crawl-refresh-scheduler"
            )
        logger.info(
            "ingestion_worker_pool_started",
            extra={"concurrency": self.concurrency, "scheduler_enabled": self.scheduler_enabled},
        )

    async def stop(self) -> None:
        self._stop_event.set()
        tasks = list(self._workers)
        if self._scheduler_task is not None:
            tasks.append(self._scheduler_task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._workers.clear()
        self._scheduler_task = None
        logger.info("ingestion_worker_pool_stopped")

    async def enqueue(self, task: IngestionTask) -> None:
        await self._queue.put(task)

    def queue_size(self) -> int:
        return self._queue.qsize()

    async def _worker_loop(self, worker_id: int) -> None:
        while not self._stop_event.is_set():
            try:
                task = await self._queue.get()
            except asyncio.CancelledError:
                break

            t_tok = trace_id_ctx.set(task.trace_id)
            ten_tok = tenant_id_ctx.set(str(task.tenant_id))
            try:
                await self._execute_task(task)
            except Exception as exc:
                logger.exception(
                    "ingestion_worker_unhandled_error",
                    extra={"worker_id": worker_id, "job_id": str(task.job_id), "error": str(exc)},
                )
            finally:
                trace_id_ctx.reset(t_tok)
                tenant_id_ctx.reset(ten_tok)
                self._queue.task_done()

    async def _scheduler_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.sleep(self.scheduler_poll_seconds)
                await self.enqueue_due_scheduled_crawls()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.error("crawl_scheduler_error", extra={"error": str(exc)})

    async def enqueue_due_scheduled_crawls(self) -> int:
        """Find crawl_sources due for auto-refresh and queue background re-crawl jobs."""
        now = datetime.now(timezone.utc)
        enqueued = 0
        async with AsyncSessionLocal() as session:
            stmt = select(CrawlSource).where(
                CrawlSource.auto_refresh_enabled.is_(True),
                CrawlSource.refresh_interval_hours.is_not(None),
                CrawlSource.status.notin_(("queued", "running")),
                CrawlSource.next_crawl_at.is_not(None),
                CrawlSource.next_crawl_at <= now,
            )
            due_sources = list((await session.execute(stmt)).scalars().all())
            for src in due_sources:
                await set_tenant_context(session, src.tenant_id)
                job = IngestionJob(
                    tenant_id=src.tenant_id,
                    crawl_source_id=src.id,
                    job_type="website_crawl",
                    status="queued",
                    target_url=src.root_url,
                )
                session.add(job)
                src.status = "queued"
                src.next_crawl_at = now + timedelta(hours=int(src.refresh_interval_hours or 24))
                await session.flush()

                await self.enqueue(
                    IngestionTask(
                        job_id=job.id,
                        tenant_id=src.tenant_id,
                        job_type="website_crawl",
                        crawl_source_id=src.id,
                        target_url=src.root_url,
                        max_pages=src.max_pages,
                        max_text_mb=src.max_text_mb,
                    )
                )
                enqueued += 1
            if enqueued:
                await session.commit()
                logger.info("scheduled_recrawls_enqueued", extra={"count": enqueued})
        return enqueued

    async def _execute_task(self, task: IngestionTask) -> None:
        settings = get_settings()
        now = datetime.now(timezone.utc)

        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, task.tenant_id)
            job = (
                await session.execute(
                    select(IngestionJob).where(
                        IngestionJob.tenant_id == task.tenant_id,
                        IngestionJob.id == task.job_id,
                    )
                )
            ).scalar_one_or_none()
            if job is None:
                return

            job.status = "running"
            job.started_at = now

            source: CrawlSource | None = None
            if task.crawl_source_id is not None:
                source = (
                    await session.execute(
                        select(CrawlSource).where(
                            CrawlSource.tenant_id == task.tenant_id,
                            CrawlSource.id == task.crawl_source_id,
                        )
                    )
                ).scalar_one_or_none()
                if source is not None:
                    source.status = "running"
            await session.commit()

        try:
            if task.job_type == "website_crawl":
                await self._run_website_crawl(task, settings)
            elif task.job_type == "pdf_upload":
                await self._run_file_upload(task, source_type="pdf")
            elif task.job_type == "txt_upload":
                await self._run_file_upload(task, source_type="txt")
            elif task.job_type == "faq_upload":
                await self._run_faq_upload(task)
            else:
                raise ValueError(f"Unsupported ingestion job_type: {task.job_type}")
        except Exception as exc:
            await self._mark_failed(task, str(exc))

    async def _run_website_crawl(self, task: IngestionTask, settings) -> None:
        if not task.target_url:
            raise ValueError("Missing target_url for website_crawl job.")

        crawl_res = await crawl_website(
            task.target_url,
            max_pages=task.max_pages,
            max_text_mb=task.max_text_mb,
            request_timeout_seconds=settings.crawl_request_timeout_seconds,
            user_agent=settings.crawl_user_agent,
            block_private_ips=settings.crawl_block_private_ips,
        )

        chunks_created = 0
        chunks_skipped = 0
        chunks_deleted = 0
        seen_urls: set[str] = set()

        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, task.tenant_id)

            for page in crawl_res.pages:
                seen_urls.add(page.url)
                stats = await upsert_document_with_chunks(
                    session,
                    tenant_id=task.tenant_id,
                    title=page.title or page.url,
                    content=page.text,
                    source_url=page.url,
                    source_type="website",
                    crawl_source_id=task.crawl_source_id,
                    metadata={"crawl_source_id": str(task.crawl_source_id) if task.crawl_source_id else None},
                )
                chunks_created += stats.chunks_created
                chunks_skipped += stats.chunks_skipped
                chunks_deleted += stats.chunks_deleted

            # Cleanup stale pages/chunks deleted from the client's website
            if task.crawl_source_id is not None and seen_urls:
                chunks_deleted += await remove_stale_crawled_documents(
                    session,
                    tenant_id=task.tenant_id,
                    crawl_source_id=task.crawl_source_id,
                    seen_urls=seen_urls,
                )

            finished = datetime.now(timezone.utc)
            job = (
                await session.execute(
                    select(IngestionJob).where(
                        IngestionJob.tenant_id == task.tenant_id,
                        IngestionJob.id == task.job_id,
                    )
                )
            ).scalar_one()
            job.status = "completed"
            job.pages_crawled = len(crawl_res.pages)
            job.pages_skipped = crawl_res.skipped_urls
            job.chunks_created = chunks_created
            job.chunks_skipped = chunks_skipped
            job.chunks_deleted = chunks_deleted
            job.bytes_processed = crawl_res.total_text_bytes
            job.finished_at = finished
            if crawl_res.errors:
                job.error_message = "; ".join(crawl_res.errors[:10])[:1000]

            if task.crawl_source_id is not None:
                source = (
                    await session.execute(
                        select(CrawlSource).where(
                            CrawlSource.tenant_id == task.tenant_id,
                            CrawlSource.id == task.crawl_source_id,
                        )
                    )
                ).scalar_one_or_none()
                if source is not None:
                    source.status = "completed"
                    source.last_crawled_at = finished
                    if source.auto_refresh_enabled and source.refresh_interval_hours:
                        source.next_crawl_at = finished + timedelta(hours=int(source.refresh_interval_hours))

            await write_audit_log(
                session,
                tenant_id=task.tenant_id,
                actor_type="system",
                action="knowledge.crawl_completed",
                resource_type="ingestion_job",
                resource_id=str(task.job_id),
                trace_id=task.trace_id,
                payload={
                    "root_url": task.target_url,
                    "pages_crawled": len(crawl_res.pages),
                    "chunks_created": chunks_created,
                    "chunks_skipped": chunks_skipped,
                    "chunks_deleted": chunks_deleted,
                },
            )
            await session.commit()

    async def _run_file_upload(self, task: IngestionTask, *, source_type: str) -> None:
        if source_type == "pdf":
            extracted = await asyncio.to_thread(parse_pdf_bytes, task.raw_bytes)
        else:
            extracted = parse_txt_bytes(task.raw_bytes)

        if not extracted.strip():
            raise ValueError(f"No readable text extracted from {source_type.upper()} upload.")

        title = task.title or task.filename or f"{source_type.upper()} Document"
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, task.tenant_id)
            stats = await upsert_document_with_chunks(
                session,
                tenant_id=task.tenant_id,
                title=title,
                content=extracted,
                source_url=task.target_url,
                source_type=source_type,
                metadata={"filename": task.filename, **task.metadata},
            )
            job = (
                await session.execute(
                    select(IngestionJob).where(
                        IngestionJob.tenant_id == task.tenant_id,
                        IngestionJob.id == task.job_id,
                    )
                )
            ).scalar_one()
            job.status = "completed"
            job.pages_crawled = 1
            job.chunks_created = stats.chunks_created
            job.chunks_skipped = stats.chunks_skipped
            job.chunks_deleted = stats.chunks_deleted
            job.bytes_processed = len(task.raw_bytes)
            job.finished_at = datetime.now(timezone.utc)

            await write_audit_log(
                session,
                tenant_id=task.tenant_id,
                actor_type="system",
                action=f"knowledge.{source_type}_ingested",
                resource_type="ingestion_job",
                resource_id=str(task.job_id),
                trace_id=task.trace_id,
                payload={"title": title, "chunks_created": stats.chunks_created},
            )
            await session.commit()

    async def _run_faq_upload(self, task: IngestionTask) -> None:
        pairs = parse_faq_bytes(task.raw_bytes, filename=task.filename or "")
        if not pairs:
            raise ValueError("No valid Q&A pairs found in FAQ upload.")

        content = format_faq_pairs_as_text(pairs)
        title = task.title or task.filename or "FAQ Knowledge Base"

        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, task.tenant_id)
            stats = await upsert_document_with_chunks(
                session,
                tenant_id=task.tenant_id,
                title=title,
                content=content,
                source_url=task.target_url,
                source_type="faq",
                metadata={"faq_count": len(pairs), "filename": task.filename, **task.metadata},
            )
            job = (
                await session.execute(
                    select(IngestionJob).where(
                        IngestionJob.tenant_id == task.tenant_id,
                        IngestionJob.id == task.job_id,
                    )
                )
            ).scalar_one()
            job.status = "completed"
            job.pages_crawled = len(pairs)
            job.chunks_created = stats.chunks_created
            job.chunks_skipped = stats.chunks_skipped
            job.chunks_deleted = stats.chunks_deleted
            job.bytes_processed = len(task.raw_bytes)
            job.finished_at = datetime.now(timezone.utc)

            await write_audit_log(
                session,
                tenant_id=task.tenant_id,
                actor_type="system",
                action="knowledge.faq_ingested",
                resource_type="ingestion_job",
                resource_id=str(task.job_id),
                trace_id=task.trace_id,
                payload={"faq_count": len(pairs), "chunks_created": stats.chunks_created},
            )
            await session.commit()

    async def _mark_failed(self, task: IngestionTask, error_message: str) -> None:
        logger.error(
            "ingestion_job_failed",
            extra={"tenant_id": str(task.tenant_id), "job_id": str(task.job_id), "error": error_message},
        )
        async with AsyncSessionLocal() as session:
            await set_tenant_context(session, task.tenant_id)
            job = (
                await session.execute(
                    select(IngestionJob).where(
                        IngestionJob.tenant_id == task.tenant_id,
                        IngestionJob.id == task.job_id,
                    )
                )
            ).scalar_one_or_none()
            if job is not None:
                job.status = "failed"
                job.error_message = error_message[:1000]
                job.finished_at = datetime.now(timezone.utc)
            if task.crawl_source_id is not None:
                source = (
                    await session.execute(
                        select(CrawlSource).where(
                            CrawlSource.tenant_id == task.tenant_id,
                            CrawlSource.id == task.crawl_source_id,
                        )
                    )
                ).scalar_one_or_none()
                if source is not None:
                    source.status = "failed"
            await session.commit()
