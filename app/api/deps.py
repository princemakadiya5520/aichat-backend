import hmac
import logging
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.context import tenant_id_ctx, trace_id_ctx
from app.core.exceptions import (
    AuthenticationError,
    OriginNotAllowedError,
    RateLimitExceededError,
    TenantCircuitOpenError,
)
from app.core.security import (
    extract_key_prefix,
    is_origin_allowed,
    verify_api_key,
)
from app.db.models import APIKey, Tenant
from app.db.repositories import lookup_active_api_keys_by_prefix, write_audit_log
from app.db.session import get_db, set_tenant_context


@dataclass
class AuthenticatedTenant:
    tenant: Tenant
    api_key: APIKey
    trace_id: str | None


def _extract_raw_api_key(
    x_api_key: str | None, authorization: str | None
) -> str | None:
    if x_api_key and x_api_key.strip():
        return x_api_key.strip()
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return None


async def get_authenticated_tenant(
    request: Request,
    db: AsyncSession = Depends(get_db),
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    authorization: str | None = Header(default=None, alias="Authorization"),
    origin: str | None = Header(default=None, alias="Origin"),
    referer: str | None = Header(default=None, alias="Referer"),
) -> AuthenticatedTenant:
    """Authenticate API key, enforce tenant origin allowlist, rate limit, and circuit breaker."""
    settings = get_settings()
    raw_key = _extract_raw_api_key(x_api_key, authorization)
    if not raw_key:
        raise AuthenticationError("Missing API key (use X-API-Key header).")

    prefix = extract_key_prefix(raw_key)
    candidates = await lookup_active_api_keys_by_prefix(db, prefix)

    matched_pair: tuple[APIKey, Tenant] | None = None
    for api_key, tenant in candidates:
        if verify_api_key(raw_key, api_key.key_hash, settings.api_key_pepper):
            matched_pair = (api_key, tenant)
            break

    if matched_pair is None:
        raise AuthenticationError("Invalid or revoked API key.")

    api_key, tenant = matched_pair
    trace_id = trace_id_ctx.get()
    tenant_id_ctx.set(str(tenant.id))

    # Bind tenant context for PostgreSQL RLS policies
    await set_tenant_context(db, tenant.id)

    # Check embed widget allowed_origins
    effective_origin = origin or referer
    allow_missing = settings.allow_missing_origin_in_dev and settings.app_env != "production"
    if not is_origin_allowed(effective_origin, list(tenant.allowed_origins or []), allow_missing=allow_missing):
        await write_audit_log(
            db,
            tenant_id=tenant.id,
            actor_type="api_key",
            actor_id=str(api_key.id),
            action="security.origin_blocked",
            ip_address=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
            trace_id=trace_id,
            payload={"origin": effective_origin},
        )
        await db.commit()
        raise OriginNotAllowedError(effective_origin)

    # Per-tenant rate limit
    rate_limiter = request.app.state.rate_limiter
    allowed, retry_after = await rate_limiter.check(str(tenant.id))
    if not allowed:
        raise RateLimitExceededError(retry_after)

    # Per-tenant circuit breaker (protects other tenants from spam/error storms)
    tenant_cb = request.app.state.tenant_breakers.get(str(tenant.id))
    cb_allowed, cb_retry = await tenant_cb.allow_request()
    if not cb_allowed:
        raise TenantCircuitOpenError(cb_retry)

    api_key.last_used_at = datetime.now(timezone.utc)
    await db.flush()

    return AuthenticatedTenant(tenant=tenant, api_key=api_key, trace_id=trace_id)


_admin_auth_logger = logging.getLogger(__name__)
_ADMIN_FAIL_WINDOW_S = 60.0
_ADMIN_MAX_FAILURES = 5
_admin_failures: dict[str, deque[float]] = defaultdict(deque)
_PLACEHOLDER_ADMIN_KEYS = {
    "",
    "replace-with-strong-admin-api-key",
    "changeme",
    "admin",
}


def _check_admin_rate_limit(client_ip: str) -> None:
    now = time.monotonic()
    q = _admin_failures[client_ip]
    while q and now - q[0] > _ADMIN_FAIL_WINDOW_S:
        q.popleft()
    if len(q) >= _ADMIN_MAX_FAILURES:
        retry_after = max(1.0, _ADMIN_FAIL_WINDOW_S - (now - q[0]))
        raise RateLimitExceededError(retry_after)


def _record_admin_failure(client_ip: str) -> None:
    now = time.monotonic()
    q = _admin_failures[client_ip]
    q.append(now)
    while q and now - q[0] > _ADMIN_FAIL_WINDOW_S:
        q.popleft()


_ip_buckets: dict[str, deque[float]] = defaultdict(deque)


def enforce_ip_rate_limit(
    request: Request,
    *,
    scope: str,
    max_requests: int,
    window_seconds: float = 60.0,
) -> None:
    """Sliding-window per-IP rate limiter for public widget endpoints (chat, leads)."""
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    client_ip = forwarded or (request.client.host if request.client else "unknown")
    key = f"{scope}:{client_ip}"
    now = time.monotonic()
    q = _ip_buckets[key]
    while q and now - q[0] > window_seconds:
        q.popleft()
    if len(q) >= max_requests:
        retry_after = max(1.0, window_seconds - (now - q[0]))
        raise RateLimitExceededError(retry_after)
    q.append(now)


async def require_admin_key(
    request: Request,
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
) -> None:
    settings = get_settings()
    client_ip = request.client.host if request.client else "unknown"
    _check_admin_rate_limit(client_ip)

    configured = (settings.admin_api_key or "").strip()
    if configured in _PLACEHOLDER_ADMIN_KEYS:
        _admin_auth_logger.error("admin_key_not_configured")
        raise AuthenticationError("Admin access is disabled until ADMIN_API_KEY is configured.")

    if settings.app_env.lower() == "production" and len(configured) < 16:
        _admin_auth_logger.error("admin_key_too_short_in_production")
        raise AuthenticationError("Admin access is disabled due to weak ADMIN_API_KEY configuration.")

    if not x_admin_key or not hmac.compare_digest(x_admin_key.strip(), configured):
        _record_admin_failure(client_ip)
        _admin_auth_logger.warning(
            "admin_auth_failed",
            extra={"client_ip": client_ip, "path": request.url.path},
        )
        raise AuthenticationError("Invalid or missing admin key.")

    # Clear recent failures for this IP after valid authentication
    _admin_failures.pop(client_ip, None)
