"""A populated Slack deployment retains credentials, threads, and pending callbacks on upgrade."""

import importlib
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import get_database

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("outbox_only", [False, True])
async def test_populated_slack_upgrade_preserves_app_and_conversation_identity(processing_tenant, outbox_only):
    database = await get_database()
    migration = importlib.import_module("agentflow_core.migrations.versions.0313_slack_bots")
    schema = "slack_migration_" + uuid.uuid4().hex
    async with database.engine.connect() as connection:
        transaction = await connection.begin()
        try:
            await connection.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
            await connection.execute(sa.text(f'SET LOCAL search_path TO "{schema}"'))
            statements = [
                "CREATE TABLE agents (id varchar(255) PRIMARY KEY, name text)",
                "INSERT INTO agents VALUES ('retained-agent', 'MainAgent')",
                """CREATE TABLE tenant_integrations (
                    integration_id text, deleted_at timestamptz, encrypted_credentials jsonb,
                    credentials_metadata jsonb, is_active boolean, last_tested_at timestamptz,
                    last_test_error text, created_by_user_id text, updated_by_user_id text)""",
                """INSERT INTO tenant_integrations
                    (integration_id, encrypted_credentials, credentials_metadata, is_active)
                    VALUES ('slack_agent', '{"signing_secret":"encrypted-original"}', '{}', true)""",
                """CREATE TABLE conversations (id text, origin_type text, origin_id text, origin_metadata jsonb)""",
                """INSERT INTO conversations VALUES ('retained-conversation', 'slack_thread',
                    'slack:T1:C1:1.2', '{"team_id":"T1"}')""",
                "CREATE TABLE persistence_outbox (handler text, payload jsonb)",
                "INSERT INTO persistence_outbox VALUES ('slack_event_callback', '{"
                + '"tenant_id":"test","payload":{"event_id":"Ev1"}'
                + "}')",
                "CREATE TABLE slack_installations (id int, slack_team_id text)",
                "INSERT INTO slack_installations VALUES (1, 'T1')",
                "CREATE UNIQUE INDEX uq_slack_installations_team ON slack_installations (slack_team_id)",
                "CREATE TABLE slack_oauth_states (id int)",
                "INSERT INTO slack_oauth_states VALUES (2)",
                "CREATE TABLE slack_event_receipts (id int, slack_team_id text, slack_event_id text)",
                "INSERT INTO slack_event_receipts VALUES (3, 'T1', 'Ev1')",
                "CREATE UNIQUE INDEX uq_slack_event_receipts_event ON slack_event_receipts (slack_team_id, "
                "slack_event_id)",
                "CREATE TABLE slack_thread_bindings (id int, slack_team_id text, slack_channel_id text, "
                "slack_thread_ts text, archived_at timestamptz)",
                "INSERT INTO slack_thread_bindings VALUES (4, 'T1', 'C1', '1.2', NULL)",
                "CREATE UNIQUE INDEX uq_slack_thread_bindings_active_thread ON slack_thread_bindings "
                "(slack_team_id, slack_channel_id, slack_thread_ts) WHERE archived_at IS NULL",
            ]
            for statement in statements:
                await connection.execute(sa.text(statement))

            if outbox_only:
                for table in (*migration._BOT_TABLES, "tenant_integrations", "conversations"):
                    await connection.execute(sa.text(f"DELETE FROM {table}"))

            def upgrade(sync_connection):
                with Operations.context(MigrationContext.configure(sync_connection)):
                    migration.upgrade()

            await connection.run_sync(upgrade)
            bot = (
                (await connection.execute(sa.text("SELECT id, agent_id, encrypted_credentials FROM slack_bots")))
                .mappings()
                .one()
            )
            assert str(bot["id"]) == migration.DEFAULT_BOT_ID
            assert bot["agent_id"] == "retained-agent"
            assert bot["encrypted_credentials"] == ({} if outbox_only else {"signing_secret": "encrypted-original"})
            if not outbox_only:
                for table in migration._BOT_TABLES:
                    assert (
                        str(await connection.scalar(sa.text(f"SELECT bot_id FROM {table}"))) == migration.DEFAULT_BOT_ID
                    )
                conversation = (await connection.execute(sa.text("SELECT * FROM conversations"))).mappings().one()
                assert conversation["id"] == "retained-conversation"
                assert conversation["origin_id"] == f"slack-bot:{migration.DEFAULT_BOT_ID}:slack:T1:C1:1.2"
                assert conversation["origin_metadata"] == {"team_id": "T1", "slack_bot_id": migration.DEFAULT_BOT_ID}
            assert await connection.scalar(sa.text("SELECT payload FROM persistence_outbox")) == {
                "tenant_id": "test",
                "payload": {"event_id": "Ev1"},
                "bot_id": migration.DEFAULT_BOT_ID,
            }

            def downgrade(sync_connection):
                with Operations.context(MigrationContext.configure(sync_connection)):
                    migration.downgrade()

            with pytest.raises(RuntimeError, match="Cannot discard Slack bot bindings"):
                await connection.run_sync(downgrade)
        finally:
            # The temporary schema and all fixtures are transactional; production tenant rows are untouched.
            await transaction.rollback()
