import json
import logging
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.context import tenant_id_ctx, trace_id_ctx
from app.core.exceptions import WebhookSignatureError
from app.core.security import verify_standard_webhook_signature, verify_webhook_signature
from app.db.session import get_db, set_tenant_context
from app.schemas.webhooks import PaymentWebhookPayload, PaymentWebhookResponse
from app.services.alerts import send_telegram_alert
from app.services.billing import process_payment_webhook

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])
MAX_WEBHOOK_BODY_BYTES = 262_144  # 256 KB

_DODO_ACTIVATING_EVENTS = {
    "payment.succeeded",
    "subscription.active",
    "subscription.renewed",
}


def normalize_dodo_payload(raw_dict: dict[str, Any], event_id_header: str | None) -> dict[str, Any]:
    """Map Dodo Payments Standard Webhooks payload into PaymentWebhookPayload shape.

    Passes through native custom payloads unchanged when `event_id` and `tenant_id` are already top-level.
    """
    if "tenant_id" in raw_dict and "event_id" in raw_dict:
        return raw_dict

    data = raw_dict.get("data") if isinstance(raw_dict.get("data"), dict) else {}
    meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
    event_type = str(raw_dict.get("type") or raw_dict.get("event_type") or "")
    event_id = (
        event_id_header
        or str(raw_dict.get("event_id") or "")
        or str(data.get("payment_id") or data.get("subscription_id") or "")
    )
    return {
        "event_id": event_id,
        "event_type": event_type,
        "provider": "dodo_payments",
        "tenant_id": meta.get("tenant_id"),
        "plan_code": meta.get("plan_code") or "1m",
        "amount_cents": data.get("total_amount"),
        "currency": data.get("currency") or "USD",
        "metadata": meta,
    }


@router.post("/payment", response_model=PaymentWebhookResponse)
async def payment_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    # Legacy custom HMAC headers
    x_webhook_signature: str | None = Header(default=None, alias="X-Webhook-Signature"),
    x_webhook_timestamp: str | None = Header(default=None, alias="X-Webhook-Timestamp"),
    # Dodo Payments / Standard Webhooks headers
    webhook_id: str | None = Header(default=None, alias="webhook-id"),
    webhook_timestamp: str | None = Header(default=None, alias="webhook-timestamp"),
    webhook_signature: str | None = Header(default=None, alias="webhook-signature"),
) -> PaymentWebhookResponse:
    settings = get_settings()
    raw_body = await request.body()
    trace_id = trace_id_ctx.get()

    if len(raw_body) > MAX_WEBHOOK_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Webhook payload too large.")

    is_standard = bool(webhook_signature and webhook_id and webhook_timestamp)
    if is_standard:
        valid_sig = verify_standard_webhook_signature(
            raw_body,
            settings.payment_webhook_secret,
            webhook_id,
            webhook_timestamp,
            webhook_signature,
            max_skew_seconds=settings.webhook_max_skew_seconds,
        )
    else:
        valid_sig = verify_webhook_signature(
            raw_body,
            x_webhook_signature,
            settings.payment_webhook_secret,
            timestamp_header=x_webhook_timestamp,
            max_skew_seconds=settings.webhook_max_skew_seconds,
        )

    if not valid_sig:
        logger.warning(
            "payment_webhook_invalid_signature",
            extra={"trace_id": trace_id, "standard_webhooks": is_standard},
        )
        background_tasks.add_task(
            send_telegram_alert,
            "Invalid HMAC signature received on POST /webhooks/payment",
            severity="WARNING",
            metadata={"trace_id": trace_id},
        )
        raise WebhookSignatureError()

    try:
        raw_dict = json.loads(raw_body.decode("utf-8"))
        if not isinstance(raw_dict, dict):
            raise ValueError("Payload must be a JSON object")
        normalized = normalize_dodo_payload(raw_dict, webhook_id)
        # If Dodo sends a non-activating event without tenant_id metadata, acknowledge cleanly
        if is_standard and not normalized.get("tenant_id") and normalized.get("event_type") not in _DODO_ACTIVATING_EVENTS:
            logger.info(
                "dodo_webhook_ignored_missing_tenant",
                extra={"event_type": normalized.get("event_type"), "trace_id": trace_id},
            )
            return PaymentWebhookResponse(
                status="ignored",
                event_id=str(normalized.get("event_id") or "unknown"),
                tenant_id="00000000-0000-0000-0000-000000000000",
            )
        payload = PaymentWebhookPayload.model_validate(normalized)
    except (UnicodeDecodeError, json.JSONDecodeError, ValidationError, ValueError):
        raise HTTPException(status_code=422, detail="Invalid webhook payload.")

    tenant_id_ctx.set(str(payload.tenant_id))
    await set_tenant_context(db, payload.tenant_id)

    try:
        result = await process_payment_webhook(
            db,
            payload,
            raw_body_dict=raw_dict,
            trace_id=trace_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))

    logger.info(
        "payment_webhook_handled",
        extra={
            "tenant_id": str(payload.tenant_id),
            "event_id": payload.event_id,
            "provider": payload.provider,
            "result_status": result.status,
            "plan_code": result.plan_code,
            "trace_id": trace_id,
        },
    )
    return result
