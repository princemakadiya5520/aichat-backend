"""Add RAG knowledge pipeline tables (crawl_sources, ingestion_jobs, qa_overrides, unanswered_questions) and chunk citation/hash columns.

Revision ID: 0002_rag_knowledge_pipeline
Revises: 0001_initial_schema
Create Date: 2026-12-26 11:00:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0002_rag_knowledge_pipeline"
down_revision: Union[str, None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NEW_RLS_TABLES = (
    "crawl_sources",
    "ingestion_jobs",
    "qa_overrides",
    "unanswered_questions",
)


def upgrade() -> None:
    # crawl_sources
    op.create_table(
        "crawl_sources",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("root_url", sa.String(1000), nullable=False),
        sa.Column("max_pages", sa.Integer(), nullable=False, server_default="50"),
        sa.Column("max_text_mb", sa.Float(), nullable=False, server_default="10.0"),
        sa.Column("refresh_interval_hours", sa.Integer(), nullable=True),
        sa.Column("auto_refresh_enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("status", sa.String(32), nullable=False, server_default="idle"),
        sa.Column("last_crawled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_crawl_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("tenant_id", "root_url", name="uq_crawl_sources_tenant_root_url"),
    )
    op.create_index("ix_crawl_sources_tenant_created", "crawl_sources", ["tenant_id", "created_at"])
    op.create_index("ix_crawl_sources_due_refresh", "crawl_sources", ["auto_refresh_enabled", "next_crawl_at"])

    # ingestion_jobs
    op.create_table(
        "ingestion_jobs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("crawl_source_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("crawl_sources.id", ondelete="SET NULL"), nullable=True),
        sa.Column("job_type", sa.String(40), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="queued"),
        sa.Column("target_url", sa.String(1000), nullable=True),
        sa.Column("pages_crawled", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pages_skipped", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("chunks_created", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("chunks_skipped", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("chunks_deleted", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("bytes_processed", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_ingestion_jobs_tenant_created", "ingestion_jobs", ["tenant_id", "created_at"])
    op.create_index("ix_ingestion_jobs_tenant_status", "ingestion_jobs", ["tenant_id", "status"])

    # Extend documents
    op.drop_constraint("uq_documents_tenant_hash", "documents", type_="unique")
    op.add_column(
        "documents",
        sa.Column("crawl_source_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("crawl_sources.id", ondelete="SET NULL"), nullable=True),
    )
    op.add_column("documents", sa.Column("source_type", sa.String(32), nullable=False, server_default="manual"))
    op.add_column("documents", sa.Column("last_crawled_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index("ix_documents_tenant_hash", "documents", ["tenant_id", "content_hash"])
    op.create_index("ix_documents_tenant_source_url", "documents", ["tenant_id", "source_url"])
    op.create_index("ix_documents_tenant_crawl_source", "documents", ["tenant_id", "crawl_source_id"])

    # Extend chunks
    op.add_column("chunks", sa.Column("content_hash", sa.String(64), nullable=False, server_default=""))
    op.add_column("chunks", sa.Column("source_url", sa.String(1000), nullable=True))
    op.add_column("chunks", sa.Column("title", sa.String(300), nullable=True))
    op.create_index("ix_chunks_tenant_content_hash", "chunks", ["tenant_id", "content_hash"])

    # qa_overrides
    op.create_table(
        "qa_overrides",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("documents.id", ondelete="SET NULL"), nullable=True),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("answer", sa.Text(), nullable=False),
        sa.Column("source_url", sa.String(1000), nullable=True),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="10"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_qa_overrides_tenant_active", "qa_overrides", ["tenant_id", "is_active"])

    # unanswered_questions
    op.create_table(
        "unanswered_questions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("session_id", sa.String(128), nullable=True),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("normalized_question", sa.String(500), nullable=False),
        sa.Column("best_score", sa.Float(), nullable=True),
        sa.Column("reason", sa.String(48), nullable=False, server_default="low_relevance"),
        sa.Column("occurrence_count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("status", sa.String(32), nullable=False, server_default="open"),
        sa.Column("resolved_qa_override_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("qa_overrides.id", ondelete="SET NULL"), nullable=True),
        sa.Column("trace_id", sa.String(64), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("tenant_id", "normalized_question", name="uq_unanswered_tenant_norm_question"),
    )
    op.create_index("ix_unanswered_tenant_status_count", "unanswered_questions", ["tenant_id", "status", "occurrence_count"])

    # RLS policies for new tables
    for tbl in NEW_RLS_TABLES:
        op.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY {tbl}_tenant_isolation ON {tbl} "
            f"USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid) "
            f"WITH CHECK (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid)"
        )


def downgrade() -> None:
    for tbl in NEW_RLS_TABLES:
        op.execute(f"DROP POLICY IF EXISTS {tbl}_tenant_isolation ON {tbl}")
        op.execute(f"ALTER TABLE {tbl} DISABLE ROW LEVEL SECURITY")

    op.drop_table("unanswered_questions")
    op.drop_table("qa_overrides")

    op.drop_index("ix_chunks_tenant_content_hash", table_name="chunks")
    op.drop_column("chunks", "title")
    op.drop_column("chunks", "source_url")
    op.drop_column("chunks", "content_hash")

    op.drop_index("ix_documents_tenant_crawl_source", table_name="documents")
    op.drop_index("ix_documents_tenant_source_url", table_name="documents")
    op.drop_index("ix_documents_tenant_hash", table_name="documents")
    op.drop_column("documents", "last_crawled_at")
    op.drop_column("documents", "source_type")
    op.drop_column("documents", "crawl_source_id")
    op.create_unique_constraint("uq_documents_tenant_hash", "documents", ["tenant_id", "content_hash"])

    op.drop_table("ingestion_jobs")
    op.drop_table("crawl_sources")
