"""Add PostgreSQL full-text search to kb_documents

Revision ID: 016_add_fts_to_kb_documents
Revises: 015_update_emails_agent_icon
Create Date: 2025-01-17 14:00:00.000000

Adds content_tsvector column with GIN index for efficient full-text search
on kb_documents table. This replaces the in-memory BM25 implementation with
persistent, scalable PostgreSQL native full-text search.
"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = '016_add_fts_to_kb_documents'
down_revision = '015_update_emails_agent_icon'
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add full-text search support to kb_documents table."""
    
    conn = op.get_bind()
    
    # Add content_tsvector column as a generated column
    # GENERATED ALWAYS AS ensures it auto-updates when content changes
    # Using 'english' configuration provides stemming (e.g., "run" matches "running")
    conn.execute(
        sa.text("""
            ALTER TABLE kb_documents 
            ADD COLUMN content_tsvector TSVECTOR 
            GENERATED ALWAYS AS (to_tsvector('english', content)) STORED
        """)
    )
    
    # Create GIN (Generalized Inverted Index) for fast full-text search
    # GIN indexes are ideal for tsvector columns and enable efficient text search
    conn.execute(
        sa.text("""
            CREATE INDEX idx_kb_documents_fts 
            ON kb_documents 
            USING GIN(content_tsvector)
        """)
    )


def downgrade() -> None:
    """Remove full-text search support from kb_documents table."""
    
    conn = op.get_bind()
    
    # Drop the GIN index
    conn.execute(sa.text("DROP INDEX IF EXISTS idx_kb_documents_fts"))
    
    # Drop the content_tsvector column
    conn.execute(sa.text("ALTER TABLE kb_documents DROP COLUMN IF EXISTS content_tsvector"))

