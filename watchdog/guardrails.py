"""Hard safety guardrails for automated Watchdog / Security AI actions.

Guarantees that automated agents NEVER execute destructive database deletes,
billing refunds, or API key/secret rotations without explicit human approval.
"""
import re


class GuardrailViolationError(PermissionError):
    """Raised when an automated worker attempts a forbidden or unapproved action."""

    def __init__(self, action: str, reason: str) -> None:
        super().__init__(f"GUARDRAIL BLOCKED '{action}': {reason}")
        self.action = action
        self.reason = reason


# Actions the watchdog is permitted to run autonomously.
ALLOWED_AUTO_ACTIONS: frozenset[str] = frozenset(
    {
        "log_incident",
        "notify_telegram",
        "quarantine_tenant",
        "mark_stuck_job_failed",
        "request_service_restart_hook",
        "reset_provider_circuit_breaker",
    }
)

# Actions strictly requiring explicit human sign-off (NEVER auto-executed).
HUMAN_APPROVAL_REQUIRED_ACTIONS: frozenset[str] = frozenset(
    {
        "db_delete",
        "drop_table",
        "truncate_table",
        "purge_tenant_data",
        "delete_documents",
        "delete_leads",
        "issue_refund",
        "cancel_subscription",
        "modify_billing",
        "reset_quota_manually",
        "rotate_api_key",
        "revoke_all_keys",
        "rotate_webhook_secret",
        "rotate_admin_key",
    }
)

_DESTRUCTIVE_SQL_RE = re.compile(
    r"\b(DELETE\s+FROM|DROP\s+TABLE|DROP\s+DATABASE|TRUNCATE\s+TABLE?|ALTER\s+TABLE\s+.+\s+DROP|GRANT\s+ALL)\b",
    re.IGNORECASE,
)


def assert_safe_action(
    action: str,
    *,
    human_approved: bool = False,
    approval_ref: str | None = None,
) -> None:
    """Enforce allowlist/denylist before executing any automated action.

    Even if a human flips `human_approved=True`, a non-empty `approval_ref`
    (e.g. ticket ID or Telegram confirmation code) is required for auditability.
    """
    normalized = action.strip().lower()

    if normalized in HUMAN_APPROVAL_REQUIRED_ACTIONS:
        if not human_approved or not (approval_ref and approval_ref.strip()):
            raise GuardrailViolationError(
                normalized,
                "Requires explicit human approval with a non-empty approval_ref.",
            )
        return

    if normalized not in ALLOWED_AUTO_ACTIONS:
        raise GuardrailViolationError(
            normalized,
            "Action is not in ALLOWED_AUTO_ACTIONS (fail-closed policy).",
        )


def assert_sql_safe(sql: str, *, human_approved: bool = False) -> None:
    """Block destructive SQL statements from automated watchdog execution."""
    if human_approved:
        return
    match = _DESTRUCTIVE_SQL_RE.search(sql)
    if match:
        raise GuardrailViolationError(
            "sql_execution",
            f"Destructive SQL keyword '{match.group(1)}' is blocked without human approval.",
        )
