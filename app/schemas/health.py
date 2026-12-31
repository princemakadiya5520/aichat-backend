from typing import Any

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    status: str
    environment: str
    database: str
    pgvector: str
    llm_providers: dict[str, Any] = Field(default_factory=dict)
    timestamp: str
