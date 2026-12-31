"""Lightweight Watchdog / Security AI Worker (runs every 5 minutes).

Checks:
  1. GET /health (API responsiveness, DB, pgvector, LLM provider circuit states)
  2. Direct PostgreSQL connectivity (SELECT 1)
  3. Per-tenant error-rate spikes over the last 5 minutes (audit_logs & safe_mode)
  4. Stuck ingestion jobs (queued/running longer than WATCHDOG_STUCK_JOB_MINUTES)

Safe Auto-Actions (guarded by watchdog/guardrails.py):
  - Quarantines failing tenants (sets status='suspended' + writes audit log)
  - Marks stuck ingestion jobs as 'failed' so workers never wedge
  - Optional webhook restart hook (POST WATCHDOG_RESTART_HOOK_URL)
  - After 2 failed retries, sends ONE concise Telegram alert containing
    tenant_id, error_code, and trace_id.

Usage:
  python -m watchdog.worker           # Runs every 5 minutes forever
  python -m watchdog.worker --once    # Runs a single check cycle and exits
"""
import argparse
import asyncio
import json
import logging
import os
import sys
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone

try:
    import httpx
except ImportError:  # pragma: no cover - stdlib urllib fallback
    httpx = None  # type: ignore[assignment]

try:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
except ImportError:  # pragma: no cover - allow running /health-only watchdog without DB libs
    text = None  # type: ignore[assignment]
    AsyncSession = object  # type: ignore[assignment,misc]
    async_sessionmaker = None  # type: ignore[assignment]
    create_async_engine = None  # type: ignore[assignment]

from watchdog.guardrails import assert_safe_action, assert_sql_safe
from watchdog.policy import EscalationTracker, Incident, format_concise_telegram_alert


def _configure_json_logging() -> logging.Logger:
    logger = logging.getLogger("watchdog")
    logger.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.handlers.clear()
    logger.addHandler(handler)
    return logger


logger = _configure_json_logging()


def _log(level: str, event: str, **fields) -> None:
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "logger": "watchdog",
        "event": event,
        **fields,
    }
    print(json.dumps(payload, default=str), flush=True)


def _load_dotenv_if_present(path: str = ".env") -> None:
    """Minimal stdlib .env loader (never overwrites existing environment variables)."""
    if not os.path.isfile(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value
    except OSError:
        return


class WatchdogConfig:
    def __init__(self) -> None:
        _load_dotenv_if_present()
        self.api_base_url = os.getenv("WATCHDOG_API_URL", "http://localhost:8000").rstrip("/")
        self.database_url = os.getenv(
            "DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/chatbot_saas"
        )
        self.interval_seconds = int(os.getenv("WATCHDOG_INTERVAL_SECONDS", "300"))  # 5 min
        self.error_spike_threshold = int(os.getenv("WATCHDOG_ERROR_SPIKE_THRESHOLD", "5"))
        self.stuck_job_minutes = int(os.getenv("WATCHDOG_STUCK_JOB_MINUTES", "20"))
        self.max_retries = int(os.getenv("WATCHDOG_MAX_RETRIES", "2"))
        self.alert_cooldown_seconds = float(os.getenv("WATCHDOG_ALERT_COOLDOWN_SECONDS", "1800"))
        self.telegram_bot_token = os.getenv("TELEGRAM_BOT_TOKEN") or None
        self.telegram_chat_id = os.getenv("TELEGRAM_CHAT_ID") or None
        self.restart_hook_url = os.getenv("WATCHDOG_RESTART_HOOK_URL") or None


def _stdlib_http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    json_body: dict | None = None,
    timeout: float = 6.0,
) -> tuple[int, str]:
    data = json.dumps(json_body).encode("utf-8") if json_body is not None else None
    req_headers = {"Accept": "application/json", **(headers or {})}
    if data is not None:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.getcode()), resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        return int(exc.code), body


