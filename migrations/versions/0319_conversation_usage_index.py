"""Read exact conversation spend without scanning the tenant usage ledger."""

from alembic import op
import sqlalchemy as sa

revision = "0319_conversation_usage_index"
down_revision = "0318_conversation_citation_handles"
branch_labels = None
depends_on = None
backward_compatible = False

_INDEX = "llm_usage_events_conversation_contract_idx"


def _index_state():
    return (
        op.get_bind()
        .execute(
            sa.text(
                """
                SELECT
                    metadata.indisvalid AND metadata.indisready AS usable,
                    pg_get_indexdef(metadata.indexrelid) = format(
                        'CREATE INDEX %I ON %I.%I USING btree '
                        '(conversation_id, accounting_contract_version) '
                        'INCLUDE (total_cost_usd, id) WHERE (conversation_id IS NOT NULL)',
                        CAST(:name AS text), current_schema(), 'llm_usage_events'
                    ) AS exact_definition
                FROM pg_index metadata
                JOIN pg_class index_relation ON index_relation.oid = metadata.indexrelid
                JOIN pg_namespace namespace ON namespace.oid = index_relation.relnamespace
                WHERE namespace.nspname = current_schema() AND index_relation.relname = :name
                """
            ),
            {"name": _INDEX},
        )
        .mappings()
        .one_or_none()
    )


def upgrade() -> None:
    # Failed concurrent builds retain an invalid named index. A name-only
    # IF NOT EXISTS would certify that unusable residue on the next deploy.
    with op.get_context().autocommit_block():
        state = _index_state()
        if state is not None:
            if state["usable"]:
                if not state["exact_definition"]:
                    raise RuntimeError(f"{_INDEX} has an unexpected definition; review it before migrating")
                return
            op.execute(sa.text(f"DROP INDEX CONCURRENTLY {_INDEX}"))
        op.execute(
            sa.text(
                f"CREATE INDEX CONCURRENTLY {_INDEX} "
                "ON llm_usage_events (conversation_id, accounting_contract_version) "
                "INCLUDE (total_cost_usd, id) WHERE conversation_id IS NOT NULL"
            )
        )
        state = _index_state()
        if state is None or not state["usable"] or not state["exact_definition"]:
            raise RuntimeError(f"{_INDEX} did not become a usable exact conversation usage index")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX}"))
