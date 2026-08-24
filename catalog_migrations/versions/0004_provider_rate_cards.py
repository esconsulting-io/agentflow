"""Add installation-scoped provider billing identities and immutable rate cards.

Revision ID: catalog_0004_provider_rate_cards
Revises: catalog_0003_installation
Create Date: 2026-08-22
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "catalog_0004_provider_rate_cards"
down_revision = "catalog_0003_installation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint(
        "uq_agentflow_installation_installation_id",
        "agentflow_installation",
        ["installation_id"],
    )
    op.create_table(
        "provider_billing_scopes",
        sa.Column("billing_scope_id", sa.Text(), nullable=False),
        sa.Column("installation_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("scope_kind", sa.String(length=16), nullable=False),
        sa.Column("pricing_authorization", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("scope_kind IN ('platform', 'byo')", name="ck_provider_billing_scopes_kind"),
        sa.CheckConstraint(
            "pricing_authorization IN ('standard_list', 'scope_bound')",
            name="ck_provider_billing_scopes_pricing_authorization",
        ),
        sa.ForeignKeyConstraint(
            ["installation_id"],
            ["agentflow_installation.installation_id"],
            name="fk_provider_billing_scopes_installation_id",
        ),
        sa.PrimaryKeyConstraint("billing_scope_id", name="pk_provider_billing_scopes"),
    )
    op.create_index(
        "idx_provider_billing_scopes_provider",
        "provider_billing_scopes",
        ["installation_id", "provider"],
    )
    op.create_table(
        "provider_credential_versions",
        sa.Column("credential_version_id", sa.Text(), nullable=False),
        sa.Column("billing_scope_id", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["billing_scope_id"],
            ["provider_billing_scopes.billing_scope_id"],
            name="fk_provider_credential_versions_billing_scope_id",
        ),
        sa.PrimaryKeyConstraint("credential_version_id", name="pk_provider_credential_versions"),
    )
    op.create_index(
        "idx_provider_credential_versions_scope",
        "provider_credential_versions",
        ["billing_scope_id", "created_at"],
    )
    op.create_table(
        "provider_rate_cards",
        sa.Column("rate_card_id", sa.Text(), nullable=False),
        sa.Column("installation_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("billing_scope_id", sa.Text(), nullable=True),
        sa.Column("catalog_snapshot_id", sa.Text(), nullable=True),
        sa.Column("provider", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("source_version", sa.Text(), nullable=False),
        sa.Column("content_digest", sa.String(length=64), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("effective_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sealed", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint("currency = 'USD'", name="ck_provider_rate_cards_currency"),
        sa.CheckConstraint("content_digest ~ '^[0-9a-f]{64}$'", name="ck_provider_rate_cards_digest"),
        sa.ForeignKeyConstraint(
            ["installation_id"],
            ["agentflow_installation.installation_id"],
            name="fk_provider_rate_cards_installation_id",
        ),
        sa.ForeignKeyConstraint(
            ["billing_scope_id"],
            ["provider_billing_scopes.billing_scope_id"],
            name="fk_provider_rate_cards_billing_scope_id",
        ),
        sa.ForeignKeyConstraint(
            ["catalog_snapshot_id"],
            ["model_catalog_snapshots.snapshot_id"],
            name="fk_provider_rate_cards_catalog_snapshot_id",
        ),
        sa.PrimaryKeyConstraint("rate_card_id", name="pk_provider_rate_cards"),
    )
    op.create_index(
        "uq_provider_rate_cards_scoped_effective",
        "provider_rate_cards",
        ["installation_id", "billing_scope_id", "provider", "effective_from"],
        unique=True,
        postgresql_where=sa.text("billing_scope_id IS NOT NULL"),
    )
    op.create_index(
        "uq_provider_rate_cards_global_effective",
        "provider_rate_cards",
        ["installation_id", "provider", "effective_from"],
        unique=True,
        postgresql_where=sa.text("billing_scope_id IS NULL"),
    )
    op.create_index(
        "idx_provider_rate_cards_effective_lookup",
        "provider_rate_cards",
        ["installation_id", "provider", "billing_scope_id", "effective_from"],
    )
    op.create_index(
        "idx_provider_rate_cards_catalog_snapshot",
        "provider_rate_cards",
        ["installation_id", "catalog_snapshot_id", "provider"],
    )
    op.create_table(
        "provider_rate_entries",
        sa.Column("rate_card_id", sa.Text(), nullable=False),
        sa.Column("entry_digest", sa.String(length=64), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("operation", sa.Text(), nullable=False),
        sa.Column("meter", sa.Text(), nullable=False),
        sa.Column("unit", sa.Text(), nullable=False),
        sa.Column("unit_size", sa.Numeric(), nullable=False),
        sa.Column("unit_price", sa.Numeric(), nullable=False),
        sa.Column("dimensions", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint("entry_digest ~ '^[0-9a-f]{64}$'", name="ck_provider_rate_entries_digest"),
        sa.CheckConstraint("unit_size > 0", name="ck_provider_rate_entries_unit_size"),
        sa.CheckConstraint("unit_price >= 0", name="ck_provider_rate_entries_unit_price"),
        sa.ForeignKeyConstraint(
            ["rate_card_id"],
            ["provider_rate_cards.rate_card_id"],
            name="fk_provider_rate_entries_rate_card_id",
        ),
        sa.PrimaryKeyConstraint("rate_card_id", "entry_digest", name="pk_provider_rate_entries"),
    )
    op.create_index(
        "idx_provider_rate_entries_match",
        "provider_rate_entries",
        ["rate_card_id", "model", "operation", "meter"],
    )
    op.execute(
        """
        CREATE FUNCTION guard_provider_rate_card_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF TG_OP = 'UPDATE'
               AND OLD.sealed = false
               AND NEW.sealed = true
               AND ROW(NEW.rate_card_id, NEW.installation_id, NEW.billing_scope_id,
                       NEW.catalog_snapshot_id, NEW.provider, NEW.source,
                       NEW.source_version, NEW.content_digest, NEW.currency,
                       NEW.effective_from, NEW.created_at)
                   IS NOT DISTINCT FROM
                   ROW(OLD.rate_card_id, OLD.installation_id, OLD.billing_scope_id,
                       OLD.catalog_snapshot_id, OLD.provider, OLD.source,
                       OLD.source_version, OLD.content_digest, OLD.currency,
                       OLD.effective_from, OLD.created_at) THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'provider rate cards and entries are immutable';
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_provider_rate_cards_immutable
        BEFORE UPDATE OR DELETE ON provider_rate_cards
        FOR EACH ROW EXECUTE FUNCTION guard_provider_rate_card_mutation()
        """
    )
    op.execute(
        """
        CREATE FUNCTION guard_provider_rate_entry_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        DECLARE
            parent_sealed boolean;
        BEGIN
            IF TG_OP = 'INSERT' THEN
                SELECT sealed INTO STRICT parent_sealed
                FROM provider_rate_cards
                WHERE rate_card_id = NEW.rate_card_id;
                IF parent_sealed = false THEN
                    RETURN NEW;
                END IF;
            END IF;
            RAISE EXCEPTION 'provider rate cards and entries are immutable';
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_provider_rate_entries_immutable
        BEFORE INSERT OR UPDATE OR DELETE ON provider_rate_entries
        FOR EACH ROW EXECUTE FUNCTION guard_provider_rate_entry_mutation()
        """
    )


def downgrade() -> None:
    connection = op.get_bind()
    connection.execute(
        sa.text(
            """
            LOCK TABLE
                provider_rate_entries,
                provider_rate_cards,
                provider_credential_versions,
                provider_billing_scopes
            IN ACCESS EXCLUSIVE MODE
            """
        )
    )
    has_billing_evidence = connection.scalar(
        sa.text(
            """
            SELECT
                EXISTS (SELECT 1 FROM provider_rate_entries)
                OR EXISTS (SELECT 1 FROM provider_rate_cards)
                OR EXISTS (SELECT 1 FROM provider_credential_versions)
                OR EXISTS (SELECT 1 FROM provider_billing_scopes)
            """
        )
    )
    if has_billing_evidence:
        raise RuntimeError(
            "Cannot downgrade catalog_0004_provider_rate_cards after provider billing evidence exists; "
            "restore a matching control-database backup instead"
        )
    op.execute("DROP TRIGGER trg_provider_rate_entries_immutable ON provider_rate_entries")
    op.execute("DROP TRIGGER trg_provider_rate_cards_immutable ON provider_rate_cards")
    op.execute("DROP FUNCTION guard_provider_rate_entry_mutation()")
    op.execute("DROP FUNCTION guard_provider_rate_card_mutation()")
    op.drop_index("idx_provider_rate_entries_match", table_name="provider_rate_entries")
    op.drop_table("provider_rate_entries")
    op.drop_index("idx_provider_rate_cards_catalog_snapshot", table_name="provider_rate_cards")
    op.drop_index("idx_provider_rate_cards_effective_lookup", table_name="provider_rate_cards")
    op.drop_index("uq_provider_rate_cards_global_effective", table_name="provider_rate_cards")
    op.drop_index("uq_provider_rate_cards_scoped_effective", table_name="provider_rate_cards")
    op.drop_table("provider_rate_cards")
    op.drop_index("idx_provider_credential_versions_scope", table_name="provider_credential_versions")
    op.drop_table("provider_credential_versions")
    op.drop_index("idx_provider_billing_scopes_provider", table_name="provider_billing_scopes")
    op.drop_table("provider_billing_scopes")
    op.drop_constraint(
        "uq_agentflow_installation_installation_id",
        "agentflow_installation",
        type_="unique",
    )
