import uuid
from typing import Any, Literal

from pydantic import BaseModel, Field

PlanCode = Literal["1d", "1m", "3m", "6m", "1y"]


class PaymentWebhookPayload(BaseModel):
    event_id: str = Field(min_length=1, max_length=128)
    event_type: str = Field(default="payment.succeeded", max_length=64)
    provider: str = Field(default="payment", max_length=64)
    tenant_id: uuid.UUID
    plan_code: PlanCode
    amount_cents: int | None = Field(default=None, ge=0)
    currency: str | None = Field(default="USD", max_length=10)
    custom_monthly_quota: int | None = Field(default=None, gt=0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class PaymentWebhookResponse(BaseModel):
    status: Literal["processed", "duplicate", "ignored"]
    event_id: str
    tenant_id: uuid.UUID
    plan_code: str | None = None
    plan_expiry: str | None = None
    monthly_quota: int | None = None
    tokens_used: int | None = None
