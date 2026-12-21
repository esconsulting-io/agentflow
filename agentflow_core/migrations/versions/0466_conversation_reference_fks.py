"""Give the two remaining in-database conversation references real foreign keys (CQ-096, DATA-5).

``cached_results.conversation_id`` is owned by its conversation (CASCADE: a deleted conversation's tool-result
cache is unreadable). ``integration_failure_ledger.conversation_id`` is last-failure provenance (SET NULL: the
per-user/entry/agent failure counter outlives the conversation that tripped it).

Each constraint is added NOT VALID first, so every write from here on is checked, then existing orphans are
removed (cache rows deleted, ledger provenance nulled) and the constraint is validated. Data change: orphaned
cache rows of already-deleted conversations are deleted; orphaned ledger rows keep their counters with
``conversation_id`` set to NULL.
"""

from alembic import op

revision = "0466_conversation_reference_fks"
down_revision = "0462_conversation_timestamptz"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute(
        "ALTER TABLE cached_results ADD CONSTRAINT fk_cached_results_conversation "
        "FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE NOT VALID"
    )
    op.execute(
        "ALTER TABLE integration_failure_ledger ADD CONSTRAINT fk_integration_failure_ledger_conversation "
        "FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE SET NULL NOT VALID"
    )
    op.execute(
        "DELETE FROM cached_results AS cache "
        "WHERE NOT EXISTS (SELECT 1 FROM conversations AS c WHERE c.id = cache.conversation_id)"
    )
    op.execute(
        "UPDATE integration_failure_ledger AS ledger SET conversation_id = NULL "
        "WHERE ledger.conversation_id IS NOT NULL "
        "AND NOT EXISTS (SELECT 1 FROM conversations AS c WHERE c.id = ledger.conversation_id)"
    )
    op.execute("ALTER TABLE cached_results VALIDATE CONSTRAINT fk_cached_results_conversation")
    op.execute("ALTER TABLE integration_failure_ledger VALIDATE CONSTRAINT fk_integration_failure_ledger_conversation")


def downgrade() -> None:
    # Dropping the constraints is the schema inverse; the orphan rows removed on upgrade were unreachable.
    op.drop_constraint("fk_integration_failure_ledger_conversation", "integration_failure_ledger", type_="foreignkey")
    op.drop_constraint("fk_cached_results_conversation", "cached_results", type_="foreignkey")
