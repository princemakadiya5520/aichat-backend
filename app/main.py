import logging
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.api.routes import admin, chat, client_dashboard, documents, health, knowledge, leads, webhooks
from app.core.circuit_breaker import CircuitBreakerRegistry
from app.core.config import get_settings
from app.core.context import (
    request_method_ctx,
    request_path_ctx,
    tenant_id_ctx,
    trace_id_ctx,
)
from app.core.exceptions import AppError, RateLimitExceededError, TenantCircuitOpenError
from app.core.logging import configure_logging
from app.core.rate_limiter import TenantRateLimiter
from app.services.alerts import send_telegram_alert
from app.services.cache import TenantScopedCache
from app.services.ingestion_worker import IngestionWorkerPool
from app.services.llm_chain import LLMFallbackChain
from app.services.llm_providers import build_default_providers

logger = logging.getLogger(__name__)


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.rate_limiter = TenantRateLimiter(
            requests_per_minute=settings.rate_limit_requests_per_minute,
            redis_url=settings.redis_url,
        )
        app.state.tenant_breakers = CircuitBreakerRegistry(
            failure_threshold=settings.tenant_cb_failure_threshold,
            recovery_seconds=settings.tenant_cb_recovery_seconds,
        )
        cache = TenantScopedCache(
            ttl_seconds=settings.llm_cache_ttl_seconds,
            max_entries=settings.llm_cache_max_entries,
            redis_url=settings.redis_url,
        )
        app.state.llm_chain = LLMFallbackChain(
            providers=build_default_providers(settings),
            cache=cache,
            timeout_seconds=settings.llm_timeout_seconds,
            failure_threshold=settings.provider_cb_failure_threshold,
            recovery_seconds=settings.provider_cb_recovery_seconds,
        )
        app.state.ingestion_worker = IngestionWorkerPool(
            concurrency=settings.ingestion_worker_concurrency,
            scheduler_enabled=settings.crawl_scheduler_enabled,
            scheduler_poll_seconds=settings.crawl_scheduler_poll_seconds,
        )
        await app.state.ingestion_worker.start()
        logger.info(
            "application_started",
            extra={"app_env": settings.app_env, "llm_timeout_s": settings.llm_timeout_seconds},
        )
        yield
        await app.state.ingestion_worker.stop()
        logger.info("application_shutdown")

    is_prod = settings.app_env.lower() == "production"
    app = FastAPI(
        title=settings.app_name,
        version="1.0.0",
        lifespan=lifespan,
        # Hide interactive API docs & OpenAPI schema in production so /admin/* routes stay undisclosed.
        docs_url=None if is_prod else "/docs",
        redoc_url=None if is_prod else "/redoc",
        openapi_url=None if is_prod else "/openapi.json",
    )

    # Dashboard CORS origins come from ALLOWED_DASHBOARD_ORIGINS.
    # In production, fail closed (no wildcard fallback) if unset.
    dashboard_origins = settings.parsed_dashboard_origins()
    app.add_middleware(
        CORSMiddleware,
        allow_origins=dashboard_origins if dashboard_origins else ([] if is_prod else ["*"]),
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-Admin-Key", "X-Trace-Id"],
    )

    @app.middleware("http")
    async def body_size_limit_middleware(request: Request, call_next):
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                size = int(content_length)
            except ValueError:
                return JSONResponse(status_code=400, content={"error": {"code": "invalid_content_length", "message": "Invalid Content-Length header."}})
            path = request.url.path
            if path.startswith("/webhooks/"):
                limit = 262_144  # 256 KB
            elif "/documents" in path or "/upload" in path:
                limit = int(settings.max_upload_size_mb * 1024 * 1024) + 1_048_576
            else:
                limit = 1_048_576  # 1 MB for JSON API routes
            if size > limit:
                return JSONResponse(
                    status_code=413,
                    content={"error": {"code": "payload_too_large", "message": "Request body exceeds allowed size limit."}},
                )
        return await call_next(request)

    @app.middleware("http")
    async def observability_middleware(request: Request, call_next):
        trace_id = request.headers.get("X-Trace-Id") or str(uuid.uuid4())
        t_tok = trace_id_ctx.set(trace_id)
        ten_tok = tenant_id_ctx.set(None)
        m_tok = request_method_ctx.set(request.method)
        p_tok = request_path_ctx.set(request.url.path)
        start = time.perf_counter()

        try:
            response = await call_next(request)
            latency_ms = int((time.perf_counter() - start) * 1000)
            response.headers["X-Trace-Id"] = trace_id
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
            response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
            if is_prod:
                response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
            if request.url.path.startswith("/admin") or request.url.path.startswith(settings.api_v1_prefix):
                response.headers["Cache-Control"] = "no-store"
            logger.info(
                "http_request",
                extra={"status_code": response.status_code, "latency_ms": latency_ms},
            )
            return response
        except Exception as exc:
            latency_ms = int((time.perf_counter() - start) * 1000)
            logger.exception(
                "unhandled_exception",
                extra={"error": str(exc), "latency_ms": latency_ms},
            )
            await send_telegram_alert(
                f"Unhandled exception on {request.method} {request.url.path}: {type(exc).__name__}",
                severity="CRITICAL",
                metadata={"trace_id": trace_id, "tenant_id": tenant_id_ctx.get()},
            )
            return JSONResponse(
                status_code=500,
                headers={"X-Trace-Id": trace_id},
                content={
                    "error": {
                        "code": "internal_error",
                        "message": "An unexpected internal error occurred.",
                        "trace_id": trace_id,
                    }
                },
            )
        finally:
            trace_id_ctx.reset(t_tok)
            tenant_id_ctx.reset(ten_tok)
            request_method_ctx.reset(m_tok)
            request_path_ctx.reset(p_tok)

    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
        headers: dict[str, str] = {}
        trace_id = trace_id_ctx.get()
        if trace_id:
            headers["X-Trace-Id"] = trace_id
        if isinstance(exc, (RateLimitExceededError, TenantCircuitOpenError)):
            retry_after = exc.details.get("retry_after_seconds", 5)
            headers["Retry-After"] = str(max(1, int(round(float(retry_after)))))
        return JSONResponse(
            status_code=exc.status_code,
            headers=headers,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                    "trace_id": trace_id,
                }
            },
        )

    # Register routes
    app.include_router(health.router)
    app.include_router(webhooks.router)
    app.include_router(admin.router)
    app.include_router(admin.ops_router)
    app.include_router(chat.router, prefix=settings.api_v1_prefix)
    app.include_router(client_dashboard.router, prefix=settings.api_v1_prefix)
    app.include_router(documents.router, prefix=settings.api_v1_prefix)
    app.include_router(knowledge.router, prefix=settings.api_v1_prefix)
    app.include_router(leads.router, prefix=settings.api_v1_prefix)

    return app


app = create_app()
