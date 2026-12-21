"""Strip stored tool credential keys that no code reads.

- ``tools.configuration.credentials``: encrypted (or, on rows written before encryption, plaintext) per-tool
  secrets that were injected as a hidden kwarg into Python-function tools. Nothing reads the key.
- ``tools.configuration.credential_requirements``: a list (always ``[]``) written on tool create/import.
  Nothing reads the key.
- ``batch_jobs.metadata.config.mcp_use_user_credential`` (sub-agent jobs) and
  ``batch_jobs.metadata.config.tool_runtime.mcp_use_user_credential`` (tool jobs): an MCP credential-scope flag
  written only when ``true``. The tool runtime snapshot rejects unknown keys, so a stored flag would fail the
  job's load.

Every other configuration and job metadata value is left as stored. Each statement matches only rows that still
carry the key, so re-running the upgrade changes nothing.

``backward_compatible = False``: a previous release that still writes ``mcp_use_user_credential`` into new job
payloads while this revision runs would leave jobs this release refuses to load.

Revision ID: 0353_strip_dead_tool_credential_keys
Revises: 0352_drop_agent_subagents_config
Create Date: 2026-11-20
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0353_strip_dead_tool_credential_keys"
down_revision = "0352_drop_agent_subagents_config"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE tools
            SET configuration = configuration - 'credentials' - 'credential_requirements'
            WHERE jsonb_typeof(configuration) = 'object'
              AND configuration ?| ARRAY['credentials', 'credential_requirements']
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET metadata = jsonb_set(metadata, '{config}', (metadata -> 'config') - 'mcp_use_user_credential')
            WHERE jsonb_typeof(metadata -> 'config') = 'object'
              AND metadata -> 'config' ? 'mcp_use_user_credential'
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE batch_jobs
            SET metadata = jsonb_set(
                metadata,
                '{config,tool_runtime}',
                (metadata #> '{config,tool_runtime}') - 'mcp_use_user_credential'
            )
            WHERE jsonb_typeof(metadata #> '{config,tool_runtime}') = 'object'
              AND metadata #> '{config,tool_runtime}' ? 'mcp_use_user_credential'
            """
        )
    )


def downgrade() -> None:
    # Stripped values cannot be reconstructed, and no release with this revision reads them.
    pass
