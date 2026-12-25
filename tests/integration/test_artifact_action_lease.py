"""An in-progress artifact action lease is read from the persisted claim timestamp."""

from datetime import datetime, timedelta, timezone
import uuid

import pytest

from agentflow_core.artifacts.action_specs import ArtifactToolActionConfig
from agentflow_core.artifacts.tool_action_execution import (
    ArtifactToolActionConflictError,
    ArtifactToolActionError,
    ArtifactToolActionOutcomeUnknownError,
    claim_artifact_tool_action,
)
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import ArtifactInstance, ArtifactModel, Conversation

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]

_CONTENT = {"value": 3}


async def _in_progress_artifact(executing_at: object):
    db = await get_database()
    suffix = uuid.uuid4().hex[:12]
    artifact_id, conversation_id, type_name = f"art_{suffix}", f"conv_{suffix}", f"lease_{suffix}"
    async with db.async_session_factory() as session:
        session.add(ArtifactModel(id=uuid.uuid4(), name=type_name, description="Lease fixture", label="Lease"))
        session.add(Conversation(id=conversation_id, origin_type="user_chat", title="Lease fixture"))
        await session.flush()
        session.add(
            ArtifactInstance(
                id=artifact_id,
                conversation_id=conversation_id,
                artifact_type=type_name,
                content=_CONTENT,
                state={"executing": True, "executing_at": executing_at},
            )
        )
        await session.commit()
    artifact = await ArtifactReadStore(db).get_artifact(artifact_id)
    assert artifact is not None
    config = ArtifactToolActionConfig(
        artifact_type=type_name,
        action_name="execute",
        tool_names=("lease_fixture_tool",),
        completed_state="completed",
        in_progress_state="executing",
        lease_timeout_seconds=900,
    )
    return db, artifact, config


@pytest.mark.parametrize(
    "executing_at",
    [None, "", "yesterday", "2026-01-01T00:00:00", 1767225600],
    ids=["missing", "empty", "malformed", "naive", "number"],
)
async def test_corrupt_lease_timestamp_raises_and_leaves_state_unchanged(executing_at: object) -> None:
    db, artifact, config = await _in_progress_artifact(executing_at)

    with pytest.raises(ArtifactToolActionError, match="executing_at") as raised:
        await claim_artifact_tool_action(artifact, config=config, expected_content=_CONTENT)

    assert type(raised.value) is ArtifactToolActionError
    persisted = await ArtifactReadStore(db).get_artifact(artifact.id)
    assert persisted is not None
    assert persisted.state == {"executing": True, "executing_at": executing_at}


async def test_expired_lease_moves_to_outcome_unknown() -> None:
    expired = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    db, artifact, config = await _in_progress_artifact(expired)

    with pytest.raises(ArtifactToolActionOutcomeUnknownError):
        await claim_artifact_tool_action(artifact, config=config, expected_content=_CONTENT)

    persisted = await ArtifactReadStore(db).get_artifact(artifact.id)
    assert persisted is not None
    assert persisted.state["executing"] is False
    assert persisted.state["execute_outcome_unknown"] is True


async def test_live_lease_conflicts() -> None:
    db, artifact, config = await _in_progress_artifact(datetime.now(timezone.utc).isoformat())

    with pytest.raises(ArtifactToolActionConflictError, match="already in progress"):
        await claim_artifact_tool_action(artifact, config=config, expected_content=_CONTENT)

    persisted = await ArtifactReadStore(db).get_artifact(artifact.id)
    assert persisted is not None
    assert persisted.state["executing"] is True
