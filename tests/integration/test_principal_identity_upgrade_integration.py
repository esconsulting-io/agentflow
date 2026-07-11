"""PostgreSQL upgrade proof for the provider-neutral principal hard cut."""

from __future__ import annotations

import importlib
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from framework.database.connection import parse_database_url
from framework.identity.principal import PrincipalRef

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


def _sync_url() -> str:
    return parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")


def test_legacy_conversation_access_and_state_survive_principal_cutover(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(
        importlib.import_module("migrations.versions.0123_scheduled_wakeup_principal_identity")
    )
    legacy_id = "auth0|pre-upgrade-user"
    canonical_id = PrincipalRef(
        provider="auth0",
        issuer="https://tenant.auth0.test",
        subject=legacy_id,
        kind="human",
    ).user_id
    monkeypatch.setenv(migration._DEFAULT_PROVIDER_ENV, "auth0")
    monkeypatch.setenv(migration._DEFAULT_ISSUER_ENV, "https://tenant.auth0.test")
    monkeypatch.setenv(migration._DEFAULT_KIND_ENV, "human")
    monkeypatch.setattr(
        migration,
        "_PRINCIPAL_COLUMNS",
        (
            ("conversations", "owner_user_id", None),
            ("conversation_grants", "grantee_id", "grantee_type = 'user'"),
            ("conversation_user_state", "user_id", None),
        ),
    )
    monkeypatch.setattr(
        migration,
        "_PRINCIPAL_JSONB_PATHS",
        (
            ("persistence_outbox", "payload", ("user_id",)),
            ("conversation_parts", "extra_metadata", ("triggered_by_user_id",)),
        ),
    )
    available = {
        "conversations": {"id", "owner_user_id"},
        "conversation_grants": {"conversation_id", "grantee_type", "grantee_id"},
        "conversation_user_state": {"conversation_id", "user_id"},
        "persistence_outbox": {"id", "payload"},
        "conversation_parts": {"id", "extra_metadata"},
    }
    monkeypatch.setattr(migration, "_table_columns", lambda _bind: available)

    engine = sa.create_engine(_sync_url())
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TEMP TABLE conversations (id text PRIMARY KEY, owner_user_id text)"))
        connection.execute(
            sa.text("CREATE TEMP TABLE conversation_grants (conversation_id text, grantee_type text, grantee_id text)")
        )
        connection.execute(sa.text("CREATE TEMP TABLE conversation_user_state (conversation_id text, user_id text)"))
        connection.execute(sa.text("CREATE TEMP TABLE persistence_outbox (id text, payload jsonb)"))
        connection.execute(sa.text("CREATE TEMP TABLE conversation_parts (id text, extra_metadata jsonb)"))
        connection.execute(sa.text("INSERT INTO conversations VALUES ('conv-old', :user_id)"), {"user_id": legacy_id})
        connection.execute(
            sa.text("INSERT INTO conversation_grants VALUES ('conv-old', 'user', :user_id)"),
            {"user_id": legacy_id},
        )
        connection.execute(
            sa.text("INSERT INTO conversation_user_state VALUES ('conv-old', :user_id)"),
            {"user_id": legacy_id},
        )
        connection.execute(
            sa.text("INSERT INTO persistence_outbox VALUES ('outbox-old', CAST(:payload AS jsonb))"),
            {"payload": '{"user_id":"auth0|pre-upgrade-user","context":{"owner":"auth0|pre-upgrade-user"}}'},
        )
        connection.execute(
            sa.text("INSERT INTO conversation_parts VALUES ('part-old', CAST(:metadata AS jsonb))"),
            {"metadata": ('{"triggered_by_user_id":"auth0|pre-upgrade-user","message":"auth0|pre-upgrade-user"}')},
        )

        migration._migrate_principal_ids(connection)

        owner = connection.execute(sa.text("SELECT owner_user_id FROM conversations")).scalar_one()
        grant = connection.execute(sa.text("SELECT grantee_id FROM conversation_grants")).scalar_one()
        state = connection.execute(sa.text("SELECT user_id FROM conversation_user_state")).scalar_one()
        payload = connection.execute(sa.text("SELECT payload FROM persistence_outbox")).scalar_one()
        part_metadata = connection.execute(sa.text("SELECT extra_metadata FROM conversation_parts")).scalar_one()
        assert owner == grant == state == canonical_id
        assert payload["user_id"] == canonical_id
        assert payload["context"]["owner"] == legacy_id
        assert part_metadata["triggered_by_user_id"] == canonical_id
        assert part_metadata["message"] == legacy_id

        # The canonical principal can still satisfy both owner and explicit grant paths.
        assert connection.execute(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM conversations WHERE id = 'conv-old' AND owner_user_id = :user_id) "
                "OR EXISTS (SELECT 1 FROM conversation_grants WHERE conversation_id = 'conv-old' "
                "AND grantee_type = 'user' AND grantee_id = :user_id)"
            ),
            {"user_id": canonical_id},
        ).scalar_one()

        # Reruns are idempotent and no longer need legacy mapping configuration.
        monkeypatch.delenv(migration._DEFAULT_PROVIDER_ENV)
        monkeypatch.delenv(migration._DEFAULT_ISSUER_ENV)
        monkeypatch.delenv(migration._DEFAULT_KIND_ENV)
        migration._migrate_principal_ids(connection)

    engine.dispose()


