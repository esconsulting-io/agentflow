"""Seek tenant-wide public evaluation runs without sorting the live population."""

from alembic import op
import sqlalchemy as sa

revision = "0432_evaluation_cursor_index"
down_revision = "0431_custom_artifact_a2mdx"
branch_labels = None
depends_on = None
backward_compatible = True

_INDEXES = (
    (
        "idx_evaluation_runs_public_created",
        "evaluation_runs (created_at DESC, id DESC) WHERE (agent_configuration ->> 'skill_preview') IS NULL",
    ),
    ("idx_evaluation_question_sets_created", "evaluation_question_sets (created_at DESC, id DESC)"),
)


def upgrade() -> None:
    for name, definition in _INDEXES:
        existing = (
            op.get_bind()
            .execute(
                sa.text(
                    "SELECT indisvalid, indrelid = to_regclass(:table_name) AS expected_table "
                    "FROM pg_index WHERE indexrelid = to_regclass(:name)"
                ),
                {"name": name, "table_name": definition.split(" ", 1)[0]},
            )
            .one_or_none()
        )
        if existing is not None:
            if not existing.expected_table:
                raise RuntimeError(f"Index {name} belongs to an unexpected table")
            if existing.indisvalid:
                continue
            with op.get_context().autocommit_block():
                op.execute(sa.text(f"DROP INDEX CONCURRENTLY {name}"))
        with op.get_context().autocommit_block():
            op.execute(sa.text(f"CREATE INDEX CONCURRENTLY {name} ON {definition}"))


def downgrade() -> None:
    for name, _definition in reversed(_INDEXES):
        with op.get_context().autocommit_block():
            op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {name}"))
