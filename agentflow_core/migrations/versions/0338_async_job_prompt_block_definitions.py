"""Async-job runtime contexts carry prompt blocks as ``PromptBlockDefinition`` objects.

Revision ID: 0338_async_job_prompt_block_definitions
Revises: 0337_archive_python_function_code_tools

A sub-agent job stores its parent's ``RuntimeContext`` payload in ``batch_jobs.metadata.config.request_context``.
That payload's ``db_prompt_block_rows`` list and ``prompt_block_overrides`` map hold exactly the prompt-block
definition fields. Queued jobs run from that payload, and finished jobs are read again when a parent continues the
sub-agent or a background completion follows up. This rewrite drops the persisted-row keys (``id``,
``created_by``, ``created_at``, ``updated_at``, ``previous``) and the ``content`` copy of ``body`` from every stored
job, so every reader parses definition-only entries.

The dropped values are not recoverable, so downgrade leaves the rewritten payloads as they are.
"""

from alembic import op
import sqlalchemy as sa

revision = "0338_async_job_prompt_block_definitions"
down_revision = "0337_archive_python_function_code_tools"
branch_labels = None
depends_on = None
# The previous build rejects the rewritten payloads and this build rejects the earlier ones.
backward_compatible = False

_ROW_ONLY_KEYS = "ARRAY['id', 'created_by', 'created_at', 'updated_at', 'previous', 'content']"
_ROWS_PATH = "'{config,request_context,db_prompt_block_rows}'"
_OVERRIDES_PATH = "'{config,request_context,prompt_block_overrides}'"


def upgrade() -> None:
    op.execute(
        sa.text(
            f"""
            UPDATE batch_jobs
            SET metadata = jsonb_set(
                metadata,
                {_ROWS_PATH},
                (
                    SELECT jsonb_agg(row_payload - {_ROW_ONLY_KEYS} ORDER BY position)
                    FROM jsonb_array_elements(metadata #> {_ROWS_PATH}) WITH ORDINALITY AS rows(row_payload, position)
                )
            )
            WHERE jsonb_typeof(metadata #> {_ROWS_PATH}) = 'array'
              AND EXISTS (
                SELECT 1
                FROM jsonb_array_elements(metadata #> {_ROWS_PATH}) AS rows(row_payload)
                WHERE row_payload ?| {_ROW_ONLY_KEYS}
              )
            """
        )
    )
    op.execute(
        sa.text(
            f"""
            UPDATE batch_jobs
            SET metadata = jsonb_set(
                metadata,
                {_OVERRIDES_PATH},
                (
                    SELECT jsonb_object_agg(block_name, override_payload - {_ROW_ONLY_KEYS})
                    FROM jsonb_each(metadata #> {_OVERRIDES_PATH}) AS overrides(block_name, override_payload)
                )
            )
            WHERE jsonb_typeof(metadata #> {_OVERRIDES_PATH}) = 'object'
              AND EXISTS (
                SELECT 1
                FROM jsonb_each(metadata #> {_OVERRIDES_PATH}) AS overrides(block_name, override_payload)
                WHERE override_payload ?| {_ROW_ONLY_KEYS}
              )
            """
        )
    )


def downgrade() -> None:
    pass
