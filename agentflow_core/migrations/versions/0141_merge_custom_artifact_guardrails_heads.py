"""Merge the custom artifact and guardrails catalog migration heads.

Revision ID: 0141_merge_custom_artifact_guardrails_heads
Revises: 0139_custom_artifact_render_specs, 0140_guardrails_registry_catalog
Create Date: 2026-07-16
"""

from __future__ import annotations

revision = "0141_merge_custom_artifact_guardrails_heads"
down_revision = (
    "0139_custom_artifact_render_specs",
    "0140_guardrails_registry_catalog",
)
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
