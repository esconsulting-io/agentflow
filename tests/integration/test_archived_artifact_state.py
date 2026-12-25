"""Archived history can persist viewed state without enabling new artifacts."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from agentflow_core.artifacts import Artifact
from agentflow_core.artifacts.artifact_review_markers import artifact_review_marker_projection
from agentflow_core.artifacts.artifact_store import ArtifactStore
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.base import ArtifactData
from agentflow_core.database.connection import get_database

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.usefixtures("requires_database")
async def test_archived_history_updates_keep_creation_and_catalog_version_gates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = await get_database()
    assert db.engine is not None
    artifact_id = str(uuid.uuid4())
    conversation_id = str(uuid.uuid4())
    catalog_time = datetime(2026, 10, 11, tzinfo=timezone.utc)
    spec = Artifact(
        id=str(uuid.uuid4()),
        name="qa_archived_summary",
        label="QA summary",
        description="Archived history",
        icon="artifact",
        body="",
        default_status="",
        in_progress_status="",
        requires_review=True,
        review_resolves_on=("approved",),
        is_active=False,
        updated_at=catalog_time,
    )
    projection = artifact_review_marker_projection(spec)
    assert projection.projector is None  # Viewing archived history must not recreate review requests.
    # Session-local tables protect all ambient tenant contents, even on the CI database.
    previous_session_factory = db.async_session_factory
    async with db.engine.connect() as connection:
        try:
            await connection.execute(
                text(
                    "CREATE TEMP TABLE artifacts (name text PRIMARY KEY, archived_at timestamptz, "
                    "updated_at timestamptz NOT NULL)"
                )
            )
            await connection.execute(
                text(
                    "CREATE TEMP TABLE conversations (id text PRIMARY KEY, updated_at timestamp, "
                    "replay_version integer NOT NULL DEFAULT 0)"
                )
            )
            await connection.execute(
                text(
                    "CREATE TEMP TABLE artifact_instances (id varchar(36) PRIMARY KEY, conversation_id text NOT NULL, "
                    "artifact_type text NOT NULL, content jsonb NOT NULL, state jsonb NOT NULL DEFAULT '{}', "
                    "created_by_part_id text, updated_by_part_id text, created_at timestamptz NOT NULL DEFAULT now(), "
                    "updated_at timestamptz NOT NULL DEFAULT now(), draft_owner_call_id text, "
                    "draft_publisher_call_id text, draft_of_artifact_id varchar(36), draft_base_content_hash text)"
                )
            )
            await connection.execute(
                text("INSERT INTO artifacts VALUES (:name, :updated_at, :updated_at)"),
                {"name": spec.name, "updated_at": catalog_time},
            )
            await connection.execute(text("INSERT INTO conversations (id) VALUES (:id)"), {"id": conversation_id})
            await connection.execute(
                text(
                    "INSERT INTO artifact_instances (id, conversation_id, artifact_type, content) "
                    "VALUES (:id, :conversation_id, :type, CAST(:content AS jsonb))"
                ),
                {"id": artifact_id, "conversation_id": conversation_id, "type": spec.name, "content": '{"count":58}'},
            )
            await connection.commit()
            db.async_session_factory = async_sessionmaker(connection, expire_on_commit=False)
            updated = await ArtifactStore(db).update_artifact_state(
                artifact_id, {"viewed": True}, review_marker_projection=projection
            )
            assert updated is not None and updated.state == {"viewed": True}
            persisted = await ArtifactReadStore(db).get_artifact(artifact_id)
            assert persisted is not None and persisted.content == {"count": 58} and persisted.state == {"viewed": True}
            assert (
                await connection.scalar(
                    text("SELECT replay_version FROM conversations WHERE id = :id"), {"id": conversation_id}
                )
                == 1
            )
            await connection.commit()
            new_artifact = ArtifactData(
                id=str(uuid.uuid4()), conversation_id=conversation_id, artifact_type=spec.name, content={"count": 59}
            )
            with pytest.raises(RuntimeError, match="changed during artifact persistence"):
                await ArtifactStore(db).create_artifact(new_artifact, review_marker_projection=projection)
            assert await ArtifactReadStore(db).get_artifact(new_artifact.id) is None
            await connection.execute(
                text("UPDATE artifacts SET updated_at = :newer"), {"newer": catalog_time + timedelta(seconds=1)}
            )
            await connection.commit()
            with pytest.raises(RuntimeError, match="changed during artifact persistence"):
                await ArtifactStore(db).update_artifact_state(
                    artifact_id,
                    {"viewed": False},
                    review_marker_projection=replace(projection, catalog_updated_at=catalog_time),
                )
            persisted = await ArtifactReadStore(db).get_artifact(artifact_id)
            assert persisted is not None and persisted.state == {"viewed": True}
        finally:
            db.async_session_factory = previous_session_factory
            await connection.rollback()
            await connection.execute(
                text("DROP TABLE IF EXISTS pg_temp.artifact_instances, pg_temp.artifacts, pg_temp.conversations")
            )
            await connection.commit()
