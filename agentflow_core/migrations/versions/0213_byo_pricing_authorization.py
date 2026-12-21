"""Persist each BYO provider configuration's exact pricing contract.

Existing rows are backfilled to ``standard_list`` because that is what they
already did. Before this column existed, a stored BYO configuration was
validated and priced from the published model catalog alone --
``has_model_pricing()`` read ``get_model_spec(model).cost_per_1k_tokens`` and
nothing else -- which is precisely the ``standard_list`` contract: published
provider list pricing. ``scope_bound`` means an imported account-specific rate
card, and no pre-existing configuration has one; leaving those rows at
``unconfigured`` (or stamping them ``scope_bound``) would make
``pricing_authorization_for_configuration`` raise on the tenant's first LLM
call after rollout, blocking every pre-existing BYO tenant until a human
re-saved each configuration.

``standard_list`` is also the conservative choice on price: it bills the same
published rates the tenant was already charged, so the backfill cannot
overcharge anyone relative to their previous behavior.

New rows still default to ``unconfigured`` so a configuration written without
an explicit choice keeps failing loudly.

Revision ID: 0213_byo_pricing_authorization
Revises: 0212_execution_charges
Create Date: 2026-08-23
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0213_byo_pricing_authorization"
down_revision = "0212_execution_charges"
branch_labels = None
depends_on = None
backward_compatible = False

_CHECK_NAME = "ck_llm_configurations_pricing_authorization"


def upgrade() -> None:
    op.add_column(
        "llm_configurations",
        sa.Column(
            "pricing_authorization",
            sa.String(length=32),
            nullable=False,
            server_default="unconfigured",
        ),
    )
    op.execute(
        sa.text(
            """
            UPDATE llm_configurations
            SET pricing_authorization = 'standard_list'
            WHERE pricing_authorization = 'unconfigured'
            """
        )
    )
    op.create_check_constraint(
        _CHECK_NAME,
        "llm_configurations",
        "pricing_authorization IN ('unconfigured', 'standard_list', 'scope_bound')",
    )


def downgrade() -> None:
    unresolved_contract_count = int(
        op.get_bind()
        .execute(
            sa.text(
                """
                SELECT count(*)
                FROM llm_configurations
                WHERE pricing_authorization != 'standard_list'
                """
            )
        )
        .scalar_one()
    )
    if unresolved_contract_count:
        raise RuntimeError(
            "Cannot remove BYO pricing authorization while "
            f"{unresolved_contract_count} non-standard pricing contract(s) exist"
        )
    op.drop_constraint(_CHECK_NAME, "llm_configurations", type_="check")
    op.drop_column("llm_configurations", "pricing_authorization")
