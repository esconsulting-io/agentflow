"""Link retained provider calls to the saved agent definition actually loaded."""

from alembic import op
import sqlalchemy as sa

revision = "0427_saved_agent_definition_receipts"
down_revision = "0426_foreground_approval_successors"
branch_labels = None
depends_on = None
backward_compatible = True

_INDEX = "llm_usage_events_final_call_idx"


def _index_state():
    return (
        op.get_bind()
        .execute(
            sa.text("""
                SELECT i.indisvalid AND i.indisready AS usable,
                       pg_get_indexdef(i.indexrelid) = format(
                           'CREATE INDEX %I ON %I.llm_usage_events USING btree '
                           '(conversation_id, call_id, created_at DESC) '
                           'INCLUDE (usage_event_key, agent_id) WHERE (success IS TRUE)',
                           CAST(:name AS text), current_schema()
                       ) AS exact_definition
                FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid
                JOIN pg_namespace n ON n.oid=c.relnamespace
                WHERE n.nspname=current_schema() AND c.relname=:name
            """),
            {"name": _INDEX},
        )
        .mappings()
        .one_or_none()
    )


def upgrade() -> None:
    # Commit the independent concurrent index first. A failed later ALTER can
    # retry without either rewriting receipts or accepting an invalid index.
    with op.get_context().autocommit_block():
        state = _index_state()
        if state is not None and not state["exact_definition"]:
            raise RuntimeError(f"{_INDEX} has an unexpected definition; review before migrating")
        if state is not None and not state["usable"]:
            op.execute(sa.text(f"DROP INDEX CONCURRENTLY {_INDEX}"))
        if state is None or not state["usable"]:
            op.execute(
                sa.text(
                    f"CREATE INDEX CONCURRENTLY {_INDEX} ON llm_usage_events "
                    "(conversation_id,call_id,created_at DESC) INCLUDE (usage_event_key,agent_id) WHERE success IS TRUE"
                )
            )
        state = _index_state()
        if state is None or not state["usable"] or not state["exact_definition"]:
            raise RuntimeError(f"{_INDEX} did not become usable")
    op.execute("SET LOCAL lock_timeout='5s'")
    op.execute("SET LOCAL statement_timeout='30s'")
    op.add_column("llm_parameter_receipts", sa.Column("saved_agent_id", sa.String(255), nullable=True))
    op.add_column("llm_parameter_receipts", sa.Column("saved_agent_revision", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "llm_parameter_receipts_saved_definition_check",
        "llm_parameter_receipts",
        "(saved_agent_id IS NULL) = (saved_agent_revision IS NULL) "
        "AND (saved_agent_id IS NULL OR length(saved_agent_id)>0) AND saved_agent_revision>0",
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout='5s'")
    op.execute("LOCK TABLE llm_parameter_receipts IN ACCESS EXCLUSIVE MODE")
    if op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM llm_parameter_receipts WHERE saved_agent_id IS NOT NULL)")
    ):
        raise RuntimeError("Saved agent definition evidence must be retained; cannot downgrade populated receipts")
    op.drop_constraint("llm_parameter_receipts_saved_definition_check", "llm_parameter_receipts", type_="check")
    op.drop_column("llm_parameter_receipts", "saved_agent_revision")
    op.drop_column("llm_parameter_receipts", "saved_agent_id")
    op.drop_index(_INDEX, table_name="llm_usage_events")
