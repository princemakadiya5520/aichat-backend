from datetime import datetime, timezone

from fastapi import APIRouter, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.core.config import get_settings
from app.db.session import AsyncSessionLocal
from app.schemas.health import HealthResponse

router = APIRouter(tags=["health"])


@router.get("/health/live")
async def liveness() -> dict[str, str]:
    return {"status": "alive", "timestamp": datetime.now(timezone.utc).isoformat()}


@router.get("/health", response_model=HealthResponse)
async def health_check(request: Request) -> JSONResponse:
    settings = get_settings()
    db_status = "ok"
    pgvector_status = "ok"
    overall = "healthy"
    http_status = status.HTTP_200_OK

    try:
        async with AsyncSessionLocal() as session:
            await session.execute(text("SELECT 1"))
            ext_row = await session.execute(
                text("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
            )
            ext_ver = ext_row.scalar_one_or_none()
            pgvector_status = f"ok ({ext_ver})" if ext_ver else "missing"
            if not ext_ver:
                overall = "degraded"
    except Exception as exc:
        db_status = f"error: {type(exc).__name__}"
        pgvector_status = "unknown"
        overall = "unhealthy"
        http_status = status.HTTP_503_SERVICE_UNAVAILABLE

    llm_chain = getattr(request.app.state, "llm_chain", None)
    provider_states = llm_chain.provider_health() if llm_chain else {}

    payload = HealthResponse(
        status=overall,
        environment=settings.app_env,
        database=db_status,
        pgvector=pgvector_status,
        llm_providers=provider_states,
        timestamp=datetime.now(timezone.utc).isoformat(),
    )
    return JSONResponse(status_code=http_status, content=payload.model_dump())
