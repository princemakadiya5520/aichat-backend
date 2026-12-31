# Multi-Tenant AI Website Support Chatbot SaaS Backend

Production-ready FastAPI + PostgreSQL + `pgvector` backend engineered for strict multi-tenant isolation, predictable LLM fallbacks, atomic quota enforcement, and secure billing webhooks.

## Features
- **Strict Multi-Tenant Isolation**: Every table and query scopes by `tenant_id`, backed by PostgreSQL Row-Level Security (RLS) policies via transaction-local `set_config('app.current_tenant_id', :tid, true)`.
  - Tables: `tenants`, `api_keys`, `documents`, `chunks`, `chat_messages`, `leads`, `quota_events`, `retention_jobs`, `webhook_events`, `audit_logs`.
- **Auth & Security**:
  - Keyed HMAC-SHA256 API key hashing (`API_KEY_PEPPER`) with prefix lookup and constant-time verification.
  - Per-tenant `allowed_origins` allowlist check (exact origin and wildcard subdomains like `https://*.example.com`).
  - Prompt-injection guard (control-char stripping, max length, regex/heuristic scoring, audit log on block).
  - Per-tenant sliding-window rate limiter (Redis optional, in-memory fallback) + per-tenant circuit breaker.
- **Quota & Alert State Machine**:
  - Tracks `monthly_quota`, `tokens_used`, `warned_90`, `exhausted_100`, `plan_expiry`.
  - Atomic `SELECT ... FOR UPDATE` pre-check before calling any LLM and atomic post-usage consumption.
  - Crossing `>= 90%` fires **one** background alert (email, webhook, Telegram).
  - Reaching `100%` halts AI generation and returns a graceful lead-capture fallback.
- **Sequential LLM Fallback Chain** (never parallel):
  - `Cache` (tenant-scoped) → `Google Gemini` (primary) → `Groq` (backup 1) → `OpenAI / OpenRouter` (backup 2) → `Safe Mode` (lead capture + critical Telegram alert).
  - Hard 6s timeout per provider, per-provider circuit breaker (opens after 3 consecutive failures), unified token accounting.
- **Billing Webhook**:
  - `POST /webhooks/payment` with raw-body HMAC-SHA256 verification (optional replay timestamp check via `X-Webhook-Timestamp`).
  - Idempotency deduplication via `webhook_events` (`UNIQUE(provider, event_id)`).
  - Activates/extends `1d`, `1m`, `3m`, `6m`, `1y` plans from `max(now, current_plan_expiry)` and resets monthly quota.
- **Health & Observability**:
  - `GET /health` (DB + pgvector + LLM circuit breaker states) and `GET /health/live`.
  - Structured JSON logs enriched with `trace_id` and `tenant_id`.
  - Async Telegram alert helper (`app/services/alerts.py`).

## Quick Start
```bash
cp env.example .env
# Edit .env with strong secrets and LLM API keys

docker compose up --build
```

### Local Development (without Docker for API)
```bash
python -m venv .venv
source .venv/bin/activate  # or .venv\Scripts\activate on Windows
pip install -r requirements.txt

# Apply migrations (ensure PostgreSQL + pgvector is running)
alembic upgrade head

uvicorn app.main:app --reload
```

## Example Requests

### 1. Create a tenant (Admin)
```bash
curl -X POST http://localhost:8000/admin/tenants \
  -H "X-Admin-Key: $ADMIN_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Acme Corp",
    "slug": "acme-corp",
    "plan_code": "1m",
    "allowed_origins": ["https://acme.com", "https://*.acme.com"],
    "alert_email": "ops@acme.com"
  }'
```

### 2. Ingest a knowledge base document
```bash
curl -X POST http://localhost:8000/v1/documents \
  -H "X-API-Key: sk_live_..." \
  -H "Origin: https://acme.com" \
  -H "Content-Type: application/json" \
  -d '{"title": "Pricing FAQ", "content": "Starter plan costs $29/month..."}'
```

### 3. Chat
```bash
curl -X POST http://localhost:8000/v1/chat \
  -H "X-API-Key: sk_live_..." \
  -H "Origin: https://acme.com" \
  -H "Content-Type: application/json" \
  -d '{"session_id": "sess-123", "message": "How much is the Starter plan?"}'
```

### 4. Signed Billing Webhook
```bash
BODY='{"event_id":"evt_001","event_type":"payment.succeeded","tenant_id":"<UUID>","plan_code":"3m"}'
SIG=$(python -c "import hmac,hashlib,os; print(hmac.new(os.environ['PAYMENT_WEBHOOK_SECRET'].encode(), b'$BODY', hashlib.sha256).hexdigest())")
curl -X POST http://localhost:8000/webhooks/payment \
  -H "X-Webhook-Signature: sha256=$SIG" \
  -H "Content-Type: application/json" \
  -d "$BODY"
```

## Knowledge Training & RAG Pipeline Endpoints (`/v1/knowledge`)
- `POST /v1/knowledge/crawl` — Queue async website crawl (`max_pages=50`, `max_text_mb=10.0`, strips nav/footer/scripts, deduplicates URLs, SSRF-protected)
- `GET /v1/knowledge/sources` — List configured crawl sources & auto-refresh schedules
- `POST /v1/knowledge/sources/{source_id}/recrawl` — 1-click re-crawl (skips unchanged chunks via SHA-256 hash & removes stale chunks from deleted pages)
- `PATCH /v1/knowledge/sources/{source_id}` — Enable/disable scheduled refresh & interval
- `GET /v1/knowledge/jobs` / `GET /v1/knowledge/jobs/{job_id}` — Check async background ingestion job status & chunk stats
- `POST /v1/knowledge/upload/pdf` — Async PDF upload ingestion
- `POST /v1/knowledge/upload/txt` — Async TXT/Markdown upload ingestion
- `POST /v1/knowledge/upload/faq` — Async FAQ upload (JSON, CSV, or `Q:/A:` text)
- `GET/POST /v1/knowledge/qa-overrides` & `PUT/DELETE /v1/knowledge/qa-overrides/{id}` — Manual Approved Q&A Overrides (boosted above crawled pages)
- `GET /v1/knowledge/unanswered` & `POST /v1/knowledge/unanswered/{id}/resolve` — Client dashboard unanswered-question tracker with 1-click promotion to an Approved Q&A Override

## Running Unit Tests
```bash
pytest -v
```