def test_principal_cutover_rejects_unique_key_collision(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.reload(
        importlib.import_module("migrations.versions.0123_scheduled_wakeup_principal_identity")
    )
    legacy_id = "auth0|collision-user"
    canonical_id = PrincipalRef(
        provider="auth0",
        issuer="https://tenant.auth0.test",
        subject=legacy_id,
        kind="human",
    ).user_id
    monkeypatch.setenv(migration._DEFAULT_PROVIDER_ENV, "auth0")
    monkeypatch.setenv(migration._DEFAULT_ISSUER_ENV, "https://tenant.auth0.test")
    monkeypatch.setenv(migration._DEFAULT_KIND_ENV, "human")
    monkeypatch.setattr(migration, "_PRINCIPAL_COLUMNS", (("user_settings", "user_id", None),))
    monkeypatch.setattr(migration, "_PRINCIPAL_JSONB_PATHS", ())
    monkeypatch.setattr(migration, "_COLLISION_KEYS", (("user_settings", "user_id", (), None),))
    monkeypatch.setattr(migration, "_table_columns", lambda _bind: {"user_settings": {"user_id"}})

    engine = sa.create_engine(_sync_url())
    with engine.begin() as connection:
        connection.execute(sa.text("CREATE TEMP TABLE user_settings (user_id text PRIMARY KEY)"))
        connection.execute(
            sa.text("INSERT INTO user_settings VALUES (:legacy_id), (:canonical_id)"),
            {"legacy_id": legacy_id, "canonical_id": canonical_id},
        )

        with pytest.raises(RuntimeError, match="principal migration collision"):
            migration._migrate_principal_ids(connection)

    engine.dispose()


def test_scheduled_wakeup_migration_keeps_rolling_old_writer_compatible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration = importlib.reload(
        importlib.import_module("migrations.versions.0123_scheduled_wakeup_principal_identity")
    )
    engine = sa.create_engine(_sync_url())
    with engine.begin() as connection:
        connection.execute(
            sa.text("CREATE TEMP TABLE scheduled_wakeups (id text PRIMARY KEY, conversation_id text NOT NULL)")
        )
        monkeypatch.setattr(migration, "_table_columns", lambda _bind: {})
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

        migration.upgrade()
        connection.execute(
            sa.text("INSERT INTO scheduled_wakeups (id, conversation_id) VALUES ('old-writer', 'conv-old')")
        )
        row = connection.execute(
            sa.text("SELECT funding_policy, principal_snapshot FROM scheduled_wakeups WHERE id = 'old-writer'")
        ).one()

        assert row.funding_policy == "system"
        assert row.principal_snapshot is None

    engine.dispose()
