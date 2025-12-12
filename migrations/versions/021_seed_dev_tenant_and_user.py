"""Seed dev tenant and user for local development

Revision ID: 021_seed_dev_tenant_and_user
Revises: 020_add_created_by_to_batch_jobs
Create Date: 2025-12-12

This migration creates the dev tenant and user that the auth middleware
uses when DEV_AUTH_BYPASS is enabled. Without these records, the
user_settings table's foreign key constraint fails.
"""
from alembic import op
import sqlalchemy as sa

revision = '021_seed_dev_tenant_and_user'
down_revision = '020_add_created_by_to_batch_jobs'
branch_labels = None
depends_on = None

# These match the values in framework/middleware/auth0_middleware.py get_dev_user()
DEV_TENANT_ID = "00000000-0000-0000-0000-000000000000"
DEV_USER_ID = "00000000-0000-0000-0000-000000000001"


def upgrade() -> None:
    conn = op.get_bind()
    
    # Insert dev tenant (ignore if already exists)
    conn.execute(
        sa.text(
            """
            INSERT INTO tenants (id, name, is_active)
            VALUES (:id, :name, :is_active)
            ON CONFLICT (id) DO NOTHING
            """
        ),
        {"id": DEV_TENANT_ID, "name": "dev", "is_active": True}
    )
    
    # Insert dev user (ignore if already exists)
    conn.execute(
        sa.text(
            """
            INSERT INTO users (id, tenant_id, auth0_user_id, email, is_active)
            VALUES (:id, :tenant_id, :auth0_user_id, :email, :is_active)
            ON CONFLICT (id) DO NOTHING
            """
        ),
        {
            "id": DEV_USER_ID,
            "tenant_id": DEV_TENANT_ID,
            "auth0_user_id": "dev|local-dev-user",
            "email": "dev@localhost",
            "is_active": True
        }
    )


def downgrade() -> None:
    conn = op.get_bind()
    
    # Remove dev user first (foreign key constraint)
    conn.execute(
        sa.text("DELETE FROM users WHERE id = :id"),
        {"id": DEV_USER_ID}
    )
    
    # Remove dev tenant
    conn.execute(
        sa.text("DELETE FROM tenants WHERE id = :id"),
        {"id": DEV_TENANT_ID}
    )

