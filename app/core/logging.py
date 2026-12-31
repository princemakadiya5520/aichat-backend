import json
import logging
import re
import sys
from datetime import datetime, timezone
from typing import Any

from app.core.context import (
    request_method_ctx,
    request_path_ctx,
    tenant_id_ctx,
    trace_id_ctx,
)

_CONTROL_TOKENS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_REDACT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(postgresql(?:\+\w+)?://[^:/\s]+:)([^@\s]+)(@)", re.IGNORECASE), r"\1[REDACTED]\3"),
    (re.compile(r"\b(sk_(?:live|test)_[A-Za-z0-9_-]{8,})\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(AIza[0-9A-Za-z_-]{16,})\b"), "[REDACTED_GEMINI_KEY]"),
    (re.compile(r"\b(gsk_[0-9A-Za-z_-]{16,})\b"), "[REDACTED_GROQ_KEY]"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._-]{16,}", re.IGNORECASE), r"\1[REDACTED]"),
    (re.compile(r"(bot\d+:)[A-Za-z0-9_-]{20,}"), r"\1[REDACTED]"),
    (re.compile(r"([?&](?:key|token|secret)=)[^&\s]+", re.IGNORECASE), r"\1[REDACTED]"),
]


def redact_sensitive(value: str, max_len: int = 2000) -> str:
    """Strip control tokens and redact known secrets/credentials from logs & alerts."""
    cleaned = _CONTROL_TOKENS_RE.sub("", value).replace("\r", " ").replace("\n", " ")
    for pat, repl in _REDACT_PATTERNS:
        cleaned = pat.sub(repl, cleaned)
    return cleaned[:max_len]

_RESERVED_LOG_ATTRS = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
        "taskName",
    }
)


class JsonFormatter(logging.Formatter):
    """Structured JSON log formatter attaching trace_id and tenant_id automatically."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": redact_sensitive(record.getMessage()),
            "trace_id": getattr(record, "trace_id", None) or trace_id_ctx.get(),
            "tenant_id": getattr(record, "tenant_id", None) or tenant_id_ctx.get(),
            "request_method": request_method_ctx.get(),
            "request_path": request_path_ctx.get(),
        }

        for key, value in record.__dict__.items():
            if key not in _RESERVED_LOG_ATTRS and key not in payload:
                payload[key] = redact_sensitive(value) if isinstance(value, str) else value

        if record.exc_info:
            payload["exception"] = redact_sensitive(self.formatException(record.exc_info), max_len=4000)

        if record.stack_info:
            payload["stack_info"] = redact_sensitive(self.formatStack(record.stack_info), max_len=4000)

        return json.dumps(payload, default=str, ensure_ascii=False)


def configure_logging(level: str = "INFO") -> None:
    root = logging.getLogger()
    root.setLevel(level.upper())

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())

    root.handlers.clear()
    root.addHandler(handler)

    # Keep uvicorn access logs structured through root logger
    for logger_name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(logger_name)
        lg.handlers.clear()
        lg.propagate = True

    # Prevent httpx from logging full request URLs at INFO level
    for noisy_logger in ("httpx", "httpcore"):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)
