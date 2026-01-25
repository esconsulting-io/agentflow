"""DB-first architecture schema cleanup.

Revision ID: 033_db_first_schema
Revises: 032_no_self_ref
Create Date: 2026-01-24

This migration prepares the schema for full DB-first architecture:
1. Drop is_system_agent column from agents (redundant with implementation_type)
2. Rename agent_relationships table to agent_subagents (clearer naming)
3. Drop agent_id column from tools (tool assignments via agent_tools table)
4. Migrate implementation_type values: 'code' -> 'system', 'dynamic' -> 'user'
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "033_db_first_schema"
down_revision = "032_no_self_ref"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Apply DB-first schema changes."""
    
    # =========================================================================
    # Step 1: Migrate implementation_type values BEFORE dropping is_system_agent
    # =========================================================================
    
    # Update 'code' -> 'system' and 'dynamic' -> 'user'
    op.execute("""
        UPDATE agents 
        SET implementation_type = CASE
            WHEN implementation_type = 'code' THEN 'system'
            WHEN implementation_type = 'dynamic' THEN 'user'
            ELSE implementation_type
        END
    """)
    
    # Update default value for implementation_type column
    op.alter_column(
        "agents",
        "implementation_type",
        server_default="system"
    )
    
    # =========================================================================
    # Step 2: Drop is_system_agent column from agents
    # =========================================================================
    
    # Drop index first
    op.execute('DROP INDEX IF EXISTS "idx_agents_system_agent"')
    
    # Drop the column
    op.drop_column("agents", "is_system_agent")
    
    # =========================================================================
    # Step 3: Rename agent_relationships table to agent_subagents
    # =========================================================================
    
    # First drop the check constraint added in migration 032
    op.drop_constraint("no_self_reference", "agent_relationships", type_="check")
    
    # Rename the table
    op.rename_table("agent_relationships", "agent_subagents")
    
    # Recreate the check constraint on the new table
    op.create_check_constraint(
        "no_self_reference",
        "agent_subagents",
        "parent_id != child_id"
    )
    
    # Rename indexes to match new table name
    op.execute('ALTER INDEX IF EXISTS "idx_agent_relationships_parent" RENAME TO "idx_agent_subagents_parent"')
    op.execute('ALTER INDEX IF EXISTS "idx_agent_relationships_child" RENAME TO "idx_agent_subagents_child"')
    
    # =========================================================================
    # Step 4: Drop agent_id column from tools table
    # =========================================================================
    
    # Drop indexes that reference agent_id
    op.execute('DROP INDEX IF EXISTS "idx_tools_agent_id"')
    op.execute('DROP INDEX IF EXISTS "idx_tools_agent_active"')
    op.execute('DROP INDEX IF EXISTS "idx_tools_agent_name_unique"')
    
    # Drop FK constraint
    op.execute('ALTER TABLE "tools" DROP CONSTRAINT IF EXISTS "tools_agent_id_fkey"')
    
    # Drop the column
    op.drop_column("tools", "agent_id")
    
    # Create a new unique index on tool name (globally unique within tenant DB)
    op.create_index("idx_tools_name_unique", "tools", ["name"], unique=True)


def downgrade() -> None:
    """Revert DB-first schema changes."""
    
    # =========================================================================
    # Step 1: Re-add agent_id column to tools
    # =========================================================================
    
    # Drop the new unique index
    op.drop_index("idx_tools_name_unique", table_name="tools")
    
    # Add back agent_id column (nullable initially)
    op.add_column(
        "tools",
        sa.Column("agent_id", sa.String(255), nullable=True)
    )
    
    # Set a default agent_id for existing tools (MainAgent's ID)
    op.execute("""
        UPDATE tools 
        SET agent_id = (SELECT agent_id FROM agents WHERE name = 'MainAgent' LIMIT 1)
        WHERE agent_id IS NULL
    """)
    
    # Make it non-nullable and add FK
    op.alter_column("tools", "agent_id", nullable=False)
    op.create_foreign_key(
        "tools_agent_id_fkey",
        "tools",
        "agents",
        ["agent_id"],
        ["agent_id"],
        ondelete="CASCADE"
    )
    
    # Recreate indexes
    op.create_index("idx_tools_agent_id", "tools", ["agent_id"])
    op.create_index("idx_tools_agent_active", "tools", ["agent_id", "is_active"])
    op.create_index("idx_tools_agent_name_unique", "tools", ["agent_id", "name"], unique=True)
    
    # =========================================================================
    # Step 2: Rename agent_subagents back to agent_relationships
    # =========================================================================
    
    # Drop check constraint
    op.drop_constraint("no_self_reference", "agent_subagents", type_="check")
    
    # Rename indexes back
    op.execute('ALTER INDEX IF EXISTS "idx_agent_subagents_parent" RENAME TO "idx_agent_relationships_parent"')
    op.execute('ALTER INDEX IF EXISTS "idx_agent_subagents_child" RENAME TO "idx_agent_relationships_child"')
    
    # Rename table
    op.rename_table("agent_subagents", "agent_relationships")
    
    # Recreate check constraint
    op.create_check_constraint(
        "no_self_reference",
        "agent_relationships",
        "parent_id != child_id"
    )
    
    # =========================================================================
    # Step 3: Re-add is_system_agent column
    # =========================================================================
    
    op.add_column(
        "agents",
        sa.Column("is_system_agent", sa.Boolean(), server_default=sa.text("false"), nullable=False)
    )
    
    # Populate based on implementation_type
    op.execute("""
        UPDATE agents 
        SET is_system_agent = (implementation_type = 'system')
    """)
    
    # Recreate index
    op.create_index("idx_agents_system_agent", "agents", ["is_system_agent"])
    
    # =========================================================================
    # Step 4: Revert implementation_type values
    # =========================================================================
    
    op.execute("""
        UPDATE agents 
        SET implementation_type = CASE
            WHEN implementation_type = 'system' THEN 'code'
            WHEN implementation_type = 'user' THEN 'dynamic'
            ELSE implementation_type
        END
    """)
    
    op.alter_column(
        "agents",
        "implementation_type",
        server_default="code"
    )
