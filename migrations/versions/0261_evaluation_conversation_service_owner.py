"""Give existing evaluation conversations to the evaluation service owner.

Every experiment-origin conversation (evaluation candidates, judges, and one-off evaluation chats) was owned by the
principal that ran it: the run owner, or the eval environment's persona (whose candidates 0250 already shares with
the run owner). New ones belong to the evaluation service and every reader holds a viewer share. This re-owns the
old rows the same way: the previous owner's owner grant becomes a viewer share and the evaluation service gets the
owner grant. Rows already owned by the evaluation service are left alone, so the upgrade is idempotent.

Revision ID: 0261_evaluation_conversation_owner
Revises: 0257_merge_evaluation_main
"""

from alembic import op
import sqlalchemy as sa

revision = "0261_evaluation_conversation_owner"
down_revision = "0257_merge_evaluation_main"
branch_labels = None
depends_on = None

# framework.context.tool_context.EVALUATION_SERVICE_IDENTITY.user_id, frozen as data.
EVALUATION_OWNER_USER_ID = "afp:v1:service:YWdlbnRmbG93:YWdlbnRmbG93Oi8vZXZhbHVhdGlvbnM:ZXZhbHVhdGlvbi1ydW5uZXI"

_LEGACY = """
    c.origin_type = 'experiment'
    AND c.owner_user_id IS DISTINCT FROM :evaluation_owner
"""


def upgrade() -> None:
    bind = op.get_bind()
    params = {"evaluation_owner": EVALUATION_OWNER_USER_ID}
    bind.execute(
        sa.text(
            f"""
            UPDATE conversation_grants AS grant_row
            SET access_level = 'viewer', grant_source = 'conversation_access_share', updated_at = now()
            FROM conversations AS c
            WHERE {_LEGACY}
              AND grant_row.conversation_id = c.id
              AND grant_row.grantee_type = 'user'
              AND grant_row.grantee_id = c.owner_user_id
              AND grant_row.access_level = 'owner'
              AND grant_row.revoked_at IS NULL
            """
        ),
        params,
    )
    bind.execute(
        sa.text(
            f"""
            INSERT INTO conversation_grants (
                id, conversation_id, grantee_type, grantee_id, access_level,
                grant_source, granted_by_user_id, created_at, updated_at
            )
            SELECT
                'cg_eval_' || md5(c.id || ':' || :evaluation_owner),
                c.id,
                'user',
                :evaluation_owner,
                'owner',
                'owner',
                :evaluation_owner,
                now(),
                now()
            FROM conversations AS c
            WHERE {_LEGACY}
            ON CONFLICT DO NOTHING
            """
        ),
        params,
    )
    bind.execute(
        sa.text(f"UPDATE conversations AS c SET owner_user_id = :evaluation_owner WHERE {_LEGACY}"),
        params,
    )


def downgrade() -> None:
    # The previous owner is indistinguishable from the other viewer shares afterwards, and every earlier reader keeps
    # read access, so the rows stay usable without reversal.
    pass
