"""Drop the lifecycle columns left for older servers (ES-1022).

0509 is the first boundary where no model selects these columns. Databases
jumping over it require a maintenance hold. Keep the triggers running until
the column drops, which also remove their dependent indexes and the obsolete
knowledge base check in the same transaction. The timestamp indexes and
the publication check remain in force.

Revision ID: 0510_drop_lifecycle_flags
Revises: 0509_unmap_lifecycle_flags
Create Date: 2026-12-14
"""

from alembic import op
import sqlalchemy as sa

from migrations import backfill_v1
from migrations.online_index_v1 import create_index_concurrently

revision = "0510_drop_lifecycle_flags"
down_revision = "0509_unmap_lifecycle_flags"
branch_labels = None
depends_on = None
backward_compatible = True
compatible_after = "0509_unmap_lifecycle_flags"

_FLAGS = (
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
    "mention_types",
    "prompt_blocks",
    "skills",
    "slack_user_links",
)
_KB_TRIGGER = "knowledge_bases_sync_published_archived_at"
_SYSTEM_KB = """extra_metadata @> '{"managed_by": "system_kb"}'::jsonb"""
_USABLE = "published_at IS NOT NULL AND archived_at IS NULL"
_PAIRS = (
    ("llm_configurations", "is_active", "deleted_at"),
    ("custom_api_integrations", "is_active", "deleted_at"),
    ("slack_installations", "is_enabled", "disabled_at"),
)
# Indexes removed with the columns, recreated only on downgrade.
_LEGACY_INDEXES = (
    (
        "idx_conversations_active_updated_at",
        "CREATE INDEX CONCURRENTLY idx_conversations_active_updated_at "
        "ON conversations (updated_at DESC)"
        " WHERE is_active",
    ),
    (
        "idx_conversations_cursor",
        "CREATE INDEX CONCURRENTLY idx_conversations_cursor "
        "ON conversations (updated_at DESC, id DESC)"
        " WHERE is_active",
    ),
    (
        "idx_conversations_partition_cursor",
        "CREATE INDEX CONCURRENTLY idx_conversations_partition_cursor "
        "ON conversations (scope_partition_key, updated_at DESC, id DESC)"
        " WHERE is_active",
    ),
    (
        "conversation_topic_eligible_idx",
        "CREATE INDEX CONCURRENTLY conversation_topic_eligible_idx "
        "ON conversations (last_message_at, id)"
        " WHERE is_active AND owner_user_id IS NOT NULL AND scope_partition_key IS NULL",
    ),
    (
        "uq_slack_user_links_active_user",
        "CREATE UNIQUE INDEX CONCURRENTLY uq_slack_user_links_active_user "
        "ON slack_user_links (slack_team_id, slack_user_id)"
        " WHERE is_active",
    ),
    (
        "uq_slack_user_links_active_principal",
        "CREATE UNIQUE INDEX CONCURRENTLY uq_slack_user_links_active_principal "
        "ON slack_user_links (slack_team_id, principal_id)"
        " WHERE is_active",
    ),
    ("ix_llm_configs_active", "CREATE INDEX CONCURRENTLY ix_llm_configs_active ON llm_configurations (is_active)"),
    ("ix_llm_configs_deleted", "CREATE INDEX CONCURRENTLY ix_llm_configs_deleted ON llm_configurations (deleted_at)"),
    (
        "idx_slack_installations_enabled",
        "CREATE INDEX CONCURRENTLY idx_slack_installations_enabled ON slack_installations (is_enabled)",
    ),
    (
        "ix_custom_api_integrations_active",
        "CREATE INDEX CONCURRENTLY ix_custom_api_integrations_active ON custom_api_integrations (is_active)",
    ),
)


def _require_agreement(table: str, mismatch: str) -> None:
    if op.get_bind().scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE {mismatch})")):
        raise RuntimeError(f"{table}: reconcile legacy lifecycle state with timestamps before dropping columns")


def _drop_sync(table: str, function: str) -> None:
    op.execute(f"DROP TRIGGER {function} ON {table}")
    op.execute(f"DROP FUNCTION {function}()")


def upgrade() -> None:
    # Check before taking any exclusive DDL locks, especially on conversations.
    for table in _FLAGS:
        _require_agreement(table, "is_active IS DISTINCT FROM (archived_at IS NULL)")
    _require_agreement("knowledge_bases", f"is_active IS DISTINCT FROM ({_USABLE})")
    for table, flag, stamp in _PAIRS:
        _require_agreement(
            table, f"{flag} IS DISTINCT FROM (archived_at IS NULL) OR {stamp} IS DISTINCT FROM archived_at"
        )

    for table in _FLAGS:
        _drop_sync(table, f"{table}_sync_archived_at")
        op.drop_column(table, "is_active")
    _drop_sync("knowledge_bases", _KB_TRIGGER)
    op.drop_column("knowledge_bases", "is_active")
    for table, flag, stamp in _PAIRS:
        _drop_sync(table, f"{table}_sync_archived_at")
        op.execute(f"ALTER TABLE {table} DROP COLUMN {flag}, DROP COLUMN {stamp}")


