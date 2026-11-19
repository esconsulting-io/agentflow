"""Drop ``agent_subagents.config``.

No runtime path reads the column and no API writes it: a relationship row is its ``(parent_id, child_id)`` pair and
``is_active``. Whether a delegation needs approval is the child agent's ``agents.extra_metadata.require_approval``.
The only statement that named the column copied it from a source agent's rows when cloning an agent.

``backward_compatible = False``: the previous release's clone statement selects and inserts the column.

Revision ID: 0352_drop_agent_subagents_config
Revises: 0351_retire_gemini_2_5_models
Create Date: 2026-11-18
"""

from alembic import op
import sqlalchemy as sa

revision = "0352_drop_agent_subagents_config"
down_revision = "0351_retire_gemini_2_5_models"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(sa.text("ALTER TABLE agent_subagents DROP COLUMN config"))


def downgrade() -> None:
    # Dropped values are not restored; every row gets the column default.
    op.execute(sa.text("ALTER TABLE agent_subagents ADD COLUMN config JSONB NOT NULL DEFAULT '{}'"))
