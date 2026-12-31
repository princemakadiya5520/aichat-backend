"""2-way Telegram Ops Assistant for SupportBot SaaS (Solo Founder Edition).

Runs via Telegram Bot API long-polling (`getUpdates`) so it works locally
behind home Wi-Fi with zero ngrok/webhook setup.

Security & Guardrails:
  - STRICTLY owner-only: ignores any message whose `chat.id` != TELEGRAM_CHAT_ID.
  - READ-ONLY ops diagnostics: never executes destructive DB deletes, refunds,
    or API key rotations (enforced via watchdog.guardrails).
  - Never echoes secret keys or tokens in replies.

Commands:
  /start, /help  — Show available commands
  /health        — Live API, PostgreSQL, pgvector, and LLM circuit-breaker status
  /tenants       — Tenant status, plan, and monthly token usage %
  /errors        — Recent error/security audit logs with trace_id & fix hints
  /jobs          — Failed or stuck ingestion jobs
  /leads         — Latest captured leads summary
  <any message>  — AI Ops explanation (Gemini -> Groq fallback) of what
                   happened, where it is, and step-by-step how to fix it.

Usage:
  python -m watchdog.telegram_bot
"""
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from watchdog.guardrails import assert_safe_action, assert_sql_safe
from watchdog.worker import _load_dotenv_if_present


def _log(level: str, event: str, **fields: Any) -> None:
    print(
        json.dumps(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "level": level,
                "logger": "telegram_ops_bot",
                "event": event,
                **fields,
            },
            default=str,
        ),
        flush=True,
    )


def is_authorized_chat(chat_id: str | int | None, owner_chat_id: str | None) -> bool:
    """Strict owner-only allowlist check so strangers can never query ops data."""
    if chat_id is None or not owner_chat_id:
        return False
    return str(chat_id).strip() == str(owner_chat_id).strip()


def format_help_message() -> str:
    return (
        "SupportBot Ops Assistant Ready!\n\n"
        "Aap yeh commands bhej sakte ho:\n"
        "/health — API, DB, pgvector & AI provider status\n"
        "/tenants — Sab tenants ka plan, status & token usage %\n"
        "/errors — Recent errors / security blocks (trace_id ke saath)\n"
        "/jobs — Failed ya stuck crawl/upload jobs\n"
        "/leads — Latest captured leads\n\n"
        "Ya seedha apna sawaal Hinglish / English me likho, jaise:\n"
        "- \"Kya sab theek chal raha hai?\"\n"
        "- \"Last error kyun aaya aur kaise fix karu?\"\n"
        "- \"Acme ka quota kitna bacha hai?\"\n\n"
        "(Read-only safe mode: bot koi data delete, refund ya key rotate nahi karega.)"
    )


def get_fix_hint(action_or_code: str) -> str:
    key = (action_or_code or "").lower()
    if "prompt_injection" in key:
        return "Security guard ne attack block kar diya (0 tokens spent). Normal — koi action zaroori nahi; agar spam badhe to tenant quarantine karo."
    if "origin_blocked" in key:
        return "Client ka website domain allowed_origins me nahi hai. Dashboard -> tenant settings me domain add karo."
    if "quarantined" in key:
        return "Tenant error/spam spike se isolate hua hai. Logs check karo, phir Owner Admin -> Release dabao."
    if "crawl" in key or "job" in key or "failed" in key:
        return "Ingestion job fail hua (bad URL, huge PDF, ya timeout). URL check karke 1-click Re-crawl dabao."
    if "db" in key:
        return "PostgreSQL service check karo (services.msc / port 5432), phir FastAPI restart karo."
    if "quota" in key or "exhausted" in key:
        return "Tenant ka monthly token quota bhar gaya hai. Lead capture ON hai — upgrade/billing webhook se reset hoga."
    return "API logs me trace_id grep karo: docs/OPS_RUNBOOK.md ka 5-step checklist follow karo."


