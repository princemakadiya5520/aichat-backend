from contextvars import ContextVar

trace_id_ctx: ContextVar[str | None] = ContextVar("trace_id", default=None)
tenant_id_ctx: ContextVar[str | None] = ContextVar("tenant_id", default=None)
request_method_ctx: ContextVar[str | None] = ContextVar("request_method", default=None)
request_path_ctx: ContextVar[str | None] = ContextVar("request_path", default=None)
