import json
import logging

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.context import tenant_id_ctx, trace_id_ctx
from app.core.exceptions import WebhookSignatureError
from app.core.security import verify_webhook_signature
from app.db.session import get_db, set_tenant_context
from app.schemas.webhooks import PaymentWebhookPayload, PaymentWebhookResponse
from app.services.alerts import send_telegram_alert
from app.services.billing import process_payment_webhook

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post("/payment", response_model=PaymentWebhookResponse)
async def payment_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    x_webhook_signature: str | None = Header(default=None, alias="X-Webhook-Signature"),
    x_webhook_timestamp: str | None = Header(default=None, alias="X-Webhook-Timestamp"),
) -> PaymentWebhookResponse:
    settings = get_settings()
    raw_body = await request.body()
    trace_id = trace_id_ctx.get()

    if not verify_webhook_signature(
        raw_body,
        x_webhook_signature,
        settings.payment_webhook_secret,
        timestamp_header=x_webhook_timestamp,
        max_skew_seconds=settings.webhook_max_skew_seconds,
    ):
        logger.warning(
            "payment_webhook_invalid_signature",
            extra={"trace_id": trace_id},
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
        payload = PaymentWebhookPayload.model_validate(raw_dict)
    except (json.JSONDecodeError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail=f"Invalid webhook payload: {exc}")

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
            "result_status": result.status,
            "plan_code": result.plan_code,
            "trace_id": trace_id,
        },
    )
    return result
