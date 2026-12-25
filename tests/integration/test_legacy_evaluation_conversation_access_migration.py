from __future__ import annotations

import importlib
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import make_url

from agentflow_core.identity.principal import EVALUATION_SERVICE_IDENTITY

pytestmark = [pytest.mark.integration, pytest.mark.database]


def _insert_conversation(
    connection,
    *,
    conversation_id: str,
    owner_id: str | None,
    origin_id: str | None,
    origin_type: str = "experiment",
    scope_partition_key: str | None = None,
) -> None:
    connection.execute(
        sa.text(
            "INSERT INTO conversations "
            "(id, owner_user_id, origin_type, origin_id, scope_partition_key, created_at, updated_at) "
            "VALUES (:id, :owner, :origin_type, :origin_id, :partition, now(), now())"
        ),
        {
            "id": conversation_id,
            "owner": owner_id,
            "origin_type": origin_type,
            "origin_id": origin_id,
            "partition": scope_partition_key,
        },
    )


def _insert_grant(
    connection,
    *,
    grant_id: str,
    conversation_id: str,
    grantee_id: str,
    access_level: str,
    grant_source: str,
    granted_by_user_id: str | None = None,
) -> None:
    connection.execute(
        sa.text(
            "INSERT INTO conversation_grants "
            "(id, conversation_id, grantee_type, grantee_id, access_level, grant_source, granted_by_user_id) "
            "VALUES (:id, :conversation_id, 'user', :grantee_id, :access_level, :grant_source, :granted_by)"
        ),
        {
            "id": grant_id,
            "conversation_id": conversation_id,
            "grantee_id": grantee_id,
            "access_level": access_level,
            "grant_source": grant_source,
            "granted_by": granted_by_user_id,
        },
    )


def _migration_operations(connection, monkeypatch: pytest.MonkeyPatch):
    migration = importlib.import_module(
        "agentflow_core.migrations.versions.0322_repair_legacy_evaluation_conversation_access"
    )
    monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
    return migration


def _engine(database_url: str) -> sa.Engine:
    url = make_url(database_url).set(drivername="postgresql+psycopg")
    return sa.create_engine(url)


