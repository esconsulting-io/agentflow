"""Keep deployment IDs as optional historical evidence, not execution authority.

No accounting rows are rewritten. All charge/snapshot/digest/attribution checks
remain in force; only the obsolete installation-ID requirement is relaxed.
"""

import importlib

from alembic import op

revision = "0240_optional_installation"
down_revision = "0239_merge_first_use_api"
branch_labels = None
depends_on = None
backward_compatible = False


def charge_constraint() -> str:
    previous = importlib.import_module("migrations.versions.0215_attempt_price_snapshots")._CHARGE_CONSTRAINT
    required = """AND installation_id IS NOT NULL
            AND installation_id <> ''
            AND installation_id = btrim(installation_id)"""
    assert previous.count(required) == 1
    compatible = previous.replace(
        required,
        "AND (installation_id IS NULL OR (installation_id <> '' AND installation_id = btrim(installation_id)))",
    )
    return compatible


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_constraint("llm_usage_events_execution_charge_envelope_check", "llm_usage_events", type_="check")
    op.create_check_constraint(
        "llm_usage_events_execution_charge_envelope_check",
        "llm_usage_events",
        charge_constraint(),
        postgresql_not_valid=True,
    )


def downgrade() -> None:
    # Preserve the expanded constraint: old writers still satisfy it, and
    # deleting or inventing installation IDs on newer history is forbidden.
    # Code rollback keeps this compatible schema and drains newer work first.
    pass
