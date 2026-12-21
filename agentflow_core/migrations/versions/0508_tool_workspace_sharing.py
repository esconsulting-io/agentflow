"""Add ``tools.is_public``: whether a tool is shared with the workspace or private to its creator.

A tool a regular user creates is private: only its creator sees it and assigns it until a tenant admin shares it with
the workspace. Every existing tool was created by an admin or by code and is already shared, so existing rows are
backfilled to true; application writers state ``is_public`` on every insert. The column keeps its default only so
writers from before this revision keep working during a rollout. ``available`` stays the separate workspace switch
that withholds a tool from every assignment and run.

Revision ID: 0508_tool_workspace_sharing
Revises: 0507_request_snapshot_manifests
Create Date: 2026-12-11
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from migrations.irreversible import IrreversibleMigration

revision = "0508_tool_workspace_sharing"
down_revision = "0507_request_snapshot_manifests"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("ALTER TABLE tools ADD COLUMN IF NOT EXISTS is_public boolean NOT NULL DEFAULT true")


def downgrade() -> None:
    private = op.get_bind().scalar(sa.text("SELECT count(*) FROM tools WHERE NOT is_public"))
    if private:
        raise IrreversibleMigration(
            f"{private} tools are private to their creators; dropping is_public would share them with the workspace"
        )
    op.execute("ALTER TABLE tools DROP COLUMN IF EXISTS is_public")
