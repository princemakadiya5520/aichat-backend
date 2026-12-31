import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class CrawlStartRequest(BaseModel):
    root_url: str = Field(min_length=8, max_length=1000)
    max_pages: int = Field(default=50, ge=1, le=500)
    max_text_mb: float = Field(default=10.0, gt=0.1, le=100.0)
    auto_refresh_enabled: bool = False
    refresh_interval_hours: int | None = Field(default=None, ge=1, le=720)


class CrawlSourceUpdateRequest(BaseModel):
    max_pages: int | None = Field(default=None, ge=1, le=500)
    max_text_mb: float | None = Field(default=None, gt=0.1, le=100.0)
    auto_refresh_enabled: bool | None = None
    refresh_interval_hours: int | None = Field(default=None, ge=1, le=720)


class CrawlSourceResponse(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    root_url: str
    max_pages: int
    max_text_mb: float
    auto_refresh_enabled: bool
    refresh_interval_hours: int | None = None
    status: str
    last_crawled_at: datetime | None = None
    next_crawl_at: datetime | None = None
    created_at: datetime


class IngestionJobResponse(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    crawl_source_id: uuid.UUID | None = None
    job_type: str
    status: str
    target_url: str | None = None
    pages_crawled: int = 0
    pages_skipped: int = 0
    chunks_created: int = 0
    chunks_skipped: int = 0
    chunks_deleted: int = 0
    bytes_processed: int = 0
    error_message: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime


class QAOverrideCreateRequest(BaseModel):
    question: str = Field(min_length=3, max_length=2000)
    answer: str = Field(min_length=1, max_length=8000)
    source_url: str | None = Field(default=None, max_length=1000)
    priority: int = Field(default=10, ge=1, le=100)
    is_active: bool = True


class QAOverrideUpdateRequest(BaseModel):
    question: str | None = Field(default=None, min_length=3, max_length=2000)
    answer: str | None = Field(default=None, min_length=1, max_length=8000)
    source_url: str | None = Field(default=None, max_length=1000)
    priority: int | None = Field(default=None, ge=1, le=100)
    is_active: bool | None = None


class QAOverrideResponse(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    document_id: uuid.UUID | None = None
    question: str
    answer: str
    source_url: str | None = None
    priority: int
    is_active: bool
    created_at: datetime
    updated_at: datetime


class UnansweredQuestionResponse(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    session_id: str | None = None
    question: str
    best_score: float | None = None
    reason: str
    occurrence_count: int
    status: str
    resolved_qa_override_id: uuid.UUID | None = None
    first_seen_at: datetime
    last_seen_at: datetime


class UnansweredStatusUpdateRequest(BaseModel):
    status: Literal["open", "resolved", "ignored"]


class UnansweredResolveRequest(BaseModel):
    answer: str = Field(min_length=1, max_length=8000)
    source_url: str | None = Field(default=None, max_length=1000)
    priority: int = Field(default=20, ge=1, le=100)
