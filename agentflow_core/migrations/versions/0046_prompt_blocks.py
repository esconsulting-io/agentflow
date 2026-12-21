"""Add DB-backed prompt blocks.

Revision ID: 0046_prompt_blocks
Revises: 0045_batch_job_idempotency_index
Create Date: 2026-05-01
"""

from alembic import op
import sqlalchemy as sa

revision = "0046_prompt_blocks"
down_revision = "0045_batch_job_idempotency_index"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            CREATE TABLE IF NOT EXISTS prompt_blocks (
                id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                name VARCHAR(128) NOT NULL,
                description VARCHAR(1024) NOT NULL DEFAULT '',
                message VARCHAR(16) NOT NULL DEFAULT 'system',
                block_type VARCHAR(16) NOT NULL DEFAULT 'static',
                mode VARCHAR(16) NOT NULL DEFAULT 'cached',
                scope VARCHAR(32) NOT NULL DEFAULT 'conversation',
                tags JSONB NOT NULL DEFAULT '[]'::jsonb,
                order_index INTEGER NULL,
                ttl INTEGER NULL,
                agents JSONB NOT NULL DEFAULT '[]'::jsonb,
                body TEXT NULL,
                enabled BOOLEAN NOT NULL DEFAULT true,
                created_by_user_id VARCHAR(255) NULL,
                created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL DEFAULT CURRENT_TIMESTAMP,
                is_active BOOLEAN NOT NULL DEFAULT true,
                CONSTRAINT ck_prompt_blocks_message CHECK (message IN ('system', 'user')),
                CONSTRAINT ck_prompt_blocks_type CHECK (block_type IN ('static', 'dynamic')),
                CONSTRAINT ck_prompt_blocks_mode CHECK (mode IN ('cached', 'real_time')),
                CONSTRAINT ck_prompt_blocks_scope CHECK (scope IN ('conversation', 'turn')),
                CONSTRAINT ck_prompt_blocks_body_by_type CHECK (
                    (block_type = 'static' AND body IS NOT NULL)
                    OR (block_type = 'dynamic' AND body IS NULL)
                )
            )
            """
        )
    )
    op.execute(
        sa.text(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_prompt_blocks_active_name "
            "ON prompt_blocks (name) WHERE is_active IS TRUE"
        )
    )
    op.execute(
        sa.text("CREATE INDEX IF NOT EXISTS idx_prompt_blocks_enabled_active ON prompt_blocks (enabled, is_active)")
    )
    op.execute(sa.text("CREATE INDEX IF NOT EXISTS idx_prompt_blocks_created_by ON prompt_blocks (created_by_user_id)"))
    op.execute(sa.text("CREATE INDEX IF NOT EXISTS idx_prompt_blocks_order ON prompt_blocks (order_index)"))


def downgrade() -> None:
    op.execute(sa.text("DROP TABLE IF EXISTS prompt_blocks"))
