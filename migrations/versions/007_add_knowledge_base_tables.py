"""Add knowledge base tables for PGVector storage

Revision ID: 007_kb_tables
Revises: 006_add_display_metadata_to_tool_calls
Create Date: 2025-11-08 21:00:00.000000

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = '7a8b9c0d1e2f'
down_revision = '6f7g8h9i0j1k'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Enable pgvector extension
    op.execute('CREATE EXTENSION IF NOT EXISTS vector')
    
    # Create knowledge_bases table
    op.create_table('knowledge_bases',
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('config', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('s3_bucket', sa.String(length=255), nullable=True),
        sa.Column('s3_prefix', sa.String(length=500), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.text('true')),
        sa.Column('extra_metadata', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.PrimaryKeyConstraint('id')
    )
    op.create_index('idx_knowledge_bases_name', 'knowledge_bases', ['name'], unique=True)
    op.create_index('idx_knowledge_bases_is_active', 'knowledge_bases', ['is_active'], unique=False)
    op.create_index('idx_knowledge_bases_created_at', 'knowledge_bases', ['created_at'], unique=False)
    
    # Create kb_documents table with pgvector support
    # Note: embedding column will be added by PGVectorDB._bootstrap() with correct dimensions
    op.create_table('kb_documents',
        sa.Column('id', sa.String(length=255), nullable=False),
        sa.Column('kb_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('document_id', sa.String(length=255), nullable=False),
        sa.Column('chunk_index', sa.Integer(), nullable=False),
        sa.Column('content', sa.Text(), nullable=False),
        sa.Column('chunk_metadata', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        
        # File tracking for incremental updates
        sa.Column('source_file', sa.String(length=500), nullable=False),
        sa.Column('s3_key', sa.String(length=1000), nullable=True),
        sa.Column('file_hash', sa.String(length=64), nullable=True),
        sa.Column('file_modified_at', sa.DateTime(), nullable=True),
        sa.Column('s3_etag', sa.String(length=255), nullable=True),
        
        sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.text('CURRENT_TIMESTAMP')),
        sa.ForeignKeyConstraint(['kb_id'], ['knowledge_bases.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('kb_id', 'document_id', 'chunk_index', name='uq_kb_document_chunk')
    )
    
    # Add embedding column with dynamic dimensions (384 for SentenceTransformer, 1536 for OpenAI)
    # Using 384 as default since that's what we use
    op.execute('ALTER TABLE kb_documents ADD COLUMN embedding VECTOR(384)')
    
    # Create indexes for efficient querying
    op.create_index('idx_kb_documents_kb_id', 'kb_documents', ['kb_id'], unique=False)
    op.create_index('idx_kb_documents_document_id', 'kb_documents', ['document_id'], unique=False)
    op.create_index('idx_kb_documents_kb_chunk', 'kb_documents', ['kb_id', 'chunk_index'], unique=False)
    op.create_index('idx_kb_documents_file_hash', 'kb_documents', ['file_hash'], unique=False)
    op.create_index('idx_kb_documents_s3_key', 'kb_documents', ['s3_key'], unique=False)
    
    # Note: Vector column will be added dynamically by PGVectorDB when embedding dimension is known
    # This allows flexibility for different embedding models with different dimensions


def downgrade() -> None:
    # Drop tables in reverse order (respects foreign keys)
    op.drop_table('kb_documents')
    op.drop_table('knowledge_bases')
    
    # Note: We don't drop the vector extension as other parts of the system might use it