async def test_upgrade_repairs_legacy_evaluation_access_and_is_idempotent(
    owned_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_owner_id = EVALUATION_SERVICE_IDENTITY.user_id
    engine = _engine(owned_database_url)
    ids = {name: f"migration-{name}-{uuid4()}" for name in ("run", "persona", "null", "service", "chat", "other")}
    eval_run_id, eval_question_id = f"evaluation-run-{uuid4()}", f"evaluation-question-{uuid4()}"
    try:
        with engine.begin() as connection:
            _insert_conversation(
                connection, conversation_id=ids["run"], owner_id="conversation-owner", origin_id="candidate-run"
            )
            _insert_conversation(
                connection,
                conversation_id=ids["persona"],
                owner_id="persona-owner",
                origin_id="judge-attempt",
                scope_partition_key=f"persona-{uuid4()}",
            )
            _insert_conversation(connection, conversation_id=ids["null"], owner_id=None, origin_id="legacy-one-off")
            _insert_conversation(
                connection, conversation_id=ids["service"], owner_id=service_owner_id, origin_id="new-run"
            )
            _insert_conversation(
                connection,
                conversation_id=ids["chat"],
                owner_id="chat-owner",
                origin_id="ordinary-chat",
                origin_type="user_chat",
            )
            _insert_conversation(
                connection,
                conversation_id=ids["other"],
                owner_id="other-owner",
                origin_id=None,
                origin_type="agent_lab",
            )
            _insert_grant(
                connection,
                grant_id=f"owner-{ids['run']}",
                conversation_id=ids["run"],
                grantee_id="conversation-owner",
                access_level="owner",
                grant_source="owner",
            )
            _insert_grant(
                connection,
                grant_id=f"share-{ids['run']}",
                conversation_id=ids["run"],
                grantee_id="share-user",
                access_level="viewer",
                grant_source="direct_share",
            )
            _insert_grant(
                connection,
                grant_id=f"stale-service-{ids['run']}",
                conversation_id=ids["run"],
                grantee_id=service_owner_id,
                access_level="viewer",
                grant_source="direct_share",
            )
            _insert_grant(
                connection,
                grant_id=f"owner-{ids['persona']}",
                conversation_id=ids["persona"],
                grantee_id="persona-owner",
                access_level="owner",
                grant_source="owner",
            )
            _insert_grant(
                connection,
                grant_id=f"orphan-owner-{ids['null']}",
                conversation_id=ids["null"],
                grantee_id="orphaned-owner",
                access_level="owner",
                grant_source="owner",
            )
            _insert_grant(
                connection,
                grant_id=f"owner-{ids['chat']}",
                conversation_id=ids["chat"],
                grantee_id="chat-owner",
                access_level="owner",
                grant_source="owner",
            )
            _insert_grant(
                connection,
                grant_id=f"owner-{ids['service']}",
                conversation_id=ids["service"],
                grantee_id=service_owner_id,
                access_level="owner",
                grant_source="owner",
                granted_by_user_id=service_owner_id,
            )
            connection.execute(
                sa.text(
                    "INSERT INTO evaluation_runs "
                    "(id, owner_user_id, status, question_set_ids, created_at, updated_at, judge_model_id, "
                    "judge_reasoning) "
                    "VALUES (:id, 'evaluation-run-owner', 'completed', '[]'::jsonb, now(), now(), 'test/judge', "
                    '\'{"mode": "omitted"}\'::jsonb)'
                ),
                {"id": eval_run_id},
            )
            connection.execute(
                sa.text(
                    "INSERT INTO evaluation_questions (id, run_id, position, turns) "
                    'VALUES (:id, :run_id, 0, \'[{"question": "check", "expected_answer": "yes"}]\'::jsonb)'
                ),
                {"id": eval_question_id, "run_id": eval_run_id},
            )
            for suffix, conversation_id, model_id, candidate_position in (
                ("first", ids["run"], "test/model-a", 0),
                ("duplicate", ids["run"], "test/model-b", 1),
                ("ordinary", ids["chat"], "test/model-c", 2),
            ):
                connection.execute(
                    sa.text(
                        "INSERT INTO evaluation_candidate_attempts "
                        "(id, question_id, agent_id, model_id, candidate_position, attempt_number, conversation_id, "
                        "created_at, updated_at) "
                        "VALUES (:id, :question_id, :agent_id, :model_id, :candidate_position, 1, :conversation_id, "
                        "now(), now())"
                    ),
                    {
                        "id": f"candidate-{suffix}-{uuid4()}",
                        "question_id": eval_question_id,
                        "agent_id": f"agent-{suffix}",
                        "model_id": model_id,
                        "candidate_position": candidate_position,
                        "conversation_id": conversation_id,
                    },
                )

            migration = _migration_operations(connection, monkeypatch)
            migration.upgrade()
            migration.upgrade()

            owners = dict(
                connection.execute(
                    sa.text("SELECT id, owner_user_id FROM conversations WHERE id = ANY(:ids)"),
                    {"ids": list(ids.values())},
                ).all()
            )
            grants = connection.execute(
                sa.text(
                    "SELECT conversation_id, grantee_id, access_level, grant_source, granted_by_user_id "
                    "FROM conversation_grants WHERE conversation_id = ANY(:ids) AND revoked_at IS NULL"
                ),
                {"ids": list(ids.values())},
            ).all()
    finally:
        engine.dispose()

    assert owners == {
        ids["run"]: service_owner_id,
        ids["persona"]: service_owner_id,
        ids["null"]: service_owner_id,
        ids["service"]: service_owner_id,
        ids["chat"]: "chat-owner",
        ids["other"]: "other-owner",
    }
    assert sorted(grants) == sorted(
        [
            (ids["run"], "conversation-owner", "viewer", "conversation_access_share", service_owner_id),
            (ids["run"], "share-user", "viewer", "direct_share", None),
            (ids["run"], "evaluation-run-owner", "viewer", "conversation_access_share", "evaluation-run-owner"),
            (ids["run"], service_owner_id, "owner", "owner", service_owner_id),
            (ids["persona"], "persona-owner", "viewer", "conversation_access_share", service_owner_id),
            (ids["persona"], service_owner_id, "owner", "owner", service_owner_id),
            (ids["null"], "orphaned-owner", "viewer", "conversation_access_share", service_owner_id),
            (ids["null"], service_owner_id, "owner", "owner", service_owner_id),
            (ids["service"], service_owner_id, "owner", "owner", service_owner_id),
            (ids["chat"], "chat-owner", "owner", "owner", None),
        ]
    )


async def test_upgrade_rejects_service_owner_origin_collisions_before_writes(
    owned_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_owner_id = EVALUATION_SERVICE_IDENTITY.user_id
    engine = _engine(owned_database_url)
    legacy_id, service_id = f"legacy-{uuid4()}", f"service-{uuid4()}"
    try:
        with engine.begin() as connection:
            _insert_conversation(connection, conversation_id=legacy_id, owner_id="legacy-owner", origin_id="duplicate")
            _insert_conversation(
                connection, conversation_id=service_id, owner_id=service_owner_id, origin_id="duplicate"
            )
            _insert_grant(
                connection,
                grant_id=f"owner-{legacy_id}",
                conversation_id=legacy_id,
                grantee_id="legacy-owner",
                access_level="owner",
                grant_source="owner",
            )
            migration = _migration_operations(connection, monkeypatch)

            with pytest.raises(RuntimeError, match="would collide with the service owner's conversation uniqueness"):
                migration.upgrade()

            owners = dict(
                connection.execute(
                    sa.text("SELECT id, owner_user_id FROM conversations WHERE id = ANY(:ids)"),
                    {"ids": [legacy_id, service_id]},
                ).all()
            )
            legacy_grant = connection.execute(
                sa.text(
                    "SELECT access_level, grant_source FROM conversation_grants "
                    "WHERE conversation_id = :conversation_id"
                ),
                {"conversation_id": legacy_id},
            ).one()
    finally:
        engine.dispose()

    assert owners == {legacy_id: "legacy-owner", service_id: service_owner_id}
    assert legacy_grant == ("owner", "owner")
