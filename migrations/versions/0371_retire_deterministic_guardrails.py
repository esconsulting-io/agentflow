"""Retire the built-in guardrails whose definitions no longer ship.

The prompt-injection detector, the citation-markup check, the email HTML compatibility check and the maximum
response length guardrail have no code definition. A tenant catalog row for one of them, and every agent instance
of it, is deactivated so the catalog listing and each agent's per-turn guardrail resolution read only guardrails
that still have a definition. The rows stay in place: ``agent_guardrails`` keeps the assignment history, and
evaluation records stored on conversation runs name guardrails by slug and need no catalog row.

``backward_compatible = False``: the previous release still declares these four built-ins. Its settings listing
raises when a declared built-in has no active catalog row, and its tenant bootstrap reactivates the rows.

Revision ID: 0371_retire_deterministic_guardrails
Revises: 0370_seed_default_image_model
Create Date: 2026-11-23
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0371_retire_deterministic_guardrails"
down_revision = "0370_seed_default_image_model"
branch_labels = None
depends_on = None
backward_compatible = False

# Each retired built-in's slug and the catalog id derived from it.
_RETIRED_GUARDRAILS: dict[str, str] = {
    "prompt_injection_detection": "4916abcc-7e30-53c5-8208-1d2e9d891346",
    "citation_markup": "ec761370-2ddd-5a23-9e4a-81d95d1fc6ef",
    "email_html_compatibility": "670bdf2e-fb1f-5c5c-a0dc-0abdfeeab62d",
    "maximum_response_length": "cb0360d4-db30-5dd6-acc0-8c5979513ae5",
}


def upgrade() -> None:
    bind = op.get_bind()
    slugs = list(_RETIRED_GUARDRAILS)
    ids = list(_RETIRED_GUARDRAILS.values())
    rows = (
        bind.execute(
            sa.text(
                "SELECT id::text AS id, slug FROM guardrails "
                "WHERE id = ANY(CAST(:ids AS uuid[])) OR slug = ANY(CAST(:slugs AS text[])) ORDER BY slug"
            ),
            {"ids": ids, "slugs": slugs},
        )
        .mappings()
        .all()
    )
    mismatched = [dict(row) for row in rows if _RETIRED_GUARDRAILS.get(row["slug"]) != row["id"]]
    if mismatched:
        raise RuntimeError(
            f"Cannot retire built-in guardrails: a retired id or slug is owned by another row: {mismatched}"
        )
    if not rows:
        return
    retired_ids = [row["id"] for row in rows]
    bind.execute(
        sa.text(
            "UPDATE agent_guardrails SET is_active = false, updated_at = NOW() "
            "WHERE guardrail_id = ANY(CAST(:ids AS uuid[])) AND is_active = true"
        ),
        {"ids": retired_ids},
    )
    bind.execute(
        sa.text(
            "UPDATE guardrails SET is_active = false, updated_at = NOW() "
            "WHERE id = ANY(CAST(:ids AS uuid[])) AND is_active = true"
        ),
        {"ids": retired_ids},
    )


def downgrade() -> None:
    """The retired definitions no longer ship, so reactivated rows would have no definition to resolve; they stay."""
