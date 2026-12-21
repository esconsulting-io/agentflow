"""Rename the JavaScript tool sandbox_mode value from deno to sugarbun, and drop it from tool drafts.

SugarBun replaced the Deno sandbox for customer JavaScript tools. Tool configurations and retained tool definition
versions persist the mode and are validated as exactly "sugarbun" now. The module source is unchanged; only the
runtime that executes it is renamed, so a retained version stays restorable. The runtime is server-owned, so
draft_tool artifact content no longer carries it: clients send a draft's content back as a tool definition.

``backward_compatible = False``: the previous release accepts only ``sandbox_mode = 'deno'`` and refuses to load or
run a row that says ``sugarbun``, and this release refuses ``deno``. Neither release works on the other's data, so
the deployment holds for maintenance, migrates every tenant, then starts this release.

Revision ID: 0501_sandbox_mode_sugarbun
Revises: 0500_kb_chunk_embedding_model_required
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0501_sandbox_mode_sugarbun"
down_revision = "0500_kb_chunk_embedding_model_required"
branch_labels = None
depends_on = None
backward_compatible = False
incompatible_reason = (
    "The previous release reads only sandbox_mode='deno' and this one only 'sugarbun'; a compatibility alias "
    "would violate the exact-contract rule; approved by Tobi Okewole"
)


def _rename_sandbox_mode(old: str, new: str) -> None:
    replacement = f'"{new}"'
    op.execute(
        sa.text(
            """
            UPDATE tools
            SET configuration = jsonb_set(configuration, '{sandbox_mode}', CAST(:replacement AS jsonb), false)
            WHERE configuration->>'sandbox_mode' = :old
            """
        ).bindparams(replacement=replacement, old=old)
    )
    op.execute(
        sa.text(
            """
            UPDATE tool_definition_versions
            SET document = jsonb_set(document, '{configuration,sandbox_mode}', CAST(:replacement AS jsonb), false)
            WHERE document->'configuration'->>'sandbox_mode' = :old
            """
        ).bindparams(replacement=replacement, old=old)
    )


def upgrade() -> None:
    _rename_sandbox_mode("deno", "sugarbun")
    op.execute(
        sa.text(
            """
            UPDATE artifact_instances
            SET content = content - 'sandbox_mode'
            WHERE artifact_type = 'draft_tool' AND content ? 'sandbox_mode'
            """
        )
    )


def downgrade() -> None:
    _rename_sandbox_mode("sugarbun", "deno")
    op.execute(
        sa.text(
            """
            UPDATE artifact_instances
            SET content = jsonb_set(content, '{sandbox_mode}', '"deno"'::jsonb, true)
            WHERE artifact_type = 'draft_tool' AND jsonb_typeof(content) = 'object'
            """
        )
    )