class TelegramOpsBot:
    def __init__(self) -> None:
        _load_dotenv_if_present()
        self.bot_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        self.owner_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
        self.api_base_url = os.getenv("WATCHDOG_API_URL", "http://127.0.0.1:8001").rstrip("/")
        self.database_url = os.getenv(
            "DATABASE_URL", "postgresql+asyncpg://postgres:postgres@localhost:5432/chatbot_saas"
        )
        self.gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip()
        self.gemini_model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip()
        self.groq_api_key = os.getenv("GROQ_API_KEY", "").strip()
        self.groq_model = os.getenv("GROQ_MODEL", "qwen/qwen3.8-27b").strip()
        self.stuck_job_minutes = int(os.getenv("WATCHDOG_STUCK_JOB_MINUTES", "20"))

        if not self.bot_token or not self.owner_chat_id:
            raise RuntimeError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in .env")

        self.engine = create_async_engine(self.database_url, pool_pre_ping=True, pool_size=2, max_overflow=2)
        self.session_factory = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        self._offset: int | None = None

    async def close(self) -> None:
        await self.engine.dispose()

    async def _send_message(self, chat_id: str | int, text_body: str) -> None:
        assert_safe_action("notify_telegram")
        url = f"https://api.telegram.org/bot{self.bot_token}/sendMessage"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(8.0)) as client:
                await client.post(
                    url,
                    json={
                        "chat_id": chat_id,
                        "text": text_body[:3900],
                        "disable_web_page_preview": True,
                    },
                )
        except Exception as exc:
            _log("ERROR", "telegram_reply_failed", error=str(exc))

    async def _fetch_health_snapshot(self) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(5.0)) as client:
                resp = await client.get(f"{self.api_base_url}/health")
                return {"http_status": resp.status_code, **resp.json()}
        except Exception as exc:
            return {"http_status": 0, "status": "unreachable", "error": type(exc).__name__}

    async def _fetch_tenants(self) -> list[dict[str, Any]]:
        sql = (
            "SELECT name, slug, status, plan_code, monthly_quota, tokens_used, warned_90, exhausted_100 "
            "FROM tenants ORDER BY created_at DESC LIMIT 10"
        )
        assert_sql_safe(sql)
        async with self.session_factory() as session:
            rows = (await session.execute(text(sql))).mappings().all()
            return [dict(r) for r in rows]

    async def _fetch_recent_errors(self) -> list[dict[str, Any]]:
        sql = (
            "SELECT t.name AS tenant_name, a.action, a.trace_id, a.payload, a.created_at "
            "FROM audit_logs a "
            "JOIN tenants t ON t.id = a.tenant_id "
            "WHERE a.action LIKE 'security.%' OR a.action LIKE '%.failed' OR a.action LIKE 'quota.%' "
            "ORDER BY a.created_at DESC LIMIT 6"
        )
        assert_sql_safe(sql)
        async with self.session_factory() as session:
            rows = (await session.execute(text(sql))).mappings().all()
            return [dict(r) for r in rows]

    async def _fetch_problem_jobs(self) -> list[dict[str, Any]]:
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=self.stuck_job_minutes)
        sql = (
            "SELECT t.name AS tenant_name, j.job_type, j.status, j.target_url, j.error_message, j.created_at "
            "FROM ingestion_jobs j "
            "JOIN tenants t ON t.id = j.tenant_id "
            "WHERE j.status = 'failed' OR (j.status IN ('queued', 'running') AND j.created_at < :cutoff) "
            "ORDER BY j.created_at DESC LIMIT 6"
        )
        assert_sql_safe(sql)
        async with self.session_factory() as session:
            rows = (await session.execute(text(sql), {"cutoff": cutoff})).mappings().all()
            return [dict(r) for r in rows]

    async def _fetch_recent_leads(self) -> tuple[int, list[dict[str, Any]]]:
        count_sql = "SELECT COUNT(*) FROM leads"
        list_sql = (
            "SELECT t.name AS tenant_name, l.email, l.source_reason, l.message, l.created_at "
            "FROM leads l JOIN tenants t ON t.id = l.tenant_id "
            "ORDER BY l.created_at DESC LIMIT 5"
        )
        assert_sql_safe(count_sql)
        assert_sql_safe(list_sql)
        async with self.session_factory() as session:
            total = int((await session.execute(text(count_sql))).scalar() or 0)
            rows = (await session.execute(text(list_sql))).mappings().all()
            return total, [dict(r) for r in rows]

    async def build_health_report(self) -> str:
        h = await self._fetch_health_snapshot()
        if h.get("status") == "unreachable":
            return (
                "STATUS: API UNREACHABLE\n\n"
                f"Kya hua: {self.api_base_url}/health respond nahi kar raha ({h.get('error')}).\n\n"
                "Kaise theek hoga:\n"
                "1. Terminal me check karo uvicorn chal raha hai ya nahi.\n"
                "2. Start karo:\n"
                "   .venv\\Scripts\\uvicorn app.main:app --port 8001 --reload"
            )
        lines = [
            f"STATUS: {str(h.get('status', 'unknown')).upper()} (HTTP {h.get('http_status')})",
            f"Database: {h.get('database')}",
            f"pgvector: {h.get('pgvector')}",
            "",
            "LLM Providers:",
        ]
        for name, info in (h.get("llm_providers") or {}).items():
            state = info.get("circuit_state")
            cfg = "ON" if info.get("configured") else "OFF"
            lines.append(f"- {name}: {cfg} | {state} | {info.get('model')} (fails: {info.get('failure_count')})")

        if h.get("status") != "healthy":
            lines.append("\nFix: Agar database error hai to PostgreSQL service check karo; agar circuit open hai to 60s wait ya /errors dekho.")
        return "\n".join(lines)

    async def build_tenants_report(self) -> str:
        rows = await self._fetch_tenants()
        if not rows:
            return "Abhi koi tenant nahi bana hai."
        lines = [f"Tenants ({len(rows)} shown):"]
        for r in rows:
            quota = int(r["monthly_quota"] or 0)
            used = int(r["tokens_used"] or 0)
            pct = round((used / quota) * 100, 1) if quota > 0 else 100.0
            flag = " [EXHAUSTED]" if r["exhausted_100"] else (" [90% WARN]" if r["warned_90"] else "")
            lines.append(f"- {r['name']} ({r['status']}, {r['plan_code']}): {used:,}/{quota:,} ({pct}%){flag}")
        return "\n".join(lines)

    async def build_errors_report(self) -> str:
        rows = await self._fetch_recent_errors()
        if not rows:
            return "Good news! Koi recent error ya security alert nahi hai."
        lines = ["Recent Security / Error Events:"]
        for r in rows:
            ts = str(r["created_at"])[:19]
            lines.append(
                f"\n- [{ts}] {r['tenant_name']}\n"
                f"  action: {r['action']}\n"
                f"  trace_id: {r['trace_id'] or 'n/a'}\n"
                f"  fix: {get_fix_hint(r['action'])}"
            )
        return "\n".join(lines)

    async def build_jobs_report(self) -> str:
        rows = await self._fetch_problem_jobs()
        if not rows:
            return "Good news! Koi failed ya stuck ingestion job nahi hai."
        lines = ["Failed / Stuck Ingestion Jobs:"]
        for r in rows:
            lines.append(
                f"\n- {r['tenant_name']} | {r['job_type']} ({r['status']})\n"
                f"  target: {r['target_url'] or 'upload'}\n"
                f"  error: {(r['error_message'] or 'timeout/stuck')[:180]}\n"
                f"  fix: {get_fix_hint('job')}"
            )
        return "\n".join(lines)

    async def build_leads_report(self) -> str:
        total, rows = await self._fetch_recent_leads()
        if total == 0:
            return "Abhi koi lead captured nahi hui hai."
        lines = [f"Total Leads: {total} (latest {len(rows)}):"]
        for r in rows:
            lines.append(f"- {r['email']} ({r['source_reason']}) — {r['tenant_name']}")
        return "\n".join(lines)

    async def _collect_ops_context(self) -> str:
        health = await self._fetch_health_snapshot()
        try:
            tenants = await self._fetch_tenants()
        except Exception as exc:
            tenants = [{"error": str(exc)}]
        try:
            errors = await self._fetch_recent_errors()
        except Exception as exc:
            errors = [{"error": str(exc)}]
        try:
            jobs = await self._fetch_problem_jobs()
        except Exception as exc:
            jobs = [{"error": str(exc)}]
        try:
            lead_total, leads = await self._fetch_recent_leads()
        except Exception as exc:
            lead_total, leads = 0, [{"error": str(exc)}]

        return json.dumps(
            {
                "health": health,
                "tenants": tenants,
                "recent_errors_and_security": errors,
                "failed_or_stuck_jobs": jobs,
                "total_leads": lead_total,
                "latest_leads": leads,
            },
            default=str,
        )[:6000]

    async def ask_ai_ops_assistant(self, user_question: str) -> str:
        context_json = await self._collect_ops_context()
        system_prompt = (
            "You are a helpful, calm Ops & Security AI Assistant for a solo college-student founder running "
            "SupportBot SaaS (FastAPI + PostgreSQL 19 + pgvector + Gemini + Groq + React dashboard). "
            "Reply clearly in simple Hinglish (mix of easy Hindi + English tech words, no jargon dump). "
            "Using ONLY the live snapshot below, explain:\n"
            "1. Kahan kya hua hai (current status / exact issue, tenant, trace_id if any)\n"
            "2. Kaise theek hoga (short numbered steps)\n"
            "Safety rule: NEVER suggest destructive DB deletes, refunds, or key rotations automatically — "
            "remind the founder those require manual approval.\n"
            "Keep replies concise (max 10-12 short lines) so they read nicely on a phone screen.\n\n"
            f"LIVE SYSTEM SNAPSHOT:\n{context_json}"
        )

        # Try Gemini first (x-goog-api-key header, never in URL)
        if self.gemini_api_key:
            try:
                url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.gemini_model}:generateContent"
                async with httpx.AsyncClient(timeout=httpx.Timeout(8.0)) as client:
                    resp = await client.post(
                        url,
                        headers={"x-goog-api-key": self.gemini_api_key},
                        json={
                            "system_instruction": {"parts": [{"text": system_prompt}]},
                            "contents": [{"role": "user", "parts": [{"text": user_question}]}],
                            "generationConfig": {"maxOutputTokens": 450, "temperature": 0.2},
                        },
                    )
                if resp.status_code == 200:
                    parts = (((resp.json().get("candidates") or [{}])[0]).get("content") or {}).get("parts") or []
                    text_out = "".join(p.get("text", "") for p in parts).strip()
                    if text_out:
                        return text_out
            except Exception as exc:
                _log("WARNING", "gemini_ops_reply_failed", error=type(exc).__name__)

        # Sequential fallback to Groq
        if self.groq_api_key:
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(8.0)) as client:
                    resp = await client.post(
                        "https://api.groq.com/openai/v1/chat/completions",
                        headers={"Authorization": f"Bearer {self.groq_api_key}"},
                        json={
                            "model": self.groq_model,
                            "messages": [
                                {"role": "system", "content": system_prompt},
                                {"role": "user", "content": user_question},
                            ],
                            "max_tokens": 450,
                            "temperature": 0.2,
                        },
                    )
                if resp.status_code == 200:
                    choices = resp.json().get("choices") or []
                    text_out = ((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
                    if text_out:
                        return text_out
            except Exception as exc:
                _log("WARNING", "groq_ops_reply_failed", error=type(exc).__name__)

        # Deterministic safe fallback if both LLMs are down
        return (await self.build_health_report()) + "\n\n(AI summary temporarily unavailable — slash commands /errors /jobs /tenants use karo.)"

    async def handle_message(self, chat_id: str | int, user_text: str) -> str | None:
        if not is_authorized_chat(chat_id, self.owner_chat_id):
            _log("WARNING", "unauthorized_telegram_chat_ignored", chat_id=str(chat_id))
            return None

        cleaned = (user_text or "").strip()
        cmd = cleaned.split()[0].lower().split("@")[0] if cleaned else ""

        if cmd in ("/start", "/help"):
            return format_help_message()
        if cmd == "/health":
            return await self.build_health_report()
        if cmd == "/tenants":
            return await self.build_tenants_report()
        if cmd == "/errors":
            return await self.build_errors_report()
        if cmd == "/jobs":
            return await self.build_jobs_report()
        if cmd == "/leads":
            return await self.build_leads_report()

        return await self.ask_ai_ops_assistant(cleaned)

    async def skip_backlog(self) -> None:
        """Advance offset past old messages so startup doesn't replay stale commands."""
        url = f"https://api.telegram.org/bot{self.bot_token}/getUpdates"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(8.0)) as client:
                r = await client.get(url, params={"timeout": 0})
                updates = r.json().get("result") or []
                if updates:
                    self._offset = int(updates[-1]["update_id"]) + 1
        except Exception as exc:
            _log("WARNING", "skip_backlog_failed", error=str(exc))

    async def run_forever(self) -> None:
        await self.skip_backlog()
        _log("INFO", "telegram_ops_bot_started", owner_chat_id=self.owner_chat_id)
        url = f"https://api.telegram.org/bot{self.bot_token}/getUpdates"
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(35.0)) as client:
                while True:
                    try:
                        params: dict[str, Any] = {"timeout": 25}
                        if self._offset is not None:
                            params["offset"] = self._offset
                        resp = await client.get(url, params=params)
                        if resp.status_code != 200:
                            await asyncio.sleep(3.0)
                            continue
                        updates = resp.json().get("result") or []
                        for upd in updates:
                            self._offset = int(upd["update_id"]) + 1
                            msg = upd.get("message") or {}
                            chat_id = (msg.get("chat") or {}).get("id")
                            text_in = msg.get("text")
                            if not chat_id or not text_in:
                                continue
                            _log("INFO", "telegram_message_received", chat_id=str(chat_id), text_preview=text_in[:80])
                            reply = await self.handle_message(chat_id, text_in)
                            if reply:
                                await self._send_message(chat_id, reply)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        _log("ERROR", "telegram_poll_error", error=str(exc))
                        await asyncio.sleep(3.0)
        finally:
            await self.close()


def main() -> None:
    bot = TelegramOpsBot()
    asyncio.run(bot.run_forever())


if __name__ == "__main__":
    main()
