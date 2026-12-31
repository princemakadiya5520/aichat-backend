from typing import Any


class AppError(Exception):
    """Base application error carrying an HTTP status code and machine-readable code."""

    def __init__(
        self,
        message: str,
        status_code: int = 500,
        code: str = "internal_error",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.code = code
        self.details = details or {}


class AuthenticationError(AppError):
    def __init__(self, message: str = "Invalid or missing API key.") -> None:
        super().__init__(message=message, status_code=401, code="unauthorized")


class OriginNotAllowedError(AppError):
    def __init__(self, origin: str | None) -> None:
        super().__init__(
            message="Origin is not allowed for this tenant widget.",
            status_code=403,
            code="origin_forbidden",
            details={"origin": origin},
        )


class RateLimitExceededError(AppError):
    def __init__(self, retry_after_seconds: float) -> None:
        super().__init__(
            message="Rate limit exceeded for this tenant.",
            status_code=429,
            code="rate_limit_exceeded",
            details={"retry_after_seconds": round(retry_after_seconds, 2)},
        )


class TenantCircuitOpenError(AppError):
    def __init__(self, retry_after_seconds: float) -> None:
        super().__init__(
            message="Tenant temporarily isolated due to repeated errors.",
            status_code=503,
            code="tenant_circuit_open",
            details={"retry_after_seconds": round(retry_after_seconds, 2)},
        )


class WebhookSignatureError(AppError):
    def __init__(self, message: str = "Invalid webhook signature.") -> None:
        super().__init__(message=message, status_code=401, code="invalid_signature")


class PromptInjectionError(AppError):
    def __init__(self, matched_rules: list[str]) -> None:
        super().__init__(
            message="Message blocked by safety policy.",
            status_code=400,
            code="prompt_injection_blocked",
            details={"matched_rules": matched_rules},
        )