def _restore_flag(table: str) -> None:
    function = f"{table}_sync_archived_at"
    columns = " OF is_active, archived_at" if table in ("conversations", "agents") else ""
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION {function}() RETURNS trigger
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
    op.execute(f"DROP TRIGGER IF EXISTS {function} ON {table}")
    op.execute(
        f"CREATE TRIGGER {function} BEFORE INSERT OR UPDATE{columns} ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION {function}()"
    )


def _restore_publication_flag() -> None:
    op.execute("ALTER TABLE knowledge_bases ADD COLUMN IF NOT EXISTS is_active boolean NOT NULL DEFAULT false")
    op.execute(f"UPDATE knowledge_bases SET is_active = ({_USABLE}) WHERE is_active IS DISTINCT FROM ({_USABLE})")
    op.execute("ALTER TABLE knowledge_bases DROP CONSTRAINT IF EXISTS ck_knowledge_bases_empty_index_inactive")
    op.execute(
        "ALTER TABLE knowledge_bases ADD CONSTRAINT ck_knowledge_bases_empty_index_inactive "
        "CHECK (NOT (source_index_empty AND is_active))"
    )
    op.execute(
        f"""
        CREATE OR REPLACE FUNCTION {_KB_TRIGGER}() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.published_at IS NULL AND NEW.archived_at IS NULL AND NEW.is_active THEN
                    NEW.published_at := now();
                END IF;
            ELSIF NEW.published_at IS NOT DISTINCT FROM OLD.published_at
                  AND NEW.archived_at IS NOT DISTINCT FROM OLD.archived_at
                  AND NEW.is_active IS DISTINCT FROM OLD.is_active THEN
                IF NEW.is_active THEN
                    NEW.published_at := COALESCE(NEW.published_at, now());
                    NEW.archived_at := NULL;
                ELSIF NEW.source_index_empty THEN
                    NEW.published_at := NULL;
                ELSIF NEW.{_SYSTEM_KB} THEN
                    NEW.archived_at := now();
                ELSE
                    NEW.published_at := NULL;
                END IF;
            END IF;
            NEW.is_active := NEW.published_at IS NOT NULL AND NEW.archived_at IS NULL;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(f"DROP TRIGGER IF EXISTS {_KB_TRIGGER} ON knowledge_bases")
    op.execute(
        f"CREATE TRIGGER {_KB_TRIGGER} BEFORE INSERT OR UPDATE ON knowledge_bases "
        f"FOR EACH ROW EXECUTE FUNCTION {_KB_TRIGGER}()"
    )


def _restore_pairs() -> None:
    for table, flag, stamp in _PAIRS:
        op.execute(
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {flag} boolean NOT NULL DEFAULT true, "
            f"ADD COLUMN IF NOT EXISTS {stamp} timestamptz"
        )
        op.execute(
            f"UPDATE {table} SET {flag} = (archived_at IS NULL), {stamp} = archived_at "
            f"WHERE {flag} IS DISTINCT FROM (archived_at IS NULL) OR {stamp} IS DISTINCT FROM archived_at"
        )
        # The 0468 trigger body, with the identity conversion every timestamptz legacy column uses.
        op.execute(
            f"""
            CREATE OR REPLACE FUNCTION {table}_sync_archived_at() RETURNS trigger
            LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'INSERT' THEN
                    IF NEW.archived_at IS NULL AND NEW.{stamp} IS NOT NULL THEN
                        NEW.archived_at := NEW.{stamp};
                    END IF;
                ELSIF NEW.archived_at IS NOT DISTINCT FROM OLD.archived_at THEN
                    IF NEW.{stamp} IS DISTINCT FROM OLD.{stamp} THEN
                        NEW.archived_at := NEW.{stamp};
                    ELSIF NEW.{flag} IS DISTINCT FROM OLD.{flag} THEN
                        NEW.archived_at := CASE WHEN NEW.{flag} THEN NULL ELSE now() END;
                    END IF;
                END IF;
                NEW.{stamp} := NEW.archived_at;
                NEW.{flag} := NEW.archived_at IS NULL;
                RETURN NEW;
            END;
            $$
            """
        )
        op.execute(f"DROP TRIGGER IF EXISTS {table}_sync_archived_at ON {table}")
        op.execute(
            f"CREATE TRIGGER {table}_sync_archived_at BEFORE INSERT OR UPDATE ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {table}_sync_archived_at()"
        )


def downgrade() -> None:
    for table in _FLAGS:
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS is_active boolean NOT NULL DEFAULT true")
        if table != "conversations":
            op.execute(
                f"UPDATE {table} SET is_active = (archived_at IS NULL) "
                "WHERE is_active IS DISTINCT FROM (archived_at IS NULL)"
            )
            _restore_flag(table)
    _restore_publication_flag()
    _restore_pairs()
    # Fill the flag before restoring its trigger so it cannot reset an original archive time to now().
    backfill_v1.run_batched(
        "0510_restore_conversation_flags",
        "WITH batch AS (SELECT id FROM conversations WHERE id > :after "
        "AND is_active IS DISTINCT FROM (archived_at IS NULL) ORDER BY id LIMIT :batch_size) "
        "UPDATE conversations c SET is_active = (c.archived_at IS NULL) FROM batch "
        "WHERE c.id = batch.id RETURNING c.id",
        start_after="",
    )
    _restore_flag("conversations")
    for name, ddl in _LEGACY_INDEXES:
        create_index_concurrently(name, ddl)
