import asyncio
import logging
import smtplib
from email.message import EmailMessage
from typing import Any

import httpx

from app.core.config import get_settings
from app.core.logging import redact_sensitive

logger = logging.getLogger(__name__)


async def send_telegram_alert(
    message: str,
    *,
    chat_id: str | None = None,
    severity: str = "CRITICAL",
    metadata: dict[str, Any] | None = None,
) -> bool:
    """Async Telegram alert helper.

    Never raises: failures are logged so alerting cannot crash request paths.
    """
    settings = get_settings()
    token = settings.telegram_bot_token
    target_chat = chat_id or settings.telegram_chat_id

    if not token or not target_chat:
        logger.warning(
            "telegram_alert_skipped_unconfigured",
            extra={"severity": severity, "alert_message": message[:300]},
        )
        return False

    lines = [f"[{severity}] {redact_sensitive(message, max_len=1200)}"]
    if metadata:
        for key, value in metadata.items():
            safe_val = redact_sensitive(str(value), max_len=300)
            lines.append(f"- {key}: {safe_val}")
    text = "\n".join(lines)[:4000]

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0)) as client:
            resp = await client.post(
                url,
                json={
                    "chat_id": target_chat,
                    "text": text,
                    "disable_web_page_preview": True,
                },
            )
            if resp.status_code >= 400:
                logger.error(
                    "telegram_alert_failed",
                    extra={"status_code": resp.status_code, "body": resp.text[:300]},
                )
                return False
            return True
    except Exception as exc:
        logger.error("telegram_alert_exception", extra={"error": str(exc)})
        return False


def _send_smtp_sync(to_email: str, subject: str, body: str) -> None:
    settings = get_settings()
    msg = EmailMessage()
    msg["From"] = settings.smtp_from_email
    msg["To"] = to_email
    msg["Subject"] = subject
    msg.set_content(body)

    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=8) as server:
        if settings.smtp_use_tls:
            server.starttls()
        if settings.smtp_username and settings.smtp_password:
            server.login(settings.smtp_username, settings.smtp_password)
        server.send_message(msg)


async def send_email_alert(to_email: str, subject: str, body: str) -> bool:
    settings = get_settings()
    if not settings.smtp_host or not to_email:
        logger.warning(
            "email_alert_skipped_unconfigured",
            extra={"to_email": to_email, "subject": subject},
        )
        return False

    try:
        await asyncio.to_thread(_send_smtp_sync, to_email, subject, body)
        return True
    except Exception as exc:
        logger.error(
            "email_alert_failed",
            extra={"to_email": to_email, "error": str(exc)},
        )
        return False


async def send_webhook_alert(webhook_url: str, payload: dict[str, Any]) -> bool:
    if not webhook_url:
        return False
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(5.0)) as client:
            resp = await client.post(webhook_url, json=payload)
            if resp.status_code >= 400:
                logger.error(
                    "webhook_alert_failed",
                    extra={"webhook_url": webhook_url, "status_code": resp.status_code},
                )
                return False
            return True
    except Exception as exc:
        logger.error(
            "webhook_alert_exception",
            extra={"webhook_url": webhook_url, "error": str(exc)},
        )
        return False


async def dispatch_quota_alert(
    *,
    tenant_id: str,
    tenant_name: str,
    alert_type: str,  # warned_90 | exhausted_100
    tokens_used: int,
    monthly_quota: int,
    alert_email: str | None = None,
    alert_webhook_url: str | None = None,
    alert_telegram_chat_id: str | None = None,
    trace_id: str | None = None,
) -> None:
    """Fan out a single quota threshold alert to email, webhook, and Telegram."""
    pct = round((tokens_used / monthly_quota) * 100, 1) if monthly_quota > 0 else 100.0
    if alert_type == "exhausted_100":
        subject = f"[{tenant_name}] Monthly AI quota exhausted (100%)"
        message = (
            f"Tenant '{tenant_name}' ({tenant_id}) has reached 100% of its monthly quota "
            f"({tokens_used:,}/{monthly_quota:,} tokens). AI generation is paused and lead capture fallback is active."
        )
        severity = "CRITICAL"
    else:
        subject = f"[{tenant_name}] Monthly AI quota warning ({pct}%)"
        message = (
            f"Tenant '{tenant_name}' ({tenant_id}) has used {pct}% of its monthly quota "
            f"({tokens_used:,}/{monthly_quota:,} tokens)."
        )
        severity = "WARNING"

    payload = {
        "event": alert_type,
        "tenant_id": tenant_id,
        "tenant_name": tenant_name,
        "tokens_used": tokens_used,
        "monthly_quota": monthly_quota,
        "usage_percent": pct,
        "trace_id": trace_id,
    }

    tasks = [
        send_telegram_alert(
            message,
            chat_id=alert_telegram_chat_id,
            severity=severity,
            metadata={"tenant_id": tenant_id, "usage": f"{tokens_used}/{monthly_quota}", "trace_id": trace_id},
        )
    ]
    if alert_email:
        tasks.append(send_email_alert(alert_email, subject, message))
    if alert_webhook_url:
        tasks.append(send_webhook_alert(alert_webhook_url, payload))

    await asyncio.gather(*tasks, return_exceptions=True)
    logger.info(
        "quota_alert_dispatched",
        extra={
            "tenant_id": tenant_id,
            "alert_type": alert_type,
            "usage_percent": pct,
            "trace_id": trace_id,
        },
    )
