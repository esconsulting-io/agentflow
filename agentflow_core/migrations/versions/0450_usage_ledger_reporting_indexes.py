"""Cover reporting scalars without repeatedly reading wide immutable ledger rows."""

from alembic import op
import sqlalchemy as sa

revision = "0450_usage_ledger_reporting_indexes"
down_revision = "0449_unexecuted_response_index"
branch_labels = None
depends_on = None
backward_compatible = True

_INDEXES = (
    (
        "idx_llm_usage_reporting",
        """CREATE INDEX CONCURRENTLY idx_llm_usage_reporting
        ON llm_usage_events (tenant_name, created_at)
        INCLUDE (id, user_id, principal_type, agent_id, agent_name,
                 provider, model_name, input_tokens, output_tokens, cached_tokens,
                 cache_write_tokens, reasoning_tokens, duration_ms, success,
                 accounting_contract_version, total_cost_usd)""",
    ),
    (
        "idx_llm_usage_embedding_events",
        """CREATE INDEX CONCURRENTLY idx_llm_usage_embedding_events
        ON llm_usage_events (tenant_name, created_at, id)
        WHERE COALESCE(metadata ->> 'operation', '') = 'embedding'""",
    ),
)


def upgrade() -> None:
    for name, statement in _INDEXES:
        with op.get_context().autocommit_block():
            connection = op.get_bind()
            valid = connection.execute(
                sa.text("SELECT indisvalid FROM pg_index WHERE indexrelid=to_regclass(:name)"), {"name": name}
            ).scalar_one_or_none()
            if valid is True:
                continue
            original_timeout = connection.execute(sa.text("SHOW lock_timeout")).scalar_one()
            lock_ms = int(
                connection.execute(sa.text("SELECT setting FROM pg_settings WHERE name='lock_timeout'")).scalar_one()
            )
            # Concurrent builds do not block writers, but wait for old transactions.
            # A five-second DDL lock budget failed a real online index rollout.
            timeout = "0" if lock_ms == 0 else f"{max(lock_ms, 60000)}ms"
            connection.execute(sa.text("SELECT set_config('lock_timeout', :timeout, false)"), {"timeout": timeout})
            try:
                if valid is False:
                    op.execute(sa.text(f"DROP INDEX CONCURRENTLY {name}"))
                op.execute(sa.text(statement))
            finally:
                connection.execute(
                    sa.text("SELECT set_config('lock_timeout', :timeout, false)"), {"timeout": original_timeout}
                )


def downgrade() -> None:
    for name, _statement in reversed(_INDEXES):
        with op.get_context().autocommit_block():
            op.execute(sa.text(f"DROP INDEX CONCURRENTLY {name}"))
