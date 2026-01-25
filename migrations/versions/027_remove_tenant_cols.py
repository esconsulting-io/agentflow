"""Remove tenant isolation columns for database-per-tenant architecture.

With the database-per-tenant architecture,
each tenant gets their own PostgreSQL database. This means:
- The `tenants` table is no longer needed (tenant registry in DynamoDB)
- `tenant_id` columns are no longer needed (the database IS the tenant)
- `tenant_settings` table is no longer needed (settings per tenant DB)

We keep:
- `users` table for storing user info within each tenant database
- `user_settings` table for user preferences
- `created_by_user_id` columns for audit trails (stored as Auth0 user ID string)

Revision ID: 027_no_tenant
Revises: 026_user_model_gpt_5_2
Create Date: 2026-01-22
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "027_no_tenant"
down_revision: Union[str, None] = "026_user_model_gpt_5_2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """
    Remove tenant isolation columns and tables.
    
    In database-per-tenant architecture, the database itself provides isolation,
    so tenant_id columns and the tenants table are redundant.
    """
    
    # =========================================================================
    # Step 1: Drop foreign key constraints referencing tenants table
    # =========================================================================
    
    def _drop_fk_constraint(table: str, constraint: str) -> None:
        # Use IF EXISTS to allow reruns / partially-migrated databases.
        op.execute(f'ALTER TABLE "{table}" DROP CONSTRAINT IF EXISTS "{constraint}"')

    def _drop_index(index_name: str) -> None:
        op.execute(f'DROP INDEX IF EXISTS "{index_name}"')

    def _drop_column(table: str, column: str) -> None:
        op.execute(f'ALTER TABLE "{table}" DROP COLUMN IF EXISTS "{column}"')

    def _drop_table(table: str) -> None:
        op.execute(f'DROP TABLE IF EXISTS "{table}"')

    # Drop FK from agents.tenant_id -> tenants.id
    _drop_fk_constraint("agents", "agents_tenant_id_fkey")
    
    # Drop FK from conversations.tenant_id -> tenants.id
    _drop_fk_constraint("conversations", "conversations_tenant_id_fkey")
    
    # Drop FK from knowledge_bases.tenant_id -> tenants.id
    _drop_fk_constraint("knowledge_bases", "knowledge_bases_tenant_id_fkey")
    
    # Drop FK from users.tenant_id -> tenants.id
    _drop_fk_constraint("users", "users_tenant_id_fkey")
    
    # Drop FK from user_settings.tenant_id -> tenants.id
    _drop_fk_constraint("user_settings", "user_settings_tenant_id_fkey")
    
    # Drop FK from tools.tenant_id -> tenants.id
    _drop_fk_constraint("tools", "tools_tenant_id_fkey")
    
    # Drop FK from tenant_settings.tenant_id -> tenants.id
    _drop_fk_constraint("tenant_settings", "tenant_settings_tenant_id_fkey")
    
    # =========================================================================
    # Step 2: Drop tenant-related indexes
    # =========================================================================
    
    # agents indexes
    _drop_index("idx_agents_tenant_id")
    _drop_index("idx_agents_tenant_system")
    
    # conversations indexes
    _drop_index("idx_conversations_tenant_id")
    _drop_index("idx_conversations_tenant_user")
    _drop_index("idx_conversations_tenant_updated")
    
    # knowledge_bases indexes
    _drop_index("idx_knowledge_bases_tenant_id")
    _drop_index("idx_knowledge_bases_tenant_public")
    
    # users indexes
    _drop_index("idx_users_tenant_id")
    
    # user_settings indexes
    _drop_index("idx_user_settings_tenant_id")
    
    # tools indexes
    _drop_index("idx_tools_tenant_id")
    _drop_index("idx_tools_tenant_system")
    
    # tenant_settings index (unique constraint)
    _drop_index("idx_tenant_settings_tenant_id")
    
    # tenants indexes
    _drop_index("idx_tenants_name")
    _drop_index("idx_tenants_auth0_tenant_id")
    _drop_index("idx_tenants_is_active")
    
    # llm_configurations tenant index
    _drop_index("ix_llm_configs_tenant_provider")
    
    # =========================================================================
    # Step 3: Drop tenant_id columns
    # =========================================================================
    
    _drop_column("agents", "tenant_id")
    _drop_column("conversations", "tenant_id")
    _drop_column("knowledge_bases", "tenant_id")
    _drop_column("users", "tenant_id")
    _drop_column("user_settings", "tenant_id")
    _drop_column("tools", "tenant_id")
    _drop_column("llm_configurations", "tenant_id")
    
    # =========================================================================
    # Step 4: Drop tenant_settings table (no longer needed per-DB)
    # =========================================================================
    
    _drop_table("tenant_settings")
    
    # =========================================================================
    # Step 5: Drop tenants table (tenant registry moves to DynamoDB)
    # =========================================================================
    
    _drop_table("tenants")
    
    # =========================================================================
    # Step 6: Convert user FK columns to store Auth0 user ID (string)
    # This allows audit trails without requiring users table FK
    # =========================================================================
    
    # For agents.created_by_user_id - drop FK, keep column as string
    _drop_fk_constraint("agents", "agents_created_by_user_id_fkey")
    _drop_fk_constraint("agents", "fk_agents_created_by_user_id")
    op.alter_column(
        "agents",
        "created_by_user_id",
        existing_type=postgresql.UUID(),
        type_=sa.String(255),
        existing_nullable=True,
        postgresql_using="created_by_user_id::text"
    )
    
    # For knowledge_bases.created_by_user_id - drop FK, keep column as string
    _drop_fk_constraint("knowledge_bases", "knowledge_bases_created_by_user_id_fkey")
    _drop_fk_constraint("knowledge_bases", "fk_knowledge_bases_created_by_user_id")
    op.alter_column(
        "knowledge_bases",
        "created_by_user_id",
        existing_type=postgresql.UUID(),
        type_=sa.String(255),
        existing_nullable=True,
        postgresql_using="created_by_user_id::text"
    )
    
    # For tools.created_by_user_id - drop FK, keep column as string  
    _drop_fk_constraint("tools", "tools_created_by_user_id_fkey")
    _drop_fk_constraint("tools", "fk_tools_created_by_user_id")
    op.alter_column(
        "tools",
        "created_by_user_id",
        existing_type=postgresql.UUID(),
        type_=sa.String(255),
        existing_nullable=True,
        postgresql_using="created_by_user_id::text"
    )
    
    # =========================================================================
    # Step 7: Update users table - remove tenant FK dependency
    # Keep table for local user storage but simplify structure
    # =========================================================================
    
    # Users table now just tracks users within this tenant's database
    # auth0_user_id is the primary identifier
    
    # =========================================================================
    # Step 8: Update conversations.user_id to be Auth0 user ID string
    # =========================================================================
    
    _drop_fk_constraint("conversations", "conversations_user_id_fkey")
    _drop_fk_constraint("conversations", "fk_conversations_user_id")
    op.alter_column(
        "conversations",
        "user_id",
        existing_type=postgresql.UUID(),
        type_=sa.String(255),
        existing_nullable=True,
        postgresql_using="user_id::text"
    )
    
    # =========================================================================
    # Step 9: Update user_settings.user_id to be Auth0 user ID string
    # =========================================================================
    
    _drop_fk_constraint("user_settings", "user_settings_user_id_fkey")
    _drop_fk_constraint("user_settings", "fk_user_settings_user_id")
    op.alter_column(
        "user_settings",
        "user_id",
        existing_type=postgresql.UUID(),
        type_=sa.String(255),
        existing_nullable=False,
        postgresql_using="user_id::text"
    )
    
    # =========================================================================
    # Step 10: Drop users table (user info tracked via Auth0 ID strings)
    # =========================================================================
    
    # First drop the user_settings FK that references users
    # (already done above by converting to string)
    
    # Drop users table - user identity comes from Auth0 JWT
    _drop_table("users")


def downgrade() -> None:
    """
    Restore tenant isolation columns and tables.
    
    WARNING: This is a complex downgrade. Data migration may be required
    to restore tenant_id values if the database contains data.
    """
    
    # =========================================================================
    # Step 1: Recreate users table
    # =========================================================================
    
    op.create_table(
        "users",
        sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("auth0_user_id", sa.String(255), nullable=False),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("extra_metadata", postgresql.JSONB(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("auth0_user_id"),
    )
    
    # =========================================================================
    # Step 2: Recreate tenants table
    # =========================================================================
    
    op.create_table(
        "tenants",
        sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("auth0_tenant_id", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("extra_metadata", postgresql.JSONB(), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
        sa.UniqueConstraint("auth0_tenant_id"),
    )
    
    # =========================================================================
    # Step 3: Recreate tenant_settings table
    # =========================================================================
    
    op.create_table(
        "tenant_settings",
        sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("settings", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("tenant_id"),
    )
    
    # =========================================================================
    # Step 4: Add tenant_id columns back
    # =========================================================================
    
    op.add_column("agents", sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("conversations", sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False))
    op.add_column("knowledge_bases", sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=False))
    op.add_column("tools", sa.Column("tenant_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column("llm_configurations", sa.Column("tenant_id", sa.String(255), nullable=False))
    
    # Note: users and user_settings tenant_id are part of their table creation above
    
    # =========================================================================
    # Step 5: Recreate foreign key constraints
    # =========================================================================
    
    op.create_foreign_key("agents_tenant_id_fkey", "agents", "tenants", ["tenant_id"], ["id"], ondelete="CASCADE")
    op.create_foreign_key("conversations_tenant_id_fkey", "conversations", "tenants", ["tenant_id"], ["id"], ondelete="CASCADE")
    op.create_foreign_key("knowledge_bases_tenant_id_fkey", "knowledge_bases", "tenants", ["tenant_id"], ["id"], ondelete="CASCADE")
    op.create_foreign_key("users_tenant_id_fkey", "users", "tenants", ["tenant_id"], ["id"], ondelete="CASCADE")
    op.create_foreign_key("user_settings_tenant_id_fkey", "user_settings", "tenants", ["tenant_id"], ["id"], ondelete="CASCADE")
    op.create_foreign_key("tools_tenant_id_fkey", "tools", "tenants", ["tenant_id"], ["id"], ondelete="CASCADE")
    op.create_foreign_key("tenant_settings_tenant_id_fkey", "tenant_settings", "tenants", ["tenant_id"], ["id"], ondelete="CASCADE")
    
    # =========================================================================
    # Step 6: Recreate user FK columns as UUID
    # =========================================================================
    
    op.alter_column(
        "agents",
        "created_by_user_id",
        existing_type=sa.String(255),
        type_=postgresql.UUID(as_uuid=True),
        existing_nullable=True,
        postgresql_using="created_by_user_id::uuid"
    )
    op.create_foreign_key("agents_created_by_user_id_fkey", "agents", "users", ["created_by_user_id"], ["id"], ondelete="SET NULL")
    
    op.alter_column(
        "knowledge_bases",
        "created_by_user_id",
        existing_type=sa.String(255),
        type_=postgresql.UUID(as_uuid=True),
        existing_nullable=True,
        postgresql_using="created_by_user_id::uuid"
    )
    op.create_foreign_key("knowledge_bases_created_by_user_id_fkey", "knowledge_bases", "users", ["created_by_user_id"], ["id"], ondelete="SET NULL")
    
    op.alter_column(
        "tools",
        "created_by_user_id",
        existing_type=sa.String(255),
        type_=postgresql.UUID(as_uuid=True),
        existing_nullable=True,
        postgresql_using="created_by_user_id::uuid"
    )
    op.create_foreign_key("tools_created_by_user_id_fkey", "tools", "users", ["created_by_user_id"], ["id"], ondelete="SET NULL")
    
    op.alter_column(
        "conversations",
        "user_id",
        existing_type=sa.String(255),
        type_=postgresql.UUID(as_uuid=True),
        existing_nullable=True,
        postgresql_using="user_id::uuid"
    )
    op.create_foreign_key("conversations_user_id_fkey", "conversations", "users", ["user_id"], ["id"], ondelete="SET NULL")
    
    op.alter_column(
        "user_settings",
        "user_id",
        existing_type=sa.String(255),
        type_=postgresql.UUID(as_uuid=True),
        existing_nullable=False,
        postgresql_using="user_id::uuid"
    )
    op.create_foreign_key("user_settings_user_id_fkey", "user_settings", "users", ["user_id"], ["id"], ondelete="CASCADE")
    
    # =========================================================================
    # Step 7: Recreate indexes
    # =========================================================================
    
    # agents indexes
    op.create_index("idx_agents_tenant_id", "agents", ["tenant_id"])
    op.create_index("idx_agents_tenant_system", "agents", ["tenant_id", "is_system_agent"])
    
    # conversations indexes
    op.create_index("idx_conversations_tenant_id", "conversations", ["tenant_id"])
    op.create_index("idx_conversations_tenant_user", "conversations", ["tenant_id", "user_id"])
    op.create_index("idx_conversations_tenant_updated", "conversations", ["tenant_id", "updated_at"])
    
    # knowledge_bases indexes
    op.create_index("idx_knowledge_bases_tenant_id", "knowledge_bases", ["tenant_id"])
    op.create_index("idx_knowledge_bases_tenant_public", "knowledge_bases", ["tenant_id", "is_public"])
    
    # users indexes
    op.create_index("idx_users_tenant_id", "users", ["tenant_id"])
    op.create_index("idx_users_auth0_user_id", "users", ["auth0_user_id"], unique=True)
    op.create_index("idx_users_email", "users", ["email"])
    op.create_index("idx_users_is_active", "users", ["is_active"])
    
    # user_settings indexes
    op.create_index("idx_user_settings_user_id", "user_settings", ["user_id"], unique=True)
    op.create_index("idx_user_settings_tenant_id", "user_settings", ["tenant_id"])
    
    # tools indexes
    op.create_index("idx_tools_tenant_id", "tools", ["tenant_id"])
    op.create_index("idx_tools_tenant_system", "tools", ["tenant_id", "is_system_tool"])
    
    # tenant_settings index
    op.create_index("idx_tenant_settings_tenant_id", "tenant_settings", ["tenant_id"], unique=True)
    
    # tenants indexes
    op.create_index("idx_tenants_name", "tenants", ["name"], unique=True)
    op.create_index("idx_tenants_auth0_tenant_id", "tenants", ["auth0_tenant_id"])
    op.create_index("idx_tenants_is_active", "tenants", ["is_active"])
    
    # llm_configurations index
    op.create_index("ix_llm_configs_tenant_provider", "llm_configurations", ["tenant_id", "provider"])
