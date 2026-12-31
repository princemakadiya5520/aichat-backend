from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    app_name: str = "aichat Multi-Tenant SaaS API"
    app_env: Literal["development", "staging", "production"] = "development"
    debug: bool = False
    log_level: str = "INFO"
    api_v1_prefix: str = "/v1"

    # Database (PostgreSQL + pgvector)
    database_url: str = Field(
        default="postgresql+asyncpg://postgres:postgres@localhost:5432/chatbot_saas",
        description="Async SQLAlchemy PostgreSQL connection string",
    )
    database_sync_url: str = Field(
        default="postgresql+psycopg2://postgres:postgres@localhost:5432/chatbot_saas",
        description="Sync SQLAlchemy connection string used by Alembic",
    )
    db_pool_size: int = 10
    db_max_overflow: int = 20
    db_echo: bool = False
    embedding_dimension: int = 768

    # Optional Redis for distributed cache & rate limiting
    redis_url: str | None = None

    # Auth & Security
    api_key_pepper: str = Field(
        default="change-me-in-production-min-32-chars-pepper",
        description="Server-side secret pepper for HMAC-SHA256 API key hashing",
    )
    admin_api_key: str = Field(
        default="change-me-in-production-admin-key",
        description="Internal admin API key for tenant provisioning endpoints",
    )
    payment_webhook_secret: str = Field(
        default="change-me-in-production-webhook-hmac-secret",
        description="Shared secret for POST /webhooks/payment HMAC-SHA256 verification",
    )
    webhook_max_skew_seconds: int = 300
    allow_missing_origin_in_dev: bool = True
    allowed_dashboard_origins: str = Field(
        default="",
        description="Comma-separated dashboard origins allowed by CORS (e.g. https://aichat.vercel.app,https://aichat.app). Empty allows '*' for widget embeds while per-tenant allowed_origins is enforced on API-key routes.",
    )
    max_user_message_chars: int = 2000

    def parsed_dashboard_origins(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.allowed_dashboard_origins.split(",") if o.strip()]

    # Rate Limiting (per tenant)
    rate_limit_requests_per_minute: int = 60
    rate_limit_burst: int = 15

    # Circuit Breakers
    provider_cb_failure_threshold: int = 3
    provider_cb_recovery_seconds: float = 60.0
    tenant_cb_failure_threshold: int = 5
    tenant_cb_recovery_seconds: float = 30.0

    # LLM Fallback Chain
    llm_timeout_seconds: float = 6.0
    llm_cache_ttl_seconds: int = 300
    llm_cache_max_entries: int = 1000
    llm_max_output_tokens: int = 512
    llm_temperature: float = 0.2

    # Provider 1: Google Gemini (Primary)
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-3.5-flash-lite"
    gemini_embedding_model: str = "gemini-embedding-001"
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"

    # Provider 2: Groq (Backup 1)
    groq_api_key: str | None = None
    groq_model: str = "qwen/qwen3.8-27b"
    groq_base_url: str = "https://api.groq.com/openai/v1"

    # Provider 3: OpenAI / OpenRouter (Backup 2)
    openai_api_key: str | None = None
    openai_model: str = "gpt-4o-mini"
    openai_base_url: str = "https://api.openai.com/v1"
    openrouter_api_key: str | None = None
    openrouter_model: str = "openai/gpt-4o-mini"
    openrouter_base_url: str = "https://openrouter.ai/api/v1"

    # RAG Settings
    rag_top_k: int = 5
    rag_chunk_tokens: int = 500
    rag_chunk_overlap_tokens: int = 60
    rag_chunk_size: int = 2000  # ~500 tokens fallback char cap
    rag_chunk_overlap: int = 240  # ~60 tokens overlap
    rag_min_relevance_score: float = 0.25
    rag_override_boost: float = 0.20

    # Crawler & Async Ingestion Worker
    crawl_default_max_pages: int = 50
    crawl_default_max_text_mb: float = 10.0
    crawl_request_timeout_seconds: float = 10.0
    crawl_user_agent: str = "SupportBotCrawler/1.0 (+https://example.com/bot)"
    crawl_block_private_ips: bool = True
    crawl_scheduler_enabled: bool = True
    crawl_scheduler_poll_seconds: float = 60.0
    ingestion_worker_concurrency: int = 2
    max_upload_size_mb: float = 15.0

    # Alerting
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_from_email: str = "alerts@example.com"
    smtp_use_tls: bool = True

    # Retention defaults
    default_retention_days: int = 90

    # Plan definitions (monthly token quotas)
    plan_quota_1d: int = 10_000
    plan_quota_1m: int = 250_000
    plan_quota_3m: int = 350_000
    plan_quota_6m: int = 500_000
    plan_quota_1y: int = 750_000


@lru_cache
def get_settings() -> Settings:
    return Settings()
