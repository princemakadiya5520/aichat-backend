from datetime import datetime, timedelta, timezone

from app.services.billing import PLAN_DURATION_DAYS, compute_new_plan_expiry
from app.services.quota import evaluate_thresholds


def test_quota_threshold_state_machine():
    # Below 90%
    w, e, alerts = evaluate_thresholds(
        monthly_quota=1000, tokens_used=899, warned_90=False, exhausted_100=False
    )
    assert (w, e, alerts) == (False, False, [])

    # Crosses 90% -> triggers single warned_90
    w, e, alerts = evaluate_thresholds(
        monthly_quota=1000, tokens_used=900, warned_90=False, exhausted_100=False
    )
    assert (w, e, alerts) == (True, False, ["warned_90"])

    # Subsequent usage at 95% -> does NOT re-send warned_90
    w, e, alerts = evaluate_thresholds(
        monthly_quota=1000, tokens_used=950, warned_90=True, exhausted_100=False
    )
    assert (w, e, alerts) == (True, False, [])

    # Hits 100% -> triggers exhausted_100
    w, e, alerts = evaluate_thresholds(
        monthly_quota=1000, tokens_used=1000, warned_90=True, exhausted_100=False
    )
    assert (w, e, alerts) == (True, True, ["exhausted_100"])

    # Already exhausted -> does NOT re-send
    w, e, alerts = evaluate_thresholds(
        monthly_quota=1000, tokens_used=1050, warned_90=True, exhausted_100=True
    )
    assert (w, e, alerts) == (True, True, [])

    # Direct jump from 50% to 105% -> triggers only exhausted_100, sets both flags
    w, e, alerts = evaluate_thresholds(
        monthly_quota=1000, tokens_used=1050, warned_90=False, exhausted_100=False
    )
    assert (w, e, alerts) == (True, True, ["exhausted_100"])


def test_plan_expiry_extension_math():
    now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    # Expired tenant extends from now
    expired = now - timedelta(days=10)
    for code, days in PLAN_DURATION_DAYS.items():
        new_exp = compute_new_plan_expiry(expired, code, now=now)
        assert new_exp == now + timedelta(days=days)

    # Active tenant keeps remaining days
    active = now + timedelta(days=12)
    assert compute_new_plan_expiry(active, "1m", now=now) == active + timedelta(days=30)
    assert compute_new_plan_expiry(active, "1y", now=now) == active + timedelta(days=365)
