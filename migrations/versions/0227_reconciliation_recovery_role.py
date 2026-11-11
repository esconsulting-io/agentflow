"""Provision the database owner's financial recovery lane on normal migration."""

from alembic import op

revision = "0227_funder_recovery_role"
down_revision = "0226_merge_chat_maintenance"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # Same principal used by the existing tenant migration/runtime composition.
    # Do not grant arbitrary roles or allow the request path to grant membership.
    op.execute("SELECT pg_advisory_xact_lock(hashtext('agentflow_budget_recovery'))")
    op.execute("""
        DO $role$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='agentflow_budget_recovery') THEN
                CREATE ROLE agentflow_budget_recovery NOLOGIN;
            END IF;
            IF NOT pg_has_role(session_user, 'agentflow_budget_recovery', 'MEMBER') THEN
                EXECUTE format('GRANT agentflow_budget_recovery TO %I', session_user);
            END IF;
        END $role$;
    """)


def downgrade() -> None:
    # Membership is shared across tenant databases; rolling one back must not
    # revoke another tenant's ability to settle or recover retained charges.
    pass
