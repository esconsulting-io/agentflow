"""Fence the control database to one AgentFlow installation.

Revision ID: catalog_0003_installation
Revises: catalog_0002_model_catalog_head
Create Date: 2026-08-22
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "catalog_0003_installation"
down_revision = "catalog_0002_model_catalog_head"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "agentflow_installation",
        sa.Column("singleton_id", sa.Integer(), nullable=False),
        sa.Column("installation_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("singleton_id", name="pk_agentflow_installation"),
        sa.CheckConstraint("singleton_id = 1", name="ck_agentflow_installation_singleton"),
    )


def downgrade() -> None:
    op.drop_table("agentflow_installation")
