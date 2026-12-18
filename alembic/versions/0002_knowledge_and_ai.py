"""Add personal RAG knowledge base and AI research reports tables.

Revision ID: 0002_knowledge_and_ai
Revises: 0001_initial_schema
Create Date: 2026-12-16 09:00:00+00:00
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0002_knowledge_and_ai"
down_revision: Union[str, Sequence[str], None] = "0001_initial_schema"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
_UTC_DT = sa.DateTime(timezone=True)


def upgrade() -> None:
    op.create_table(
        "knowledge_documents",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("source_key", sa.String(length=255), nullable=False),
        sa.Column("title", sa.String(length=255), nullable=False),
        sa.Column("doc_type", sa.String(length=32), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("raw_content", sa.Text(), nullable=False),
        sa.Column("metadata_json", _JSON, nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("created_at", _UTC_DT, nullable=False),
        sa.Column("updated_at", _UTC_DT, nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "source_key", "version", name="uq_knowledge_doc_source_version"
        ),
    )
    op.create_index(
        "ix_knowledge_documents_source_key",
        "knowledge_documents",
        ["source_key"],
        unique=False,
    )
    op.create_index(
        "ix_knowledge_documents_content_hash",
        "knowledge_documents",
        ["content_hash"],
        unique=False,
    )
    op.create_index(
        "ix_knowledge_docs_type_active",
        "knowledge_documents",
        ["doc_type", "is_active"],
        unique=False,
    )

    op.create_table(
        "knowledge_chunks",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("document_id", sa.String(length=36), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("token_estimate", sa.Integer(), nullable=False),
        sa.Column("keywords_json", _JSON, nullable=False),
        sa.Column("metadata_json", _JSON, nullable=True),
        sa.Column("created_at", _UTC_DT, nullable=False),
        sa.ForeignKeyConstraint(
            ["document_id"], ["knowledge_documents.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "document_id", "chunk_index", name="uq_knowledge_chunk_doc_idx"
        ),
    )

    op.create_table(
        "ai_research_reports",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("account_id", sa.String(length=36), nullable=True),
        sa.Column("instrument_id", sa.String(length=36), nullable=True),
        sa.Column("evaluation_id", sa.String(length=36), nullable=True),
        sa.Column("symbol", sa.String(length=64), nullable=False),
        sa.Column("trigger_timeframe", sa.String(length=16), nullable=False),
        sa.Column("analysis_mode", sa.String(length=32), nullable=False),
        sa.Column("provider", sa.String(length=32), nullable=True),
        sa.Column("model", sa.String(length=64), nullable=True),
        sa.Column("is_reliable", sa.Boolean(), nullable=False),
        sa.Column("facts_json", _JSON, nullable=False),
        sa.Column("calculations_json", _JSON, nullable=False),
        sa.Column("interpretation", sa.Text(), nullable=True),
        sa.Column("uncertainty_notes_json", _JSON, nullable=False),
        sa.Column("cited_sources_json", _JSON, nullable=False),
        sa.Column("token_usage_json", _JSON, nullable=True),
        sa.Column("created_at", _UTC_DT, nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["evaluation_id"], ["strategy_evaluations.id"], ondelete="SET NULL"
        ),
        sa.ForeignKeyConstraint(
            ["instrument_id"], ["instruments.id"], ondelete="SET NULL"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_ai_reports_symbol_created",
        "ai_research_reports",
        ["symbol", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("ix_ai_reports_symbol_created", table_name="ai_research_reports")
    op.drop_table("ai_research_reports")
    op.drop_table("knowledge_chunks")
    op.drop_index("ix_knowledge_docs_type_active", table_name="knowledge_documents")
    op.drop_index("ix_knowledge_documents_content_hash", table_name="knowledge_documents")
    op.drop_index("ix_knowledge_documents_source_key", table_name="knowledge_documents")
    op.drop_table("knowledge_documents")
