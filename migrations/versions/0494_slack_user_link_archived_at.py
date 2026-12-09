"""Expand: ``slack_user_links.archived_at`` becomes the Slack user link's lifecycle column (CQ-093 stage c4x, DATA-5).

A Slack user link was live while ``is_active``; unlinking (by the user or a Slack admin) cleared the flag and kept the
row, and linking again inserts a new row. This expand step adds ``archived_at timestamptz`` (NULL = linked), backfills
it from the flag, and installs a BEFORE INSERT OR UPDATE trigger that keeps ``is_active`` derived from it for the
previous release:

- a writer that sets ``archived_at`` (this release) wins; ``is_active`` is derived from it;
- a writer that leaves ``archived_at`` alone but changes ``is_active`` (the previous release during a rolling deploy)
  moves ``archived_at`` to match.

The two one-live-row unique indexes (per Slack user, per principal, in a workspace) are built again (concurrently) on
``archived_at IS NULL``. The old ``is_active`` indexes stay until the contract revision: the previous release links
with ``ON CONFLICT (slack_team_id, slack_user_id) WHERE is_active`` and needs one as its arbiter. With the trigger both
pairs cover the same rows. A later contract revision drops ``is_active`` (and with it the old indexes) and the trigger.

Revision ID: 0494_slack_user_link_archived_at
Revises: 0493_skill_archived_at
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0494_slack_user_link_archived_at"
down_revision = "0493_skill_archived_at"
branch_labels = None
depends_on = None
backward_compatible = True

_FUNCTION = "slack_user_links_sync_archived_at"
# Built by the upgrade, dropped by the downgrade: (name, CREATE statement).
_LIVE_INDEXES = (
    (
        "uq_slack_user_links_live_user",
        "CREATE UNIQUE INDEX CONCURRENTLY uq_slack_user_links_live_user "
        "ON slack_user_links (slack_team_id, slack_user_id) WHERE archived_at IS NULL",
    ),
    (
        "uq_slack_user_links_live_principal",
        "CREATE UNIQUE INDEX CONCURRENTLY uq_slack_user_links_live_principal "
        "ON slack_user_links (slack_team_id, principal_id) WHERE archived_at IS NULL",
    ),
)


def upgrade() -> None:
    op.execute("ALTER TABLE slack_user_links ADD COLUMN IF NOT EXISTS archived_at timestamptz")
    op.execute("UPDATE slack_user_links SET archived_at = updated_at WHERE archived_at IS NULL AND NOT is_active")
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION {_FUNCTION}() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.archived_at IS NULL AND NOT NEW.is_active THEN
                    NEW.archived_at := now();
                END IF;
            ELSIF NEW.archived_at IS NOT DISTINCT FROM OLD.archived_at
                  AND NEW.is_active IS DISTINCT FROM OLD.is_active THEN
                NEW.archived_at := CASE WHEN NEW.is_active THEN NULL ELSE now() END;
            END IF;
            NEW.is_active := NEW.archived_at IS NULL;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON slack_user_links")
    op.execute(
        f"CREATE TRIGGER {_FUNCTION} BEFORE INSERT OR UPDATE ON slack_user_links "
        f"FOR EACH ROW EXECUTE FUNCTION {_FUNCTION}()"
    )
    for name, ddl in _LIVE_INDEXES:
        create_index_concurrently(name, ddl)


def downgrade() -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {_FUNCTION} ON slack_user_links")
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNCTION}()")
    op.execute("UPDATE slack_user_links SET is_active = (archived_at IS NULL)")
    for name, _ddl in _LIVE_INDEXES:
        drop_index_concurrently(name)
    op.execute("ALTER TABLE slack_user_links DROP COLUMN IF EXISTS archived_at")
