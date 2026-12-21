"""Add BYO LLM policy fields.

Revision ID: 0044_byo_llm_policy
Revises: 0043_restore_agent_retrieval_capability
Create Date: 2026-04-29
"""

from alembic import op
import sqlalchemy as sa

revision = "0044_byo_llm_policy"
down_revision = "0043_restore_agent_retrieval_capability"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            ALTER TABLE tenant_config
                ADD COLUMN IF NOT EXISTS llm_key_mode TEXT NOT NULL DEFAULT 'platform';
            """
        )
    )
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1
                    FROM pg_constraint
                    WHERE conname = 'ck_tenant_config_llm_key_mode'
                ) THEN
                    ALTER TABLE tenant_config
                        ADD CONSTRAINT ck_tenant_config_llm_key_mode
                        CHECK (llm_key_mode IN ('platform', 'byo'));
                END IF;
            END $$;
            """
        )
    )

    op.execute(
        sa.text(
            """
            ALTER TABLE llm_configurations
                ADD COLUMN IF NOT EXISTS allowed_models JSONB NULL,
                ADD COLUMN IF NOT EXISTS default_models JSONB NULL,
                ADD COLUMN IF NOT EXISTS key_last_four VARCHAR(16) NULL,
                ADD COLUMN IF NOT EXISTS key_fingerprint VARCHAR(64) NULL;
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_llm_configs_active_provider
                ON llm_configurations (lower(provider))
                WHERE deleted_at IS NULL AND is_active IS TRUE;
            """
        )
    )
    op.get_bind().execute(
        sa.text(
            """
            INSERT INTO tenant_config (id, llm_key_mode, updated_at)
            SELECT CAST(:id AS UUID), 'byo', NOW()
            WHERE EXISTS (
                SELECT 1
                FROM llm_configurations
                WHERE key_source = 'tenant'
                    AND is_active IS TRUE
                    AND deleted_at IS NULL
                    AND encrypted_api_key IS NOT NULL
            )
            ON CONFLICT (id) DO UPDATE SET
                llm_key_mode = 'byo',
                updated_at = NOW()
            WHERE EXISTS (
                SELECT 1
                FROM llm_configurations
                WHERE key_source = 'tenant'
                    AND is_active IS TRUE
                    AND deleted_at IS NULL
                    AND encrypted_api_key IS NOT NULL
            );
            """
        ),
        {"id": "00000000-0000-0000-0000-000000000001"},
    )


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS uq_llm_configs_active_provider;"))
    op.drop_column("llm_configurations", "key_fingerprint")
    op.drop_column("llm_configurations", "key_last_four")
    op.drop_column("llm_configurations", "default_models")
    op.drop_column("llm_configurations", "allowed_models")
    op.execute(sa.text("ALTER TABLE tenant_config DROP CONSTRAINT IF EXISTS ck_tenant_config_llm_key_mode;"))
    op.execute(sa.text("ALTER TABLE tenant_config DROP COLUMN IF EXISTS llm_key_mode;"))
