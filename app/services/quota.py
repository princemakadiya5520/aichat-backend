from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Tenant
from app.db.repositories import TenantRepository


@dataclass
class QuotaState:
    monthly_quota: int
    tokens_used: int
    warned_90: bool
    exhausted_100: bool
    plan_expiry: datetime

    @property
    def remaining_tokens(self) -> int:
        return max(0, self.monthly_quota - self.tokens_used)

    @property
    def usage_percent(self) -> float:
        if self.monthly_quota <= 0:
            return 100.0
        return round((self.tokens_used / self.monthly_quota) * 100.0, 2)

    def to_dict(self) -> dict:
        return {
            "monthly_quota": self.monthly_quota,
            "tokens_used": self.tokens_used,
            "remaining_tokens": self.remaining_tokens,
            "usage_percent": self.usage_percent,
            "warned_90": self.warned_90,
            "exhausted_100": self.exhausted_100,
            "plan_expiry": self.plan_expiry.isoformat(),
        }


@dataclass
class QuotaCheckResult:
    allowed: bool
    reason: str | None  # None | plan_expired | quota_exhausted | tenant_suspended
    state: QuotaState
    alerts_to_send: list[str] = field(default_factory=list)


@dataclass
class QuotaConsumptionResult:
    state: QuotaState
    alerts_to_send: list[str] = field(default_factory=list)


def evaluate_thresholds(
    *,
    monthly_quota: int,
    tokens_used: int,
    warned_90: bool,
    exhausted_100: bool,
) -> tuple[bool, bool, list[str]]:
    """Pure state-machine transition helper for 90% warning and 100% exhaustion.

    Returns (new_warned_90, new_exhausted_100, newly_triggered_alerts).
    Guarantees each threshold fires at most once per quota cycle.
    """
    triggered: list[str] = []
    if monthly_quota <= 0:
        if not exhausted_100:
            triggered.append("exhausted_100")
        return True, True, triggered

    ratio = tokens_used / monthly_quota

    new_warned = warned_90
    new_exhausted = exhausted_100

    if ratio >= 0.90 and not warned_90:
        new_warned = True
        if ratio < 1.0:
            triggered.append("warned_90")

    if ratio >= 1.0 and not exhausted_100:
        new_exhausted = True
        triggered.append("exhausted_100")

    return new_warned, new_exhausted, triggered


def _snapshot(tenant: Tenant) -> QuotaState:
    return QuotaState(
        monthly_quota=int(tenant.monthly_quota),
        tokens_used=int(tenant.tokens_used),
        warned_90=bool(tenant.warned_90),
        exhausted_100=bool(tenant.exhausted_100),
        plan_expiry=tenant.plan_expiry,
    )


async def atomic_quota_check(
    session: AsyncSession,
    tenant_id: UUID,
    *,
    trace_id: str | None = None,
) -> QuotaCheckResult:
    """Atomically lock the tenant row and verify plan expiry + quota availability."""
    repo = TenantRepository(session, tenant_id)
    tenant = await repo.get_tenant(for_update=True)
    if tenant is None:
        raise ValueError(f"Tenant {tenant_id} not found")

    now = datetime.now(timezone.utc)
    if tenant.status != "active":
        return QuotaCheckResult(
            allowed=False,
            reason="tenant_suspended",
            state=_snapshot(tenant),
        )

    plan_expiry = tenant.plan_expiry
    if plan_expiry.tzinfo is None:
        plan_expiry = plan_expiry.replace(tzinfo=timezone.utc)

    if plan_expiry <= now:
        tenant.status = "expired"
        await repo.add_quota_event(
            event_type="plan_expired",
            delta_tokens=0,
            tokens_used_after=tenant.tokens_used,
            monthly_quota_snapshot=tenant.monthly_quota,
            details={"plan_expiry": plan_expiry.isoformat()},
            trace_id=trace_id,
        )
        await session.commit()
        return QuotaCheckResult(
            allowed=False,
            reason="plan_expired",
            state=_snapshot(tenant),
        )

    new_warned, new_exhausted, alerts = evaluate_thresholds(
        monthly_quota=tenant.monthly_quota,
        tokens_used=tenant.tokens_used,
        warned_90=tenant.warned_90,
        exhausted_100=tenant.exhausted_100,
    )

    if new_exhausted or tenant.tokens_used >= tenant.monthly_quota:
        tenant.warned_90 = new_warned
        tenant.exhausted_100 = True
        for alert_type in alerts:
            await repo.add_quota_event(
                event_type=alert_type,
                delta_tokens=0,
                tokens_used_after=tenant.tokens_used,
                monthly_quota_snapshot=tenant.monthly_quota,
                details={"source": "pre_check"},
                trace_id=trace_id,
            )
        await session.commit()
        return QuotaCheckResult(
            allowed=False,
            reason="quota_exhausted",
            state=_snapshot(tenant),
            alerts_to_send=alerts,
        )

    return QuotaCheckResult(
        allowed=True,
        reason=None,
        state=_snapshot(tenant),
        alerts_to_send=[],
    )


async def atomic_consume_tokens(
    session: AsyncSession,
    tenant_id: UUID,
    tokens: int,
    *,
    provider: str,
    model: str | None = None,
    trace_id: str | None = None,
) -> QuotaConsumptionResult:
    """Atomically increment tokens_used and evaluate 90% / 100% alert transitions."""
    repo = TenantRepository(session, tenant_id)
    tenant = await repo.get_tenant(for_update=True)
    if tenant is None:
        raise ValueError(f"Tenant {tenant_id} not found")

    delta = max(0, int(tokens))
    tenant.tokens_used = int(tenant.tokens_used) + delta

    new_warned, new_exhausted, alerts = evaluate_thresholds(
        monthly_quota=int(tenant.monthly_quota),
        tokens_used=int(tenant.tokens_used),
        warned_90=bool(tenant.warned_90),
        exhausted_100=bool(tenant.exhausted_100),
    )
    tenant.warned_90 = new_warned
    tenant.exhausted_100 = new_exhausted

    if delta > 0:
        await repo.add_quota_event(
            event_type="usage",
            delta_tokens=delta,
            tokens_used_after=tenant.tokens_used,
            monthly_quota_snapshot=tenant.monthly_quota,
            details={"provider": provider, "model": model},
            trace_id=trace_id,
        )

    for alert_type in alerts:
        await repo.add_quota_event(
            event_type=alert_type,
            delta_tokens=0,
            tokens_used_after=tenant.tokens_used,
            monthly_quota_snapshot=tenant.monthly_quota,
            details={"provider": provider, "model": model},
            trace_id=trace_id,
        )

    await session.flush()
    return QuotaConsumptionResult(state=_snapshot(tenant), alerts_to_send=alerts)
