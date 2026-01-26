"""Add agent_kbs junction table for agent-KB many-to-many relationships.

Revision ID: 034_agent_kbs
Revises: 033_db_first_schema
Create Date: 2026-01-25

This migration:
1. Creates the agent_kbs junction table (similar to agent_tools pattern)
2. Adds indexes for efficient querying
3. Migrates existing data from agents.knowledge_bases JSON column
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = "034_agent_kbs"
down_revision = "033_db_first_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Create agent_kbs junction table and migrate existing data."""
    
    # =========================================================================
    # Step 1: Create agent_kbs junction table
    # =========================================================================
    op.create_table(
        "agent_kbs",
        sa.Column("agent_id", sa.String(255), nullable=False),
        sa.Column("kb_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("config", postgresql.JSONB(), nullable=False, server_default="{}"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.ForeignKeyConstraint(["agent_id"], ["agents.agent_id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["kb_id"], ["knowledge_bases.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("agent_id", "kb_id"),
    )
    
    # =========================================================================
    # Step 2: Create indexes for efficient querying
    # =========================================================================
    op.create_index("idx_agent_kbs_agent", "agent_kbs", ["agent_id"])
    op.create_index("idx_agent_kbs_kb", "agent_kbs", ["kb_id"])
    op.create_index("idx_agent_kbs_active", "agent_kbs", ["is_active"])
    
    # =========================================================================
    # Step 3: Migrate existing data from agents.knowledge_bases JSON column
    # =========================================================================
    # The knowledge_bases column stores either:
    # - Array of strings (KB names/IDs)
    # - Array of objects with "name" key
    # We need to handle both cases and resolve KB names to UUIDs
    op.execute("""
        INSERT INTO agent_kbs (agent_id, kb_id, config, is_active, created_at, updated_at)
        SELECT 
            a.agent_id,
            kb.id,
            '{}',
            true,
            CURRENT_TIMESTAMP,
            CURRENT_TIMESTAMP
        FROM agents a
        CROSS JOIN LATERAL jsonb_array_elements(
            CASE 
                WHEN a.knowledge_bases IS NULL THEN '[]'::jsonb
                WHEN jsonb_typeof(a.knowledge_bases::jsonb) = 'array' THEN a.knowledge_bases::jsonb
                ELSE '[]'::jsonb
            END
        ) AS kb_elem
        JOIN knowledge_bases kb ON (
            -- Handle object format: {"name": "kb_name"}
            (jsonb_typeof(kb_elem) = 'object' AND kb.name = kb_elem->>'name')
            OR
            -- Handle string format: "kb_name" or "kb_uuid"
            (jsonb_typeof(kb_elem) = 'string' AND (
                kb.name = kb_elem#>>'{}' 
                OR kb.id::text = kb_elem#>>'{}' 
            ))
        )
        WHERE a.knowledge_bases IS NOT NULL 
          AND a.knowledge_bases::text != 'null'
          AND a.knowledge_bases::text != '[]'
        ON CONFLICT (agent_id, kb_id) DO NOTHING
    """)


def downgrade() -> None:
    """Remove agent_kbs table."""
    
    # Drop indexes first
    op.drop_index("idx_agent_kbs_active", table_name="agent_kbs")
    op.drop_index("idx_agent_kbs_kb", table_name="agent_kbs")
    op.drop_index("idx_agent_kbs_agent", table_name="agent_kbs")
    
    # Drop table
    op.drop_table("agent_kbs")
