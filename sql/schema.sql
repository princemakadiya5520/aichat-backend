-- Production Multi-Tenant AI Support Chatbot SaaS Schema
-- PostgreSQL 15+ with pgvector extension and Row-Level Security (RLS)

CREATE EXTENSION IF NOT EXISTS "pgcrypto";
CREATE EXTENSION IF NOT EXISTS "vector";

-- 1. tenants
CREATE TABLE IF NOT EXISTS tenants (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name VARCHAR(200) NOT NULL,
    slug VARCHAR(100) NOT NULL UNIQUE,
    status VARCHAR(32) NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended', 'expired')),
    plan_code VARCHAR(16) NOT NULL DEFAULT '1m' CHECK (plan_code IN ('1d', '1m', '3m', '6m', '1y')),
    allowed_origins VARCHAR(255)[] NOT NULL DEFAULT '{}',
    system_prompt TEXT NOT NULL DEFAULT 'You are a helpful website support assistant. Answer concisely using the provided context.',
    monthly_quota BIGINT NOT NULL DEFAULT 250000 CHECK (monthly_quota >= 0),
    tokens_used BIGINT NOT NULL DEFAULT 0 CHECK (tokens_used >= 0),
    warned_90 BOOLEAN NOT NULL DEFAULT FALSE,
    exhausted_100 BOOLEAN NOT NULL DEFAULT FALSE,
    plan_expiry TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    alert_email VARCHAR(255),
    alert_webhook_url VARCHAR(500),
    alert_telegram_chat_id VARCHAR(64),
    retention_days INTEGER NOT NULL DEFAULT 90 CHECK (retention_days >= 1),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_tenants_status ON tenants (status);

-- 2. api_keys
CREATE TABLE IF NOT EXISTS api_keys (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    name VARCHAR(120) NOT NULL DEFAULT 'default',
    key_prefix VARCHAR(32) NOT NULL,
    key_hash VARCHAR(128) NOT NULL UNIQUE,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    last_used_at TIMESTAMPTZ,
    expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_api_keys_key_prefix ON api_keys (key_prefix);
CREATE INDEX IF NOT EXISTS ix_api_keys_tenant_active ON api_keys (tenant_id, is_active);

-- 2b. crawl_sources (website crawl configs & scheduled refresh)
CREATE TABLE IF NOT EXISTS crawl_sources (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    root_url VARCHAR(1000) NOT NULL,
    max_pages INTEGER NOT NULL DEFAULT 50 CHECK (max_pages >= 1),
    max_text_mb DOUBLE PRECISION NOT NULL DEFAULT 10.0 CHECK (max_text_mb > 0),
    refresh_interval_hours INTEGER CHECK (refresh_interval_hours IS NULL OR refresh_interval_hours >= 1),
    auto_refresh_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    status VARCHAR(32) NOT NULL DEFAULT 'idle',
    last_crawled_at TIMESTAMPTZ,
    next_crawl_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_crawl_sources_tenant_root_url UNIQUE (tenant_id, root_url)
);
CREATE INDEX IF NOT EXISTS ix_crawl_sources_tenant_created ON crawl_sources (tenant_id, created_at);
CREATE INDEX IF NOT EXISTS ix_crawl_sources_due_refresh ON crawl_sources (auto_refresh_enabled, next_crawl_at);

-- 2c. ingestion_jobs (async background ingestion tracker)
CREATE TABLE IF NOT EXISTS ingestion_jobs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    crawl_source_id UUID REFERENCES crawl_sources(id) ON DELETE SET NULL,
    job_type VARCHAR(40) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'queued',
    target_url VARCHAR(1000),
    pages_crawled INTEGER NOT NULL DEFAULT 0,
    pages_skipped INTEGER NOT NULL DEFAULT 0,
    chunks_created INTEGER NOT NULL DEFAULT 0,
    chunks_skipped INTEGER NOT NULL DEFAULT 0,
    chunks_deleted INTEGER NOT NULL DEFAULT 0,
    bytes_processed BIGINT NOT NULL DEFAULT 0,
    error_message TEXT,
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_ingestion_jobs_tenant_created ON ingestion_jobs (tenant_id, created_at);
CREATE INDEX IF NOT EXISTS ix_ingestion_jobs_tenant_status ON ingestion_jobs (tenant_id, status);

-- 3. documents
CREATE TABLE IF NOT EXISTS documents (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    crawl_source_id UUID REFERENCES crawl_sources(id) ON DELETE SET NULL,
    title VARCHAR(300) NOT NULL,
    source_url VARCHAR(1000),
    source_type VARCHAR(32) NOT NULL DEFAULT 'manual',
    content_hash VARCHAR(64) NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'indexed',
    chunk_count INTEGER NOT NULL DEFAULT 0,
    last_crawled_at TIMESTAMPTZ,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_documents_tenant_created ON documents (tenant_id, created_at);
CREATE INDEX IF NOT EXISTS ix_documents_tenant_hash ON documents (tenant_id, content_hash);
CREATE INDEX IF NOT EXISTS ix_documents_tenant_source_url ON documents (tenant_id, source_url);
CREATE INDEX IF NOT EXISTS ix_documents_tenant_crawl_source ON documents (tenant_id, crawl_source_id);

-- 4. chunks (pgvector cosine HNSW index)
CREATE TABLE IF NOT EXISTS chunks (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    document_id UUID NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    content TEXT NOT NULL,
    content_hash VARCHAR(64) NOT NULL DEFAULT '',
    source_url VARCHAR(1000),
    title VARCHAR(300),
    token_count INTEGER NOT NULL DEFAULT 0,
    embedding vector(768) NOT NULL,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_chunks_tenant_doc ON chunks (tenant_id, document_id);
CREATE INDEX IF NOT EXISTS ix_chunks_tenant_content_hash ON chunks (tenant_id, content_hash);
CREATE INDEX IF NOT EXISTS ix_chunks_embedding_hnsw
    ON chunks USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

-- 4b. qa_overrides (manual approved Q&A overrides)
CREATE TABLE IF NOT EXISTS qa_overrides (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    document_id UUID REFERENCES documents(id) ON DELETE SET NULL,
    question TEXT NOT NULL,
    answer TEXT NOT NULL,
    source_url VARCHAR(1000),
    priority INTEGER NOT NULL DEFAULT 10,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_qa_overrides_tenant_active ON qa_overrides (tenant_id, is_active);

-- 4c. unanswered_questions (client dashboard tracker)
CREATE TABLE IF NOT EXISTS unanswered_questions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    session_id VARCHAR(128),
    question TEXT NOT NULL,
    normalized_question VARCHAR(500) NOT NULL,
    best_score DOUBLE PRECISION,
    reason VARCHAR(48) NOT NULL DEFAULT 'low_relevance',
    occurrence_count INTEGER NOT NULL DEFAULT 1,
    status VARCHAR(32) NOT NULL DEFAULT 'open',
    resolved_qa_override_id UUID REFERENCES qa_overrides(id) ON DELETE SET NULL,
    trace_id VARCHAR(64),
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_unanswered_tenant_norm_question UNIQUE (tenant_id, normalized_question)
);
CREATE INDEX IF NOT EXISTS ix_unanswered_tenant_status_count
    ON unanswered_questions (tenant_id, status, occurrence_count);

-- 5. chat_messages
CREATE TABLE IF NOT EXISTS chat_messages (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    session_id VARCHAR(128) NOT NULL,
    role VARCHAR(24) NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
    content TEXT NOT NULL,
    provider VARCHAR(40),
    model VARCHAR(100),
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    latency_ms INTEGER,
    cached BOOLEAN NOT NULL DEFAULT FALSE,
    fallback_triggered BOOLEAN NOT NULL DEFAULT FALSE,
    trace_id VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_chat_messages_tenant_session_created
    ON chat_messages (tenant_id, session_id, created_at);
CREATE INDEX IF NOT EXISTS ix_chat_messages_tenant_created
    ON chat_messages (tenant_id, created_at);

-- 6. leads
CREATE TABLE IF NOT EXISTS leads (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    session_id VARCHAR(128),
    name VARCHAR(200),
    email VARCHAR(255) NOT NULL,
    phone VARCHAR(64),
    company VARCHAR(200),
    message TEXT,
    source_reason VARCHAR(64) NOT NULL DEFAULT 'widget',
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_leads_tenant_created ON leads (tenant_id, created_at);
CREATE INDEX IF NOT EXISTS ix_leads_tenant_email ON leads (tenant_id, email);

-- 7. quota_events
CREATE TABLE IF NOT EXISTS quota_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    event_type VARCHAR(48) NOT NULL,
    delta_tokens BIGINT NOT NULL DEFAULT 0,
    tokens_used_after BIGINT NOT NULL DEFAULT 0,
    monthly_quota_snapshot BIGINT NOT NULL DEFAULT 0,
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    trace_id VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_quota_events_tenant_created ON quota_events (tenant_id, created_at);
CREATE INDEX IF NOT EXISTS ix_quota_events_tenant_type ON quota_events (tenant_id, event_type);

-- 8. retention_jobs
CREATE TABLE IF NOT EXISTS retention_jobs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    job_type VARCHAR(64) NOT NULL DEFAULT 'chat_messages_purge',
    retention_days INTEGER NOT NULL,
    status VARCHAR(32) NOT NULL DEFAULT 'pending',
    records_deleted INTEGER NOT NULL DEFAULT 0,
    error_message TEXT,
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_retention_jobs_tenant_created ON retention_jobs (tenant_id, created_at);

-- 9. webhook_events (idempotency log)
CREATE TABLE IF NOT EXISTS webhook_events (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    provider VARCHAR(64) NOT NULL DEFAULT 'payment',
    event_id VARCHAR(128) NOT NULL,
    event_type VARCHAR(64) NOT NULL,
    signature_valid BOOLEAN NOT NULL DEFAULT TRUE,
    status VARCHAR(32) NOT NULL DEFAULT 'processed',
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    processed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_webhook_events_provider_event_id UNIQUE (provider, event_id)
);
CREATE INDEX IF NOT EXISTS ix_webhook_events_tenant_event ON webhook_events (tenant_id, event_id);

-- 10. audit_logs
CREATE TABLE IF NOT EXISTS audit_logs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    tenant_id UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
    actor_type VARCHAR(32) NOT NULL,
    actor_id VARCHAR(128),
    action VARCHAR(100) NOT NULL,
    resource_type VARCHAR(64),
    resource_id VARCHAR(128),
    ip_address VARCHAR(64),
    user_agent VARCHAR(500),
    trace_id VARCHAR(64),
    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS ix_audit_logs_tenant_created ON audit_logs (tenant_id, created_at);
CREATE INDEX IF NOT EXISTS ix_audit_logs_tenant_action ON audit_logs (tenant_id, action);

-- Defense-in-depth: PostgreSQL Row-Level Security (RLS)
-- Note: The application runs `SELECT set_config('app.current_tenant_id', :tid, true)`
-- on every transaction. Use a non-superuser app DB role in production so RLS is enforced.
DO $$
DECLARE
    tbl TEXT;
BEGIN
    FOREACH tbl IN ARRAY ARRAY[
        'crawl_sources',
        'ingestion_jobs',
        'documents',
        'chunks',
        'qa_overrides',
        'unanswered_questions',
        'chat_messages',
        'leads',
        'quota_events',
        'retention_jobs',
        'webhook_events',
        'audit_logs'
    ]
    LOOP
        EXECUTE format('ALTER TABLE %I ENABLE ROW LEVEL SECURITY;', tbl);
        EXECUTE format('DROP POLICY IF EXISTS %I ON %I;', tbl || '_tenant_isolation', tbl);
        EXECUTE format(
            'CREATE POLICY %I ON %I USING (tenant_id = NULLIF(current_setting(''app.current_tenant_id'', true), '''')::uuid) ' ||
            'WITH CHECK (tenant_id = NULLIF(current_setting(''app.current_tenant_id'', true), '''')::uuid);',
            tbl || '_tenant_isolation',
            tbl
        );
    END LOOP;
END $$;

-- tenants table itself can also be scoped when app.current_tenant_id is set
-- (note: admin provisioning role bypasses RLS or sets the session var explicitly)
ALTER TABLE api_keys ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS api_keys_tenant_isolation ON api_keys;
CREATE POLICY api_keys_tenant_isolation ON api_keys
    USING (
        current_setting('app.current_tenant_id', true) IS NULL
        OR current_setting('app.current_tenant_id', true) = ''
        OR tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
    )
    WITH CHECK (
        tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid
    );
