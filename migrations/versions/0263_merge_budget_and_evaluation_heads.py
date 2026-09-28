"""Join main's budget funding/hold-expiry and execution-part-id branch with the evaluation branches.

Revision ID: 0263_merge_budget_evaluation
Revises: 0259_provider_attempt_conversation_index, 0260_evaluation_candidate_reasoning_identity,
    0247_conversation_scoped_execution_part_ids, 0262_evaluation_tenant_viewer
"""

revision = "0263_merge_budget_evaluation"
down_revision = (
    "0259_provider_attempt_conversation_index",
    "0260_evaluation_candidate_reasoning_identity",
    "0247_conversation_scoped_execution_part_ids",
    "0262_evaluation_tenant_viewer",
)
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Every parent migration owns its schema changes; this only joins the graph.
    pass


def downgrade() -> None:
    # Splitting the graph at this revision has no schema changes to undo.
    pass
