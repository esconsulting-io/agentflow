"""Mark the first schema revision served without legacy lifecycle mappings (ES-1022).

The schema stays expanded in both directions. The next revision uses this boundary
as its compatible_after so a database jumping over it gets a maintenance hold.
Check that the columns needed by the target code exist without scanning any rows.

Revision ID: 0509_unmap_lifecycle_flags
Revises: 0508_tool_workspace_sharing
Create Date: 2026-12-14
"""

from alembic import op

revision = "0509_unmap_lifecycle_flags"
down_revision = "0508_tool_workspace_sharing"
branch_labels = None
depends_on = None
backward_compatible = True

_TABLES = (
    "agent_artifacts",
    "agent_guardrails",
    "agent_knowledge_bases",
    "agent_mcp_servers",
    "agent_skills",
    "agent_subagents",
    "agent_tools",
    "agents",
    "artifacts",
    "conversations",
    "guardrails",
    "knowledge_bases",
    "mention_types",
    "prompt_blocks",
    "skills",
    "slack_user_links",
)


def upgrade() -> None:
    for table in _TABLES:
        op.execute(f"SELECT archived_at FROM {table} LIMIT 0")
    op.execute("SELECT published_at FROM knowledge_bases LIMIT 0")


def downgrade() -> None:
    for table in _TABLES:
        op.execute(f"SELECT is_active FROM {table} LIMIT 0")
