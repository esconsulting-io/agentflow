"""Share existing evaluation conversations read-only with the whole tenant.

Evaluations are shared by tenant: every tenant user can read every run and open its candidate and judge
conversations. New evaluation conversations get the conversation model's existing tenant viewer grant
(``grantee_type='tenant'``, ``grantee_id='*'``) when they are created; this gives the same grant to every evaluation
conversation that 0261 left owned by the evaluation service. The per-user viewer shares those rows already carry stay
as they are: they grant nothing the tenant grant does not. Conversations that already have an active tenant grant are
skipped, so the upgrade is idempotent.

Revision ID: 0262_evaluation_tenant_viewer
Revises: 0261_evaluation_conversation_owner
"""

from alembic import op
import sqlalchemy as sa

revision = "0262_evaluation_tenant_viewer"
down_revision = "0261_evaluation_conversation_owner"
branch_labels = None
depends_on = None

# framework.context.tool_context.EVALUATION_SERVICE_IDENTITY.user_id, frozen as data.
EVALUATION_OWNER_USER_ID = "afp:v1:service:YWdlbnRmbG93:YWdlbnRmbG93Oi8vZXZhbHVhdGlvbnM:ZXZhbHVhdGlvbi1ydW5uZXI"


def upgrade() -> None:
    op.get_bind().execute(
        sa.text(
            """
            INSERT INTO conversation_grants (
                id, conversation_id, grantee_type, grantee_id, access_level,
                grant_source, granted_by_user_id, created_at, updated_at
            )
            SELECT
                'cg_eval_tenant_' || md5(c.id),
                c.id,
                'tenant',
                '*',
                'viewer',
                'conversation_access_visibility',
                c.owner_user_id,
                now(),
                now()
            FROM conversations AS c
            WHERE c.origin_type = 'experiment'
              AND c.owner_user_id = :evaluation_owner
            ON CONFLICT DO NOTHING
            """
        ),
        {"evaluation_owner": EVALUATION_OWNER_USER_ID},
    )


def downgrade() -> None:
    # Return every evaluation conversation to reader-by-share. Conversations created after this upgrade carry no
    # per-user share, so after a downgrade only the evaluation service can read them until they are shared again.
    op.get_bind().execute(
        sa.text(
            """
            DELETE FROM conversation_grants AS grant_row
            USING conversations AS c
            WHERE grant_row.conversation_id = c.id
              AND grant_row.grantee_type = 'tenant'
              AND c.origin_type = 'experiment'
              AND c.owner_user_id = :evaluation_owner
            """
        ),
        {"evaluation_owner": EVALUATION_OWNER_USER_ID},
    )
