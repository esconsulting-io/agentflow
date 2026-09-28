from __future__ import annotations

import importlib
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.context.tool_context import EVALUATION_SERVICE_IDENTITY
from framework.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]

EVALUATION = EVALUATION_SERVICE_IDENTITY.user_id
RUN_OWNER = "afp:v1:human:run-owner"
PERSONA = "afp:v1:human:persona"
CHAT_USER = "afp:v1:human:chat-user"

# Temp tables shadow the real ones for this connection, carrying only the columns and grant constraints 0261 and
# 0262 use.
_SCHEMA = [
    "CREATE TEMP TABLE conversations (id TEXT PRIMARY KEY, owner_user_id TEXT, origin_type TEXT) ON COMMIT DROP",
    """
    CREATE TEMP TABLE conversation_grants (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        grantee_type TEXT NOT NULL,
        grantee_id TEXT NOT NULL,
        access_level TEXT NOT NULL CHECK (access_level != 'owner' OR grant_source = 'owner'),
        grant_source TEXT,
        granted_by_user_id TEXT,
        created_at TIMESTAMP NOT NULL,
        updated_at TIMESTAMP NOT NULL,
        revoked_at TIMESTAMP
    ) ON COMMIT DROP
    """,
    """
    CREATE UNIQUE INDEX ON conversation_grants (conversation_id, grantee_type, grantee_id)
    WHERE revoked_at IS NULL
    """,
]


def _grant(conversation_id: str, grantee_id: str, access_level: str, grant_source: str) -> dict[str, str]:
    return {
        "id": f"{conversation_id}:{grantee_id}",
        "conversation_id": conversation_id,
        "grantee_id": grantee_id,
        "access_level": access_level,
        "grant_source": grant_source,
    }


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required")
def test_upgrade_gives_legacy_evaluation_conversations_to_the_evaluation_service_and_the_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a legacy candidate, judge or one-off evaluation conversation keeps a human or persona owner, when
    its previous owner or its run owner loses read access, when it is not shared read-only with the whole tenant,
    when a non-evaluation conversation changes, or when a second upgrade changes anything."""
    migrations = [
        importlib.import_module("migrations.versions.0261_evaluation_conversation_service_owner"),
        importlib.import_module("migrations.versions.0262_evaluation_conversation_tenant_viewer"),
    ]
    engine = sa.create_engine(
        parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    )
    try:
        with engine.begin() as connection:
            for statement in _SCHEMA:
                connection.execute(sa.text(statement))
            connection.execute(
                sa.text("INSERT INTO conversations VALUES (:id, :owner, :origin)"),
                [
                    {"id": "env-candidate", "owner": PERSONA, "origin": "experiment"},
                    {"id": "env-judge", "owner": RUN_OWNER, "origin": "experiment"},
                    {"id": "plain-candidate", "owner": RUN_OWNER, "origin": "experiment"},
                    {"id": "plain-judge", "owner": RUN_OWNER, "origin": "experiment"},
                    {"id": "one-off-eval-chat", "owner": CHAT_USER, "origin": "experiment"},
                    {"id": "already-migrated", "owner": EVALUATION, "origin": "experiment"},
                    {"id": "user-chat", "owner": RUN_OWNER, "origin": "user_chat"},
                ],
            )
            connection.execute(
                sa.text(
                    """
                    INSERT INTO conversation_grants (
                        id, conversation_id, grantee_type, grantee_id, access_level, grant_source, created_at,
                        updated_at
                    )
                    VALUES (
                        :id, :conversation_id, 'user', :grantee_id, :access_level, :grant_source, now(), now()
                    )
                    """
                ),
                [
                    _grant("env-candidate", PERSONA, "owner", "owner"),
                    _grant("env-candidate", RUN_OWNER, "viewer", "conversation_access_share"),
                    _grant("env-judge", RUN_OWNER, "owner", "owner"),
                    _grant("plain-candidate", RUN_OWNER, "owner", "owner"),
                    _grant("plain-judge", RUN_OWNER, "owner", "owner"),
                    _grant("one-off-eval-chat", CHAT_USER, "owner", "owner"),
                    _grant("already-migrated", EVALUATION, "owner", "owner"),
                    _grant("already-migrated", RUN_OWNER, "viewer", "conversation_access_share"),
                    _grant("user-chat", RUN_OWNER, "owner", "owner"),
                ],
            )
            for migration in migrations:
                monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            def snapshot() -> tuple[dict[str, str], set[tuple[str, str, str, str]]]:
                owners = dict(connection.execute(sa.text("SELECT id, owner_user_id FROM conversations")).all())
                grants = connection.execute(
                    sa.text(
                        """
                        SELECT conversation_id, grantee_id, access_level, grant_source
                        FROM conversation_grants
                        WHERE revoked_at IS NULL
                        """
                    )
                ).all()
                return owners, {tuple(row) for row in grants}

            for migration in migrations:
                migration.upgrade()
            first = snapshot()
            for migration in migrations:
                migration.upgrade()
            second = snapshot()
    finally:
        engine.dispose()

    share = "conversation_access_share"
    tenant = ("*", "viewer", "conversation_access_visibility")
    assert first == (
        {
            "env-candidate": EVALUATION,
            "env-judge": EVALUATION,
            "plain-candidate": EVALUATION,
            "plain-judge": EVALUATION,
            "one-off-eval-chat": EVALUATION,
            "already-migrated": EVALUATION,
            "user-chat": RUN_OWNER,
        },
        {
            ("env-candidate", EVALUATION, "owner", "owner"),
            ("env-candidate", *tenant),
            ("env-candidate", PERSONA, "viewer", share),
            ("env-candidate", RUN_OWNER, "viewer", share),
            ("env-judge", EVALUATION, "owner", "owner"),
            ("env-judge", *tenant),
            ("env-judge", RUN_OWNER, "viewer", share),
            ("plain-candidate", EVALUATION, "owner", "owner"),
            ("plain-candidate", *tenant),
            ("plain-candidate", RUN_OWNER, "viewer", share),
            ("plain-judge", EVALUATION, "owner", "owner"),
            ("plain-judge", *tenant),
            ("plain-judge", RUN_OWNER, "viewer", share),
            ("one-off-eval-chat", EVALUATION, "owner", "owner"),
            ("one-off-eval-chat", *tenant),
            ("one-off-eval-chat", CHAT_USER, "viewer", share),
            ("already-migrated", EVALUATION, "owner", "owner"),
            ("already-migrated", *tenant),
            ("already-migrated", RUN_OWNER, "viewer", share),
            ("user-chat", RUN_OWNER, "owner", "owner"),
        },
    )
    assert second == first
