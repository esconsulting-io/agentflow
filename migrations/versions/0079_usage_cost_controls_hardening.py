"""Harden LLM usage-event accounting and analytics indexes.

Revision ID: 0079_usage_cost_controls_hardening
Revises: 0078_backfill_invalid_gpt55_mini_models
Create Date: 2026-05-31
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0079_usage_cost_controls_hardening"
down_revision = "0078_backfill_invalid_gpt55_mini_models"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("llm_usage_events", sa.Column("usage_event_key", sa.Text(), nullable=True))
    op.add_column(
        "llm_usage_events",
        sa.Column(
            "pricing_basis",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
    )

    with op.get_context().autocommit_block():
        op.execute(
            sa.text(
                """
                CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS llm_usage_events_tenant_event_key_idx
                ON llm_usage_events (tenant_name, usage_event_key)
                WHERE usage_event_key IS NOT NULL;
                """
            )
        )
        op.execute(
            sa.text(
                """
                CREATE INDEX CONCURRENTLY IF NOT EXISTS llm_usage_events_tenant_model_created_idx
                ON llm_usage_events (tenant_name, provider, model_name, created_at DESC);
                """
            )
        )
        op.execute(
            sa.text(
                """
                CREATE INDEX CONCURRENTLY IF NOT EXISTS llm_usage_events_tenant_user_created_idx
                ON llm_usage_events (tenant_name, user_id, created_at DESC)
                WHERE user_id IS NOT NULL;
                """
            )
        )
        op.execute(
            sa.text(
                """
                CREATE INDEX CONCURRENTLY IF NOT EXISTS llm_usage_events_tenant_agent_created_idx
                ON llm_usage_events (tenant_name, agent_id, created_at DESC)
                WHERE agent_id IS NOT NULL;
                """
            )
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_tenant_agent_created_idx;"))
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_tenant_user_created_idx;"))
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_tenant_model_created_idx;"))
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS llm_usage_events_tenant_event_key_idx;"))
    op.drop_column("llm_usage_events", "pricing_basis")
    op.drop_column("llm_usage_events", "usage_event_key")