class WatchdogWorker:
    def __init__(self, config: WatchdogConfig | None = None) -> None:
        self.cfg = config or WatchdogConfig()
        self.tracker = EscalationTracker(
            max_retries=self.cfg.max_retries,
            alert_cooldown_seconds=self.cfg.alert_cooldown_seconds,
        )
        if create_async_engine is not None and async_sessionmaker is not None:
            self.engine = create_async_engine(
                self.cfg.database_url, pool_pre_ping=True, pool_size=2, max_overflow=2
            )
            self.session_factory = async_sessionmaker(
                self.engine, class_=AsyncSession, expire_on_commit=False
            )
        else:
            self.engine = None
            self.session_factory = None
            _log(
                "WARNING",
                "db_checks_disabled_missing_sqlalchemy",
                hint="Run 'pip install -r requirements.txt' in a .venv to enable DB, spike, and stuck-job checks.",
            )

    async def close(self) -> None:
        if self.engine is not None:
            await self.engine.dispose()

    async def _http_get_json(self, url: str, headers: dict[str, str]) -> tuple[int, dict]:
        if httpx is not None:
            async with httpx.AsyncClient(timeout=httpx.Timeout(6.0)) as client:
                resp = await client.get(url, headers=headers)
                return resp.status_code, (resp.json() if resp.status_code == 200 else {})
        code, raw = await asyncio.to_thread(_stdlib_http_request, "GET", url, headers=headers)
        data = json.loads(raw) if code == 200 and raw else {}
        return code, data

    async def _http_post_json(self, url: str, payload: dict) -> int:
        if httpx is not None:
            async with httpx.AsyncClient(timeout=httpx.Timeout(6.0)) as client:
                resp = await client.post(url, json=payload)
                return resp.status_code
        code, _ = await asyncio.to_thread(_stdlib_http_request, "POST", url, json_body=payload)
        return code

    async def send_telegram(self, text_body: str, trace_id: str | None = None) -> bool:
        assert_safe_action("notify_telegram")
        if not self.cfg.telegram_bot_token or not self.cfg.telegram_chat_id:
            _log("WARNING", "telegram_unconfigured", trace_id=trace_id, preview=text_body)
            return False

        url = f"https://api.telegram.org/bot{self.cfg.telegram_bot_token}/sendMessage"
        try:
            status_code = await self._http_post_json(
                url,
                {
                    "chat_id": self.cfg.telegram_chat_id,
                    "text": text_body[:4000],
                    "disable_web_page_preview": True,
                },
            )
            return status_code < 400
        except Exception as exc:
            _log("ERROR", "telegram_send_failed", error=str(exc), trace_id=trace_id)
            return False

    async def trigger_restart_hook(self, reason: str, trace_id: str) -> bool:
        """Optional non-destructive restart hook (e.g. Render/Railway/Fly deploy hook)."""
        assert_safe_action("request_service_restart_hook")
        if not self.cfg.restart_hook_url:
            _log("INFO", "restart_hook_not_configured", reason=reason, trace_id=trace_id)
            return False
        try:
            status_code = await self._http_post_json(
                self.cfg.restart_hook_url,
                {"reason": reason, "trace_id": trace_id, "source": "watchdog"},
            )
            _log("INFO", "restart_hook_called", status_code=status_code, trace_id=trace_id)
            return status_code < 400
        except Exception as exc:
            _log("ERROR", "restart_hook_failed", error=str(exc), trace_id=trace_id)
            return False

    async def quarantine_tenant(self, session: AsyncSession, tenant_id: str, reason: str, trace_id: str) -> bool:
        """Safely suspend a failing tenant (never deletes data or rotates keys)."""
        assert_safe_action("quarantine_tenant")
        update_sql = "UPDATE tenants SET status = 'suspended', updated_at = NOW() WHERE id = :tid AND status = 'active'"
        assert_sql_safe(update_sql)
        try:
            await session.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"), {"tid": tenant_id})
            res = await session.execute(text(update_sql), {"tid": tenant_id})
            await session.execute(
                text(
                    "INSERT INTO audit_logs (id, tenant_id, actor_type, actor_id, action, resource_type, resource_id, trace_id, payload) "
                    "VALUES (:id, :tid, 'system', 'watchdog', 'security.tenant_quarantined', 'tenant', :tid_str, :trace_id, CAST(:payload AS jsonb))"
                ),
                {
                    "id": str(uuid.uuid4()),
                    "tid": tenant_id,
                    "tid_str": tenant_id,
                    "trace_id": trace_id,
                    "payload": json.dumps({"reason": reason, "auto_action": "quarantine_tenant"}),
                },
            )
            await session.commit()
            changed = (res.rowcount or 0) > 0
            _log("WARNING", "tenant_quarantined", tenant_id=tenant_id, changed=changed, reason=reason, trace_id=trace_id)
            return True
        except Exception as exc:
            await session.rollback()
            _log("ERROR", "tenant_quarantine_failed", tenant_id=tenant_id, error=str(exc), trace_id=trace_id)
            return False

    async def mark_stuck_job_failed(self, session: AsyncSession, job_id: str, tenant_id: str, trace_id: str) -> bool:
        assert_safe_action("mark_stuck_job_failed")
        sql = (
            "UPDATE ingestion_jobs SET status = 'failed', "
            "error_message = 'Watchdog timeout: job exceeded max runtime', finished_at = NOW() "
            "WHERE id = :job_id AND tenant_id = :tid AND status IN ('queued', 'running')"
        )
        assert_sql_safe(sql)
        try:
            await session.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"), {"tid": tenant_id})
            await session.execute(text(sql), {"job_id": job_id, "tid": tenant_id})
            await session.commit()
            _log("WARNING", "stuck_job_marked_failed", job_id=job_id, tenant_id=tenant_id, trace_id=trace_id)
            return True
        except Exception as exc:
            await session.rollback()
            _log("ERROR", "mark_stuck_job_failed_error", job_id=job_id, error=str(exc), trace_id=trace_id)
            return False

    async def _handle_incident(
        self,
        incident: Incident,
        *,
        remediate_fn=None,
    ) -> None:
        should_remediate, should_alert, retries = self.tracker.record_failure(incident)
        _log(
            "WARNING",
            "watchdog_incident_detected",
            incident_key=incident.incident_key,
            error_code=incident.error_code,
            tenant_id=incident.tenant_id,
            trace_id=incident.trace_id,
            retry=retries,
            will_remediate=should_remediate,
            will_alert=should_alert,
        )

        if should_remediate and remediate_fn is not None:
            try:
                await remediate_fn()
            except Exception as exc:
                _log("ERROR", "remediation_failed", incident_key=incident.incident_key, error=str(exc))

        if should_alert:
            alert_msg = format_concise_telegram_alert(incident, retries)
            await self.send_telegram(alert_msg, trace_id=incident.trace_id)

    async def check_health_endpoint(self, trace_id: str) -> list[Incident]:
        incidents: list[Incident] = []
        url = f"{self.cfg.api_base_url}/health"
        try:
            status_code, data = await self._http_get_json(url, headers={"X-Trace-Id": trace_id})
            if status_code != 200:
                incidents.append(
                    Incident(
                        incident_key="api:health",
                        error_code=f"HEALTH_HTTP_{status_code}",
                        summary=f"/health returned HTTP {status_code}",
                        trace_id=trace_id,
                        severity="CRITICAL",
                    )
                )
            else:
                self.tracker.record_recovery("api:health")
                if data.get("status") != "healthy":
                    incidents.append(
                        Incident(
                            incident_key="api:degraded",
                            error_code="API_DEGRADED",
                            summary=f"status={data.get('status')} pgvector={data.get('pgvector')}",
                            trace_id=trace_id,
                            severity="WARNING",
                        )
                    )
                else:
                    self.tracker.record_recovery("api:degraded")

                providers = data.get("llm_providers") or {}
                open_providers = [k for k, v in providers.items() if v.get("circuit_state") == "open"]
                if open_providers:
                    incidents.append(
                        Incident(
                            incident_key="llm:circuits_open",
                            error_code="LLM_CIRCUIT_OPEN",
                            summary=f"Open LLM circuit breakers: {', '.join(open_providers)}",
                            trace_id=trace_id,
                            severity="WARNING",
                        )
                    )
                else:
                    self.tracker.record_recovery("llm:circuits_open")
        except Exception as exc:
            incidents.append(
                Incident(
                    incident_key="api:health",
                    error_code="HEALTH_UNREACHABLE",
                    summary=f"Failed to reach {url}: {type(exc).__name__}",
                    trace_id=trace_id,
                    severity="CRITICAL",
                )
            )
        return incidents

    async def check_db_and_tenants(self, trace_id: str) -> None:
        if self.session_factory is None or text is None:
            _log("INFO", "db_checks_skipped", reason="sqlalchemy_not_installed", trace_id=trace_id)
            return

        cutoff_errors = datetime.now(timezone.utc) - timedelta(minutes=5)
        cutoff_stuck = datetime.now(timezone.utc) - timedelta(minutes=self.cfg.stuck_job_minutes)

        async with self.session_factory() as session:
            # 2. DB connectivity
            try:
                await session.execute(text("SELECT 1"))
                self.tracker.record_recovery("db:connectivity")
            except Exception as exc:
                await self._handle_incident(
                    Incident(
                        incident_key="db:connectivity",
                        error_code="DB_UNREACHABLE",
                        summary=f"PostgreSQL SELECT 1 failed: {type(exc).__name__}",
                        trace_id=trace_id,
                        severity="CRITICAL",
                    ),
                    remediate_fn=lambda: self.trigger_restart_hook("db_connectivity", trace_id),
                )
                return

            # 3. Per-tenant error-rate spikes (last 5 min)
            spike_sql = (
                "SELECT tenant_id::text, COUNT(*) AS cnt, MAX(trace_id) AS last_trace "
                "FROM audit_logs "
                "WHERE created_at >= :since "
                "  AND (action LIKE 'security.%' OR action LIKE '%.failed') "
                "GROUP BY tenant_id "
                "HAVING COUNT(*) >= :threshold"
            )
            assert_sql_safe(spike_sql)
            try:
                rows = (
                    await session.execute(
                        text(spike_sql),
                        {"since": cutoff_errors, "threshold": self.cfg.error_spike_threshold},
                    )
                ).all()
                seen_spike_keys: set[str] = set()
                for tenant_id, count, last_trace in rows:
                    key = f"tenant_spike:{tenant_id}"
                    seen_spike_keys.add(key)
                    inc = Incident(
                        incident_key=key,
                        error_code="TENANT_ERROR_SPIKE",
                        summary=f"{count} security/error events in last 5m",
                        tenant_id=tenant_id,
                        trace_id=last_trace or trace_id,
                        severity="CRITICAL",
                    )
                    await self._handle_incident(
                        inc,
                        remediate_fn=lambda tid=tenant_id, tr=last_trace or trace_id, c=count: self.quarantine_tenant(
                            session, tid, f"{c} errors/security events in 5m", tr
                        ),
                    )
                # Clear recovered tenant spike trackers
                for key in list(self.tracker._states.keys()):
                    if key.startswith("tenant_spike:") and key not in seen_spike_keys:
                        self.tracker.record_recovery(key)
            except Exception as exc:
                _log("ERROR", "error_spike_check_failed", error=str(exc), trace_id=trace_id)

            # 4. Stuck ingestion jobs
            stuck_sql = (
                "SELECT id::text, tenant_id::text, job_type, target_url "
                "FROM ingestion_jobs "
                "WHERE status IN ('queued', 'running') AND created_at < :cutoff "
                "LIMIT 20"
            )
            assert_sql_safe(stuck_sql)
            try:
                stuck_rows = (await session.execute(text(stuck_sql), {"cutoff": cutoff_stuck})).all()
                for job_id, tenant_id, job_type, target_url in stuck_rows:
                    inc = Incident(
                        incident_key=f"stuck_job:{job_id}",
                        error_code="INGESTION_JOB_STUCK",
                        summary=f"{job_type} stuck > {self.cfg.stuck_job_minutes}m ({target_url or 'upload'})",
                        tenant_id=tenant_id,
                        trace_id=trace_id,
                        severity="WARNING",
                    )
                    await self._handle_incident(
                        inc,
                        remediate_fn=lambda jid=job_id, tid=tenant_id: self.mark_stuck_job_failed(
                            session, jid, tid, trace_id
                        ),
                    )
            except Exception as exc:
                _log("ERROR", "stuck_job_check_failed", error=str(exc), trace_id=trace_id)

    async def run_cycle(self) -> None:
        trace_id = f"wd-{uuid.uuid4().hex[:12]}"
        _log("INFO", "watchdog_cycle_start", trace_id=trace_id)

        health_incidents = await self.check_health_endpoint(trace_id)
        for inc in health_incidents:
            remediate = (
                (lambda i=inc: self.trigger_restart_hook(i.error_code, trace_id))
                if inc.severity == "CRITICAL"
                else None
            )
            await self._handle_incident(inc, remediate_fn=remediate)

        await self.check_db_and_tenants(trace_id)
        _log("INFO", "watchdog_cycle_complete", trace_id=trace_id)

    async def run_forever(self) -> None:
        _log(
            "INFO",
            "watchdog_started",
            interval_seconds=self.cfg.interval_seconds,
            max_retries=self.cfg.max_retries,
            stuck_job_minutes=self.cfg.stuck_job_minutes,
        )
        try:
            while True:
                try:
                    await self.run_cycle()
                except Exception as exc:
                    _log("ERROR", "watchdog_cycle_exception", error=str(exc))
                await asyncio.sleep(self.cfg.interval_seconds)
        finally:
            await self.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="SupportBot Watchdog / Security AI Worker")
    parser.add_argument("--once", action="store_true", help="Run a single check cycle and exit")
    args = parser.parse_args()

    worker = WatchdogWorker()
    if args.once:
        async def _single():
            try:
                await worker.run_cycle()
            finally:
                await worker.close()
        asyncio.run(_single())
    else:
        asyncio.run(worker.run_forever())


if __name__ == "__main__":
    main()
