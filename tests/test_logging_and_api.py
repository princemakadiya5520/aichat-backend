import json
import logging

from app.core.context import tenant_id_ctx, trace_id_ctx
from app.core.logging import JsonFormatter
from app.services.embeddings import deterministic_local_embedding
from app.services.rag import chunk_text


def test_structured_json_formatter_includes_trace_and_tenant():
    fmt = JsonFormatter()
    t_tok = trace_id_ctx.set("trace-abc-123")
    ten_tok = tenant_id_ctx.set("tenant-xyz-789")
    try:
        record = logging.LogRecord(
            name="app.test",
            level=logging.INFO,
            pathname=__file__,
            lineno=1,
            msg="hello structured world",
            args=(),
            exc_info=None,
        )
        parsed = json.loads(fmt.format(record))
        assert parsed["trace_id"] == "trace-abc-123"
        assert parsed["tenant_id"] == "tenant-xyz-789"
        assert parsed["message"] == "hello structured world"
        assert parsed["level"] == "INFO"
    finally:
        trace_id_ctx.reset(t_tok)
        tenant_id_ctx.reset(ten_tok)


def test_chunk_text_and_local_embedding():
    text = " ".join(f"word{i}" for i in range(250))
    chunks = chunk_text(text, chunk_size=120, overlap=20)
    assert len(chunks) > 3
    assert all(len(c) <= 120 for c in chunks)

    v1 = deterministic_local_embedding("pricing starter plan", 64)
    v2 = deterministic_local_embedding("pricing starter plan", 64)
    assert len(v1) == 64
    assert v1 == v2
