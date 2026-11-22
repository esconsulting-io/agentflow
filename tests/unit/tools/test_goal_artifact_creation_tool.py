from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.exceptions import ToolError
from framework.execution.runtime_context import RuntimeContext
from framework.goals.models import GoalRunData, GoalSnapshot
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.runtime_resources import bind_runtime_artifact_types_fixture
from tools.goals import artifact_creation
from tools.goals.artifact_creation import create_artifact_for_review

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_RUNTIME = build_tool_runtime_context(
    call_id="call_1",
    conversation_id="conv_1",
    agent_id="agent_1",
    request_context=RuntimeContext(memory_enabled=True, artifacts=["artifact_catalog_1"], goal_mode_active=True),
)
_EMPTY_ARTIFACT_RUNTIME = build_tool_runtime_context(
    call_id="call_2",
    conversation_id="conv_1",
    agent_id="agent_1",
    request_context=RuntimeContext(memory_enabled=True, artifacts=[], goal_mode_active=True),
)


def _snapshot(status: str = "in_progress") -> GoalSnapshot:
    now = datetime(2026, 8, 3, 12, 0, 0)
    return GoalSnapshot(
        goal=GoalRunData(
            id="goal_1",
            conversation_id="conv_1",
            objective="Prepare a renewal draft",
            status=status,
            version=1,
            created_at=now,
            updated_at=now,
        )
    )


async def test_create_artifact_for_review_persists_validated_assigned_artifact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = object()
    content = {"to": "dana@example.com", "subject": "Renewal", "body": "Can we meet tomorrow?"}
    create_artifact = AsyncMock(return_value=SimpleNamespace(id="art_1", artifact_type="draft_email"))
    list_artifacts = AsyncMock(return_value=[SimpleNamespace(name="draft_email", requires_review=True)])
    monkeypatch.setattr(artifact_creation.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(artifact_creation, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(artifact_creation, "list_artifacts", list_artifacts)
    monkeypatch.setattr(artifact_creation.ArtifactService, "create_artifact_with_context", create_artifact)
    bind_runtime_artifact_types_fixture(frozenset({"draft_email"}))

    result = await create_artifact_for_review(
        artifact_type="draft_email",
        content=content,
        runtime=_RUNTIME,
    )

    list_artifacts.assert_awaited_once_with(
        db=database,
        agent_id="agent_1",
        scope=["artifact_catalog_1"],
    )
    create_artifact.assert_awaited_once_with(
        conversation_id="conv_1",
        artifact_type="draft_email",
        content=content,
        created_by_part_id="msg_asst_call_1",
    )
    assert result == {"artifact_ids": ["art_1"], "artifact_type": "draft_email"}


@pytest.mark.parametrize(
    ("catalog", "message"),
    [
        ([], "is not assigned to this agent"),
        ([SimpleNamespace(name="report", requires_review=False)], "does not require user review"),
    ],
)
async def test_create_artifact_for_review_rejects_outside_review_catalog(
    monkeypatch: pytest.MonkeyPatch,
    catalog: list[SimpleNamespace],
    message: str,
) -> None:
    create_artifact = AsyncMock()
    monkeypatch.setattr(artifact_creation.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(artifact_creation, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(artifact_creation, "list_artifacts", AsyncMock(return_value=catalog))
    monkeypatch.setattr(artifact_creation.ArtifactService, "create_artifact_with_context", create_artifact)
    bind_runtime_artifact_types_fixture(frozenset(artifact.name for artifact in catalog))

    with pytest.raises(ToolError, match=message):
        await create_artifact_for_review(
            artifact_type="report",
            content={"title": "Renewal"},
            runtime=_RUNTIME,
        )

    create_artifact.assert_not_awaited()


async def test_create_artifact_for_review_rejects_type_denied_by_empty_runtime_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_artifact = AsyncMock()

    async def _list_artifacts(*, db, agent_id, scope=None):
        assert agent_id == "agent_1"
        assert scope == []
        return []

    monkeypatch.setattr(artifact_creation.GoalService, "get_active_goal", AsyncMock(return_value=_snapshot()))
    monkeypatch.setattr(artifact_creation, "get_database", AsyncMock(return_value=object()))
    monkeypatch.setattr(artifact_creation, "list_artifacts", _list_artifacts)
    monkeypatch.setattr(artifact_creation.ArtifactService, "create_artifact_with_context", create_artifact)
    bind_runtime_artifact_types_fixture(frozenset())

    with pytest.raises(ToolError, match="is not assigned to this agent"):
        await create_artifact_for_review(
            artifact_type="draft_email",
            content={"subject": "Renewal"},
            runtime=_EMPTY_ARTIFACT_RUNTIME,
        )

    create_artifact.assert_not_awaited()


@pytest.mark.parametrize(
    ("snapshot", "message"),
    [
        (None, "requires an active goal"),
        (_snapshot("paused"), "active goal is 'paused'"),
    ],
)
async def test_create_artifact_for_review_rejects_without_open_goal(
    monkeypatch: pytest.MonkeyPatch,
    snapshot: GoalSnapshot | None,
    message: str,
) -> None:
    list_artifacts = AsyncMock()
    create_artifact = AsyncMock()
    monkeypatch.setattr(artifact_creation.GoalService, "get_active_goal", AsyncMock(return_value=snapshot))
    monkeypatch.setattr(artifact_creation, "list_artifacts", list_artifacts)
    monkeypatch.setattr(artifact_creation.ArtifactService, "create_artifact_with_context", create_artifact)

    with pytest.raises(ToolError, match=message):
        await create_artifact_for_review(
            artifact_type="draft_email",
            content={"subject": "Renewal"},
            runtime=_RUNTIME,
        )

    list_artifacts.assert_not_awaited()
    create_artifact.assert_not_awaited()


def test_create_artifact_for_review_is_goal_mode_only() -> None:
    registered = create_artifact_for_review.get()

    assert registered.name == "create_artifact_for_review"
    assert registered.requires_approval() is False
    assert registered.runtime_visibility == "goal_mode"
