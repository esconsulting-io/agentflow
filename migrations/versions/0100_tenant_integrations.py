"""Promote env-var external providers into first-class tenant integrations.

External (non-LLM) provider keys (Perplexity, NewsAPI, X, Reddit, TheirStack,
TechnologyChecker, OpenCorporates, OpenWeather, YouTube) previously shared the
``llm_configurations`` table. This adds a dedicated ``tenant_integrations``
table (one row per integration, multi-field credentials grouped) and backfills
it from the existing external rows in ``llm_configurations``.

The encrypted field values are the same self-describing AES-GCM JSON ciphertext
produced by ``framework.utils.encryption`` so the backfill copies ciphertext
verbatim — no decryption is required and the same ``ENCRYPTION_KEY`` reads it
back later. The old ``llm_configurations`` rows are left in place.

Revision ID: 0100_tenant_integrations
Revises: 0099_reflection_outcome_columns
Create Date: 2026-06-14
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0100_tenant_integrations"
down_revision = "0099_reflection_outcome_columns"
branch_labels = None
depends_on = None
backward_compatible = False


# The 11 canonical underlying key ids that map onto integrations.
_EXTERNAL_KEY_IDS = (
    "perplexity",
    "newsapi",
    "x_bearer_token",
    "reddit_client_id",
    "reddit_client_secret",
    "reddit_user_agent",
    "theirstack",
    "technologychecker",
    "opencorporates",
    "openweather",
    "youtube",
)


def upgrade() -> None:
    op.execute(sa.text("CREATE EXTENSION IF NOT EXISTS pgcrypto;"))

    op.create_table(
        "tenant_integrations",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False, server_default=sa.text("gen_random_uuid()")),
        sa.Column("integration_id", sa.String(length=64), nullable=False),
        sa.Column("encrypted_credentials", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("credentials_metadata", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="unconfigured"),
        sa.Column("last_tested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_test_error", sa.Text(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_by_user_id", sa.String(length=255), nullable=False),
        sa.Column("updated_by_user_id", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_tenant_integrations_active",
        "tenant_integrations",
        ["integration_id"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.create_index("ix_tenant_integrations_deleted", "tenant_integrations", ["deleted_at"])

    # Backfill from existing external rows in llm_configurations. The partial
    # unique index above must already exist so the ON CONFLICT target resolves.
    # Each external row maps provider -> (integration_id, field_id); the three
    # reddit_* providers collapse into a single 'reddit' integration with three
    # fields, every other provider becomes its own single-field 'api_key'
    # integration. Ciphertext and metadata are copied verbatim.
    key_ids_list = ", ".join(f"'{key_id}'" for key_id in _EXTERNAL_KEY_IDS)
    op.execute(
        sa.text(
            f"""
            INSERT INTO tenant_integrations (
                integration_id,
                encrypted_credentials,
                credentials_metadata,
                status,
                is_active,
                created_by_user_id,
                updated_by_user_id,
                created_at,
                updated_at
            )
            SELECT
                mapped.integration_id,
                jsonb_object_agg(mapped.field_id, mapped.encrypted_api_key),
                jsonb_object_agg(
                    mapped.field_id,
                    jsonb_build_object(
                        'last_four', mapped.key_last_four,
                        'fingerprint', mapped.key_fingerprint
                    )
                ),
                'configured',
                true,
                min(mapped.created_by_user_id),
                min(mapped.updated_by_user_id),
                min(mapped.created_at),
                max(mapped.updated_at)
            FROM (
                SELECT
                    CASE
                        WHEN lower(provider) IN (
                            'reddit_client_id', 'reddit_client_secret', 'reddit_user_agent'
                        ) THEN 'reddit'
                        ELSE lower(provider)
                    END AS integration_id,
                    CASE lower(provider)
                        WHEN 'reddit_client_id' THEN 'client_id'
                        WHEN 'reddit_client_secret' THEN 'client_secret'
                        WHEN 'reddit_user_agent' THEN 'user_agent'
                        ELSE 'api_key'
                    END AS field_id,
                    encrypted_api_key,
                    key_last_four,
                    key_fingerprint,
                    created_by_user_id,
                    updated_by_user_id,
                    created_at,
                    updated_at
                FROM llm_configurations
                WHERE key_source = 'tenant'
                  AND deleted_at IS NULL
                  AND is_active
                  AND encrypted_api_key IS NOT NULL
                  AND lower(provider) IN ({key_ids_list})
            ) AS mapped
            GROUP BY mapped.integration_id
            ON CONFLICT (integration_id) WHERE deleted_at IS NULL DO NOTHING
            """
        )
    )


def downgrade() -> None:
    op.drop_index("ix_tenant_integrations_deleted", table_name="tenant_integrations")
    op.drop_index("uq_tenant_integrations_active", table_name="tenant_integrations")
    op.drop_table("tenant_integrations")
