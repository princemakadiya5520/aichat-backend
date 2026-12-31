"""Pure-stdlib retry, quarantine escalation, and alert deduplication policy."""
import time
from dataclasses import dataclass, field


@dataclass
class Incident:
    incident_key: str
    error_code: str
    summary: str
    tenant_id: str | None = None
    trace_id: str | None = None
    severity: str = "WARNING"  # WARNING | CRITICAL
    metadata: dict[str, str | int | float] = field(default_factory=dict)


@dataclass
class IncidentState:
    retries: int = 0
    alerted: bool = False
    last_alert_at: float = 0.0
    quarantined: bool = False


class EscalationTracker:
    """Tracks retries per incident key and triggers Telegram alert after 2 failed retries.

    Example flow (max_retries=2):
      - Failure 1 -> retry #1 (auto-remediate, no Telegram spam yet)
      - Failure 2 -> retry #2 (auto-remediate, still trying quietly)
      - Failure 3 (after 2 failed retries) -> escalate & send concise Telegram alert
    """

    def __init__(self, *, max_retries: int = 2, alert_cooldown_seconds: float = 1800.0) -> None:
        self.max_retries = max(1, max_retries)
        self.alert_cooldown_seconds = max(60.0, alert_cooldown_seconds)
        self._states: dict[str, IncidentState] = {}

    def record_failure(
        self, incident: Incident, *, now: float | None = None
    ) -> tuple[bool, bool, int]:
        """Record a failed remediation/check attempt.

        Returns (should_auto_remediate, should_alert_telegram, retry_count).
        """
        ts = now if now is not None else time.monotonic()
        st = self._states.setdefault(incident.incident_key, IncidentState())
        st.retries += 1

        # First 2 attempts: safe auto-restart / quarantine only (keep phone quiet)
        if st.retries <= self.max_retries:
            return True, False, st.retries

        # After 2 failed retries: escalate to Telegram (respecting cooldown)
        cooldown_elapsed = (not st.alerted) or ((ts - st.last_alert_at) >= self.alert_cooldown_seconds)
        if cooldown_elapsed:
            st.alerted = True
            st.last_alert_at = ts
            return False, True, st.retries

        return False, False, st.retries

    def mark_quarantined(self, incident_key: str) -> None:
        st = self._states.setdefault(incident_key, IncidentState())
        st.quarantined = True

    def record_recovery(self, incident_key: str) -> bool:
        """Clear incident state on recovery. Returns True if an active incident cleared."""
        return self._states.pop(incident_key, None) is not None

    def get_state(self, incident_key: str) -> IncidentState | None:
        return self._states.get(incident_key)


def format_concise_telegram_alert(incident: Incident, retries: int) -> str:
    """Format a compact, solo-founder-friendly Telegram alert with key triage fields."""
    tid = incident.tenant_id or "global"
    trace = incident.trace_id or "n/a"
    lines = [
        f"[{incident.severity}] Watchdog Escalation ({retries} failed retries)",
        f"code: {incident.error_code}",
        f"tenant_id: {tid}",
        f"trace_id: {trace}",
        f"detail: {incident.summary[:220]}",
        "runbook: docs/OPS_RUNBOOK.md (5-step triage)",
    ]
    return "\n".join(lines)
