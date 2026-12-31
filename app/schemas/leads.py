import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, EmailStr, Field


class LeadCreateRequest(BaseModel):
    email: EmailStr
    name: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=64)
    company: str | None = Field(default=None, max_length=200)
    message: str | None = Field(default=None, max_length=4000)
    session_id: str | None = Field(default=None, max_length=128)
    source_reason: str = Field(default="widget", max_length=64)
    metadata: dict[str, Any] = Field(default_factory=dict)


class LeadResponse(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    email: str
    source_reason: str
    created_at: datetime


class LeadDetailResponse(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    name: str | None = None
    email: str
    phone: str | None = None
    company: str | None = None
    message: str | None = None
    session_id: str | None = None
    source_reason: str
    created_at: datetime
