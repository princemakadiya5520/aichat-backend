import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, EmailStr, Field

PlanCode = Literal["1d", "1m", "3m", "6m", "1y"]


class TenantCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    slug: str = Field(min_length=2, max_length=100, pattern=r"^[a-z0-9-]+$")
    plan_code: PlanCode = "1m"
    allowed_origins: list[str] = Field(default_factory=list)
    system_prompt: str | None = None
    monthly_quota: int | None = Field(default=None, gt=0)
    alert_email: EmailStr | None = None
    alert_webhook_url: str | None = Field(default=None, max_length=500)
    alert_telegram_chat_id: str | None = Field(default=None, max_length=64)
    retention_days: int = Field(default=90, ge=1, le=3650)


class TenantResponse(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    status: str
    plan_code: str
    allowed_origins: list[str]
    monthly_quota: int
    tokens_used: int
    warned_90: bool
    exhausted_100: bool
    plan_expiry: datetime
    retention_days: int
    created_at: datetime


class TenantCreateWithKeyResponse(BaseModel):
    tenant: TenantResponse
    api_key: str
    api_key_prefix: str


class APIKeyCreateRequest(BaseModel):
    name: str = Field(default="widget", min_length=1, max_length=120)
    expires_at: datetime | None = None


class APIKeyCreateResponse(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    name: str
    key_prefix: str
    api_key: str
    created_at: datetime
