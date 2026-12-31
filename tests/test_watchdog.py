from watchdog.guardrails import (
    GuardrailViolationError,
    assert_safe_action,
    assert_sql_safe,
)
from watchdog.policy import EscalationTracker, Incident, format_concise_telegram_alert


def test_guardrails_allow_safe_actions_and_block_destructive_actions():
    # Allowed autonomous actions pass without human approval
    assert_safe_action("log_incident")
    assert_safe_action("notify_telegram")
    assert_safe_action("quarantine_tenant")
    assert_safe_action("mark_stuck_job_failed")
    assert_safe_action("request_service_restart_hook")

    # Destructive DB deletes, refunds, and key rotations MUST fail without human approval
    for forbidden in (
        "db_delete",
        "drop_table",
        "truncate_table",
        "purge_tenant_data",
        "issue_refund",
        "cancel_subscription",
        "rotate_api_key",
        "revoke_all_keys",
        "rotate_webhook_secret",
        "unknown_random_action",
    ):
        try:
            assert_safe_action(forbidden)
            raise AssertionError(f"Expected GuardrailViolationError for {forbidden}")
        except GuardrailViolationError:
            pass

    # Human approval without approval_ref is still blocked
    try:
        assert_safe_action("issue_refund", human_approved=True, approval_ref="")
        raise AssertionError("Expected GuardrailViolationError without approval_ref")
    except GuardrailViolationError:
        pass

    # Explicit human approval WITH approval_ref is permitted
    assert_safe_action("issue_refund", human_approved=True, approval_ref="TICKET-42")
    assert_safe_action("rotate_api_key", human_approved=True, approval_ref="TG-CONFIRM-99")


def test_sql_guardrail_blocks_destructive_sql():
    assert_sql_safe("SELECT 1")
    assert_sql_safe("UPDATE tenants SET status = 'suspended' WHERE id = :tid")

    for bad_sql in (
        "DELETE FROM chat_messages WHERE tenant_id = :tid",
        "DROP TABLE leads",
        "TRUNCATE TABLE audit_logs",
    ):
        try:
            assert_sql_safe(bad_sql)
            raise AssertionError(f"Expected GuardrailViolationError for SQL: {bad_sql}")
        except GuardrailViolationError:
            pass


def test_escalation_alerts_after_2_failed_retries_and_resets_on_recovery():
    tracker = EscalationTracker(max_retries=2, alert_cooldown_seconds=1800.0)
    inc = Incident(
        incident_key="tenant_spike:t-123",
        error_code="TENANT_ERROR_SPIKE",
        summary="9 security events in 5m",
        tenant_id="t-123",
        trace_id="tr-abc999",
        severity="CRITICAL",
    )

    # Retry 1: auto-remediate quietly, no Telegram alert
    assert tracker.record_failure(inc, now=100.0) == (True, False, 1)
    # Retry 2: auto-remediate quietly, no Telegram alert
    assert tracker.record_failure(inc, now=400.0) == (True, False, 2)
    # After 2 failed retries: escalate & send Telegram alert!
    assert tracker.record_failure(inc, now=700.0) == (False, True, 3)
    # Cooldown prevents spam on immediate next cycle
    assert tracker.record_failure(inc, now=1000.0) == (False, False, 4)
    # Alert repeats once cooldown expires
    assert tracker.record_failure(inc, now=2600.0) == (False, True, 5)

    # Alert formatting includes tenant_id, error_code, and trace_id
    text = format_concise_telegram_alert(inc, retries=3)
    assert "tenant_id: t-123" in text
    assert "code: TENANT_ERROR_SPIKE" in text
    assert "trace_id: tr-abc999" in text

    # Recovery resets counter cleanly
    assert tracker.record_recovery("tenant_spike:t-123") is True
    assert tracker.record_failure(inc, now=3000.0) == (True, False, 1)


def test_telegram_ops_bot_owner_only_and_fix_hints():
    from watchdog.telegram_bot import (
        format_help_message,
        get_fix_hint,
        is_authorized_chat,
    )

    assert is_authorized_chat(7782087958, "7782087958") is True
    assert is_authorized_chat("7782087958", "7782087958") is True
    assert is_authorized_chat(1111111111, "7782087958") is False
    assert is_authorized_chat(None, "7782087958") is False
    assert is_authorized_chat("7782087958", "") is False

    help_text = format_help_message()
    for cmd in ("/health", "/tenants", "/errors", "/jobs", "/leads"):
        assert cmd in help_text

    assert "allowed_origins" in get_fix_hint("security.origin_blocked")
    assert "Re-crawl" in get_fix_hint("ingestion.job_failed")
    assert "PostgreSQL" in get_fix_hint("DB_UNREACHABLE")
