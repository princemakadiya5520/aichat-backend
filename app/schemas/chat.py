from typing import Any
from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=4000)
    metadata: dict[str, Any] = Field(default_factory=dict)


class UsageStats(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


class QuotaSnapshot(BaseModel):
    monthly_quota: int
    tokens_used: int
    remaining_tokens: int
    usage_percent: float
    warned_90: bool
    exhausted_100: bool
    plan_expiry: str


class ChatResponse(BaseModel):
    reply: str
    session_id: str
    provider: str
    model: str | None = None
    cached: bool = False
    fallback_triggered: bool = False
    require_lead_capture: bool = False
    fallback_reason: str | None = None  # quota_exhausted | plan_expired | safe_mode | unanswered
    latency_ms: int = 0
    usage: UsageStats = Field(default_factory=UsageStats)
    quota: QuotaSnapshot | None = None
    sources: list[dict[str, Any]] = Field(default_factory=list)
    trace_id: str | None = None
