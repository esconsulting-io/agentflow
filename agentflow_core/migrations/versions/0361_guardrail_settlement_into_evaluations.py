"""A background prompt block settles in ``guardrails.evaluations["prompt:background"]``.

The previous release recorded a positive background prompt verdict twice on ``conversation_runs.extra_metadata``:
``guardrails.evaluations["prompt:background"]`` held the verdict, and ``guardrails.evaluation`` held its settlement
(``block_pending`` → ``block_applying`` → ``blocked`` | ``superseded`` | ``blocked_not_applied``). Review merged the
two, settlement fields over verdict fields. The upgrade performs that merge in place and drops
``guardrails.evaluation``, so every run carries one record per stage and mode and old conversations render as before.

The downgrade copies a ``prompt:background`` record whose status is a settlement status back into
``guardrails.evaluation``; the previous release reads it from there and still finds the verdict in ``evaluations``.

``backward_compatible = True``: the previous release reviews the merged record from ``evaluations``.

Revision ID: 0361_guardrail_settlement_into_evaluations
Revises: 0360_drop_maintenance_progress_structural_version
Create Date: 2026-11-21
"""

from alembic import op
import sqlalchemy as sa

revision = "0361_guardrail_settlement_into_evaluations"
down_revision = "0360_drop_maintenance_progress_structural_version"
branch_labels = None
depends_on = None
backward_compatible = True

_SETTLEMENT_STATUSES = ("block_pending", "block_applying", "blocked", "superseded", "blocked_not_applied")


def upgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE conversation_runs
            SET extra_metadata = jsonb_set(
                extra_metadata,
                '{guardrails}',
                ((extra_metadata->'guardrails') - 'evaluation')
                    || jsonb_build_object(
                        'evaluations',
                        CASE
                            WHEN jsonb_typeof(extra_metadata->'guardrails'->'evaluations') = 'object'
                                THEN (extra_metadata->'guardrails'->'evaluations')
                            ELSE '{}'::jsonb
                        END
                        || jsonb_build_object(
                            'prompt:background',
                            CASE
                                WHEN jsonb_typeof(extra_metadata->'guardrails'->'evaluations'->'prompt:background')
                                    = 'object'
                                    THEN (extra_metadata->'guardrails'->'evaluations'->'prompt:background')
                                ELSE '{}'::jsonb
                            END
                            || (extra_metadata->'guardrails'->'evaluation')
                        )
                    )
            )
            WHERE jsonb_typeof(extra_metadata->'guardrails') = 'object'
              AND jsonb_typeof(extra_metadata->'guardrails'->'evaluation') = 'object'
            """
        )
    )
    op.execute(
        sa.text(
            """
            UPDATE conversation_runs
            SET extra_metadata = jsonb_set(
                extra_metadata, '{guardrails}', (extra_metadata->'guardrails') - 'evaluation'
            )
            WHERE jsonb_typeof(extra_metadata->'guardrails') = 'object'
              AND extra_metadata->'guardrails' ? 'evaluation'
            """
        )
    )


def downgrade() -> None:
    op.execute(
        sa.text(
            """
            UPDATE conversation_runs
            SET extra_metadata = jsonb_set(
                extra_metadata,
                '{guardrails,evaluation}',
                extra_metadata->'guardrails'->'evaluations'->'prompt:background'
            )
            WHERE jsonb_typeof(extra_metadata->'guardrails'->'evaluations'->'prompt:background') = 'object'
              AND (extra_metadata->'guardrails'->'evaluations'->'prompt:background'->>'status') = ANY(:statuses)
            """
        ).bindparams(sa.bindparam("statuses", value=list(_SETTLEMENT_STATUSES), type_=sa.ARRAY(sa.Text)))
    )
