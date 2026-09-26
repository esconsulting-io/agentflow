"""Join main's budget funding/hold-expiry branch with the evaluation branch.

Revision ID: 0260_merge_budget_evaluation
Revises: 0259_provider_attempt_conversation_index, 0246_funder_hold_expiry
"""

revision = "0260_merge_budget_evaluation"
down_revision = ("0259_provider_attempt_conversation_index", "0246_funder_hold_expiry")
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Both parent migrations own their schema changes; this only joins the graph.
    pass


def downgrade() -> None:
    # Splitting the graph at this revision has no schema changes to undo.
    pass
