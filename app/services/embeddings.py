import hashlib
import logging
import math

import httpx

from app.core.config import get_settings

logger = logging.getLogger(__name__)


def deterministic_local_embedding(text: str, dimension: int) -> list[float]:
    """Deterministic unit-normalized hash embedding fallback for local/dev mode."""
    vec = [0.0] * dimension
    tokens = text.lower().split()
    if not tokens:
        return vec

    for token in tokens:
        digest = hashlib.sha256(token.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:4], "big") % dimension
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign

    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


async def embed_text(text: str) -> list[float]:
    """Generate a text embedding using Gemini, falling back to deterministic hash vectors in dev."""
    settings = get_settings()
    dim = settings.embedding_dimension

    if not settings.gemini_api_key:
        return deterministic_local_embedding(text, dim)

    url = f"{settings.gemini_base_url.rstrip('/')}/models/{settings.gemini_embedding_model}:embedContent"
    payload = {
        "model": f"models/{settings.gemini_embedding_model}",
        "content": {"parts": [{"text": text[:8000]}]},
        "outputDimensionality": dim,
    }
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(6.0)) as client:
            resp = await client.post(
                url,
                headers={"x-goog-api-key": settings.gemini_api_key},
                json=payload,
            )
        if resp.status_code >= 400:
            raise RuntimeError(f"Embedding HTTP {resp.status_code}")
        values = (resp.json().get("embedding") or {}).get("values") or []
        if len(values) != dim:
            raise RuntimeError(f"Unexpected embedding dim {len(values)} != {dim}")
        return [float(v) for v in values]
    except Exception as exc:
        logger.warning(
            "embedding_api_fallback_local",
            extra={"error": str(exc)},
        )
        return deterministic_local_embedding(text, dim)
