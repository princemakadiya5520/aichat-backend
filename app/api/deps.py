import hmac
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


async def require_admin_key(
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
) -> None:
    settings = get_settings()
    if not x_admin_key or not hmac.compare_digest(x_admin_key.strip(), settings.admin_api_key):
        raise AuthenticationError("Invalid or missing admin key.")
