"""Add enrichment cache and task tracking tables

Revision ID: 008_enrichment_cache
Revises: 007_add_knowledge_base_tables
Create Date: 2024-11-09 12:00:00.000000

"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = "008_enrichment_cache"
down_revision = "007_add_knowledge_base_tables"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create enrichment cache table."""
    
    # Enrichment cache table for storing LLM enrichment results
    op.create_table(
        "enrichment_cache",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("cache_key", sa.Text, nullable=False, index=True, unique=True),
        sa.Column("content_hash", sa.Text, nullable=False, index=True),
        sa.Column("schema_hash", sa.Text, nullable=False),
        sa.Column("enriched_metadata", postgresql.JSONB, nullable=False),
        sa.Column("model_used", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("accessed_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("access_count", sa.Integer, nullable=False, default=0),
    )
    
    # Create indexes for efficient lookups
    op.create_index(
        "idx_enrichment_cache_content_schema",
        "enrichment_cache",
        ["content_hash", "schema_hash"],
    )
    op.create_index(
        "idx_enrichment_cache_expires",
        "enrichment_cache",
        ["expires_at"],
    )


def downgrade() -> None:
    """Drop enrichment cache table."""
    op.drop_table("enrichment_cache")

