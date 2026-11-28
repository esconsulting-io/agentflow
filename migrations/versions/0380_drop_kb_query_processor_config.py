"""Remove the unread ``query_processor_config`` key from every stored knowledge-base config.

The per-KB query-processing overrides were stored and returned by the KB API but never read by a search; query
rewrite, HyDE and expansion are configured per search (``SearchParams``) and per agent (``kb_retrieval_options``).
The key is not an input of the KB cache fingerprint, so no index becomes stale.

``backward_compatible = False``: the previous release parses stored configs exactly and requires every settings
key, ``query_processor_config`` included, so it could not load a KB after this upgrade. The downgrade restores the
key as an empty object on every row that lacks it; stored values are not restored (no search ever read them).

Revision ID: 0380_drop_kb_query_processor_config
Revises: 0379_conversation_system_prompts
Create Date: 2026-11-28
"""

from __future__ import annotations

from alembic import op

revision = "0380_drop_kb_query_processor_config"
down_revision = "0379_conversation_system_prompts"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute(
        "UPDATE knowledge_bases SET config = config - 'query_processor_config' WHERE config ? 'query_processor_config'"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE knowledge_bases SET config = config || '{\"query_processor_config\": {}}'::jsonb "
        "WHERE NOT config ? 'query_processor_config'"
    )
