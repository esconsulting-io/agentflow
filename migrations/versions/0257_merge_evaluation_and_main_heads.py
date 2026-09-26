"""Join the evaluation migration branch with main's memory and wiki branch.

Revision ID: 0257_merge_evaluation_main
Revises: 0256_backfill_evaluation_candidate_answers, 0244_maintenance_claim_scope_partition
"""

revision = "0257_merge_evaluation_main"
down_revision = ("0256_backfill_evaluation_candidate_answers", "0244_maintenance_claim_scope_partition")
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Both parent migrations own their schema changes; this only joins the graph.
    pass


def downgrade() -> None:
    # Splitting the graph at this revision has no schema changes to undo.
    pass
