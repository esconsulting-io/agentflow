from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core import tool
from agentflow_core.artifacts import tool_action_execution as action_execution
from agentflow_core.artifacts.action_specs import ArtifactToolActionConfig
from agentflow_core.database.base import ArtifactData
from agentflow_core.exceptions import ToolError
from agentflow_core.models.tool_data import ToolData
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
from agentflow_core.tools import artifact_actions


def _artifact(*, content: dict | None = None, state: dict | None = None) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id="art_review_1",
        conversation_id="conv_1",
        artifact_type="review_test",
        content=content or {"value": 3},
        state=state or {},
        created_at=now,
        updated_at=now,
    )


def _config(
    tool_name: str = "artifact_review_requires_approval",
    *,
    lease_timeout_seconds: int = 900,
) -> ArtifactToolActionConfig:
    return ArtifactToolActionConfig(
        artifact_type="review_test",
        action_name="execute",
        tool_names=(tool_name,),
        completed_state="completed",
        in_progress_state="executing",
        lease_timeout_seconds=lease_timeout_seconds,
    )


@tool(
    name="artifact_review_requires_approval",
    description="Approval-gated test tool.",
    require_approval=True,
)
async def _approval_gated_tool(value: int) -> dict[str, int]:
    return {"value": value + 1}


@tool(
    name="artifact_review_validation_error",
    description="Artifact review validation test tool.",
)
async def _validation_error_tool(value: int) -> dict[str, int]:
    raise ToolError(
        f"value {value} is invalid",
        tool_name="artifact_review_validation_error",
        error_type="VALIDATION_ERROR",
    )


async def test_artifact_review_executes_approval_gated_tool_without_second_prompt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = ScopeRef(provider="fabrikam", scope_type="account", scope_id="downtown")
    projection = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(selected_path=(owner,)),
        effective_kb_ids=frozenset({"kb-downtown"}),
        bound_kb_ids=frozenset({"kb-downtown"}),
        exact_projection=True,
        runtime=True,
    )
    captured_request_context = None
    build_tool_runtime_context = artifact_actions.build_tool_runtime_context

    def _capture_runtime_context(**kwargs):
        nonlocal captured_request_context
        captured_request_context = kwargs["request_context"]
        return build_tool_runtime_context(**kwargs)

    monkeypatch.setattr(artifact_actions, "get_artifact_tool_action_config", lambda *_args: _config())
    monkeypatch.setattr(artifact_actions, "get_knowledge_base_scope", lambda: projection)
    monkeypatch.setattr(artifact_actions, "build_tool_runtime_context", _capture_runtime_context)
    monkeypatch.setattr(
        artifact_actions.ToolService,
        "get_tool_by_name",
        AsyncMock(
            return_value=ToolData(
                is_public=True,
                id="tool-1",
                name="artifact_review_requires_approval",
                description="Approval-gated test tool.",
                function_code=None,
                source="system",
            )
        ),
    )
    monkeypatch.setattr(
        artifact_actions,
        "renew_artifact_tool_action_lease",
        AsyncMock(side_effect=lambda artifact, **_kwargs: artifact),
    )
    monkeypatch.setattr(
        artifact_actions,
        "load_run_memory_capabilities",
        AsyncMock(return_value={"memory_enabled": True, "chat_search_enabled": True}),
    )

    assert _approval_gated_tool.get().requires_approval() is True
    result = await artifact_actions.execute_artifact_tool(
        artifact=_artifact(),
        action_name="execute",
        tool_name="artifact_review_requires_approval",
        arguments={"value": 3},
        tenant_id="tenant-a",
        user_id="auth0|reviewer",
    )

    assert result == {"value": 4}
    assert captured_request_context is not None
    assert captured_request_context.knowledge_base_scope is projection


async def test_artifact_review_closes_tool_stream_before_return(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stream_closed = False

    class ClosingTool:
        name = "artifact_review_requires_approval"
        auth = None
        supports_async = True
        timeout = 60
        icon = None
        label = "Closing tool"
        description = "Tool stream cleanup test."
        inferred_content_type = None
        timeline_source = None

        def with_catalog_id(self, _tool_id):
            return self

        @staticmethod
        def validate_parameters(arguments: dict) -> dict:
            return arguments

        @staticmethod
        async def run(*, runtime, **_kwargs):
            nonlocal stream_closed
            try:
                yield SimpleNamespace(
                    type=artifact_actions.EventType.END,
                    call_id=runtime.execution.call_id,
                    content={"result": {"value": 4}},
                )
            finally:
                stream_closed = True

    monkeypatch.setattr(artifact_actions, "get_artifact_tool_action_config", lambda *_args: _config())
    monkeypatch.setattr(
        artifact_actions.ToolService,
        "get_tool_by_name",
        AsyncMock(
            return_value=ToolData(
                is_public=True,
                id="tool-1",
                name="artifact_review_requires_approval",
                description="Approval-gated test tool.",
                function_code=None,
                source="system",
            )
        ),
    )
    monkeypatch.setattr(artifact_actions.tool_registry, "get_tool", lambda _name: ClosingTool())
    monkeypatch.setattr(artifact_actions, "require_tool_runtime_policy", lambda **_kwargs: None)
    monkeypatch.setattr(
        artifact_actions,
        "renew_artifact_tool_action_lease",
        AsyncMock(side_effect=lambda artifact, **_kwargs: artifact),
    )
    monkeypatch.setattr(
        artifact_actions,
        "load_run_memory_capabilities",
        AsyncMock(return_value={"memory_enabled": True, "chat_search_enabled": True}),
    )

    result = await artifact_actions.execute_artifact_tool(
        artifact=_artifact(),
        action_name="execute",
        tool_name="artifact_review_requires_approval",
        arguments={"value": 3},
        tenant_id="tenant-a",
        user_id="auth0|reviewer",
    )

    assert result == {"value": 4}
    assert stream_closed is True


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("failed", "non-object error event"),
        ({"error_type": "ToolError"}, "invalid error event contract"),
        (
            {"error_message": " failed ", "error_type": "ToolError"},
            "invalid error event contract",
        ),
    ],
)
async def test_artifact_review_rejects_malformed_error_events(
    monkeypatch: pytest.MonkeyPatch,
    content,
    message: str,
) -> None:
    class MalformedErrorTool:
        name = "artifact_review_requires_approval"
        auth = None
        supports_async = True
        timeout = 60
        icon = None
        label = "Malformed error tool"
        description = "Malformed error event test."
        inferred_content_type = None
        timeline_source = None

        def with_catalog_id(self, _tool_id):
            return self

        @staticmethod
        def validate_parameters(arguments: dict) -> dict:
            return arguments

        @staticmethod
        async def run(*, runtime, **_kwargs):
            yield SimpleNamespace(
                type=artifact_actions.EventType.ERROR,
                call_id=runtime.execution.call_id,
                content=content,
            )

    monkeypatch.setattr(artifact_actions, "get_artifact_tool_action_config", lambda *_args: _config())
    monkeypatch.setattr(
        artifact_actions.ToolService,
        "get_tool_by_name",
        AsyncMock(
            return_value=ToolData(
                is_public=True,
                id="tool-1",
                name="artifact_review_requires_approval",
                description="Malformed error event test.",
                function_code=None,
                source="system",
            )
        ),
    )
    monkeypatch.setattr(artifact_actions.tool_registry, "get_tool", lambda _name: MalformedErrorTool())
    monkeypatch.setattr(artifact_actions, "require_tool_runtime_policy", lambda **_kwargs: None)
    monkeypatch.setattr(
        artifact_actions,
        "renew_artifact_tool_action_lease",
        AsyncMock(side_effect=lambda artifact, **_kwargs: artifact),
    )
    monkeypatch.setattr(
        artifact_actions,
        "load_run_memory_capabilities",
        AsyncMock(return_value={"memory_enabled": True, "chat_search_enabled": True}),
    )

    with pytest.raises(action_execution.ArtifactToolExecutionError, match=message) as exc_info:
        await artifact_actions.execute_artifact_tool(
            artifact=_artifact(),
            action_name="execute",
            tool_name="artifact_review_requires_approval",
            arguments={"value": 3},
            tenant_id="tenant-a",
            user_id="auth0|reviewer",
        )

    assert exc_info.value.error_type == "INVALID_RESULT"


async def test_artifact_review_preserves_tool_error_type(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        artifact_actions,
        "get_artifact_tool_action_config",
        lambda *_args: _config("artifact_review_validation_error"),
    )
    monkeypatch.setattr(
        artifact_actions.ToolService,
        "get_tool_by_name",
        AsyncMock(
            return_value=ToolData(
                is_public=True,
                id="tool-2",
                name="artifact_review_validation_error",
                description="Artifact review validation test tool.",
                function_code=None,
                source="system",
            )
        ),
    )
    monkeypatch.setattr(
        artifact_actions,
        "renew_artifact_tool_action_lease",
        AsyncMock(side_effect=lambda artifact, **_kwargs: artifact),
    )
    monkeypatch.setattr(
        artifact_actions,
        "load_run_memory_capabilities",
        AsyncMock(return_value={"memory_enabled": True, "chat_search_enabled": True}),
    )

    with pytest.raises(action_execution.ArtifactToolExecutionError, match="value 3 is invalid") as exc_info:
        await artifact_actions.execute_artifact_tool(
            artifact=_artifact(),
            action_name="execute",
            tool_name="artifact_review_validation_error",
            arguments={"value": 3},
            tenant_id="tenant-a",
            user_id="auth0|reviewer",
        )

    assert exc_info.value.error_type == "VALIDATION_ERROR"


async def test_artifact_review_requires_declared_tool_attachment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(artifact_actions, "get_artifact_tool_action_config", lambda *_args: None)

    with pytest.raises(action_execution.ArtifactToolActionConfigurationError, match="not declared"):
        await artifact_actions.execute_artifact_tool(
            artifact=_artifact(),
            action_name="execute",
            tool_name="artifact_review_requires_approval",
            arguments={"value": 3},
            tenant_id="tenant-a",
            user_id="auth0|reviewer",
        )


async def test_artifact_review_respects_tenant_global_tool_deactivation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(artifact_actions, "get_artifact_tool_action_config", lambda *_args: _config())
    monkeypatch.setattr(
        artifact_actions.ToolService,
        "get_tool_by_name",
        AsyncMock(return_value=None),
    )

    with pytest.raises(action_execution.ArtifactToolUnavailableError, match="not active"):
        await artifact_actions.execute_artifact_tool(
            artifact=_artifact(),
            action_name="execute",
            tool_name="artifact_review_requires_approval",
            arguments={"value": 3},
            tenant_id="tenant-a",
            user_id="auth0|reviewer",
        )


async def test_artifact_review_rejects_lease_shorter_than_tool_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        artifact_actions,
        "get_artifact_tool_action_config",
        lambda *_args: _config(lease_timeout_seconds=300),
    )
    monkeypatch.setattr(
        artifact_actions.ToolService,
        "get_tool_by_name",
        AsyncMock(
            return_value=ToolData(
                is_public=True,
                id="tool-1",
                name="artifact_review_requires_approval",
                description="Approval-gated test tool.",
                function_code=None,
                source="system",
            )
        ),
    )

    with pytest.raises(action_execution.ArtifactToolActionConfigurationError, match="lease_timeout_seconds"):
        await artifact_actions.execute_artifact_tool(
            artifact=_artifact(),
            action_name="execute",
            tool_name="artifact_review_requires_approval",
            arguments={"value": 3},
            tenant_id="tenant-a",
            user_id="auth0|reviewer",
        )


async def test_claim_binds_action_to_exact_reviewed_content(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = _artifact(content={"value": 4})
    monkeypatch.setattr(
        action_execution.ArtifactWriter,
        "update_artifact_state_if_matches",
        AsyncMock(return_value=(artifact, {}, False)),
    )

    with pytest.raises(action_execution.ArtifactToolActionContentChangedError):
        await action_execution.claim_artifact_tool_action(
            _artifact(content={"value": 3}),
            config=_config(),
            expected_content={"value": 3},
        )


async def test_claim_rejects_python_equal_but_json_distinct_content() -> None:
    artifact = _artifact(content={"value": True})

    with pytest.raises(action_execution.ArtifactToolActionContentChangedError):
        await action_execution.claim_artifact_tool_action(
            artifact,
            config=_config(),
            expected_content={"value": 1},
        )


async def test_completed_replay_still_requires_the_reviewed_snapshot() -> None:
    artifact = _artifact(content={"value": 3}, state={"completed": True})

    with pytest.raises(action_execution.ArtifactToolActionContentChangedError):
        await action_execution.claim_artifact_tool_action(
            artifact,
            config=_config(),
            expected_content={"value": 4},
        )


async def test_claim_canonicalizes_nonterminal_lifecycle_state(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = _artifact(
        state={
            "completed": False,
            "executing": False,
            "execute_outcome_unknown": False,
            "execute_failed_at": "2026-07-01T00:00:00+00:00",
        }
    )
    claimed = _artifact(
        state={
            "completed": None,
            "executing": True,
            "execute_outcome_unknown": None,
            "execute_failed_at": None,
        }
    )
    update = AsyncMock(return_value=(claimed, artifact.state, True))
    monkeypatch.setattr(action_execution.ArtifactWriter, "update_artifact_state_if_matches", update)

    result = await action_execution.claim_artifact_tool_action(
        artifact,
        config=_config(),
        expected_content=artifact.content,
    )

    assert result.artifact is claimed
    claim_state = update.await_args.args[1]
    assert claim_state["completed"] is None
    assert claim_state["executing"] is True
    assert claim_state["execute_outcome_unknown"] is None
    assert claim_state["execute_failed_at"] is None
    assert claim_state["discarded"] is None


async def test_completion_rejects_domain_overwrite_of_managed_state() -> None:
    with pytest.raises(action_execution.ArtifactToolActionConfigurationError, match="framework-managed"):
        await action_execution.complete_artifact_tool_action(
            "art_review_1",
            config=_config(),
            expected_content={"value": 3},
            tool_name="artifact_review_requires_approval",
            result_state={"completed": False},
        )


async def test_completion_returns_exact_recorded_action_events(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = _artifact(state={"completed": True, "executing": False})
    event = {"part_id": "ctx_action_art_review_1_completed"}
    review_marker = SimpleNamespace(id="cm_review_1", state="resolved")
    update = AsyncMock(return_value=(artifact, {"executing": True}, True, [event], review_marker))
    monkeypatch.setattr(
        action_execution.ArtifactWriter,
        "update_artifact_state_and_record_action_events_if_matches_with_events",
        update,
    )

    completion = await action_execution.complete_artifact_tool_action(
        artifact.id,
        config=_config(),
        expected_content=artifact.content,
        tool_name="artifact_review_requires_approval",
        result_state={"domain_result": "ok"},
    )

    assert completion.artifact is artifact
    assert completion.action_events == (event,)
    assert completion.resolved_review_marker_id == "cm_review_1"


async def test_unknown_outcome_does_not_overwrite_completed_state(monkeypatch: pytest.MonkeyPatch) -> None:
    completed = _artifact(state={"completed": True, "executing": False})
    update = AsyncMock(return_value=(completed, completed.state, False))
    monkeypatch.setattr(action_execution.ArtifactWriter, "update_artifact_state_if_matches", update)

    await action_execution.mark_artifact_tool_action_outcome_unknown(
        completed.id,
        config=_config(),
        tool_name="artifact_review_requires_approval",
        expected_content=completed.content,
    )

    update.assert_awaited_once()
    assert update.await_args.args[1]["execute_outcome_unknown"] is True
    assert update.await_args.args[2] == {
        "completed": None,
        "executing": True,
        "execute_outcome_unknown": None,
        "discarded": None,
    }


async def test_unknown_outcome_persists_exact_domain_result_without_managed_overwrite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unknown = _artifact(state={"completed": None, "executing": False, "execute_outcome_unknown": True})
    update = AsyncMock(return_value=(unknown, {"executing": True}, True))
    monkeypatch.setattr(action_execution.ArtifactWriter, "update_artifact_state_if_matches", update)

    result = await action_execution.mark_artifact_tool_action_outcome_unknown(
        unknown.id,
        config=_config(),
        tool_name="artifact_review_requires_approval",
        expected_content=unknown.content,
        result_state={"domain_result": {"status": "unknown"}},
    )

    assert result is unknown
    assert update.await_args.args[1]["domain_result"] == {"status": "unknown"}

    with pytest.raises(action_execution.ArtifactToolActionConfigurationError, match="framework-managed"):
        await action_execution.mark_artifact_tool_action_outcome_unknown(
            unknown.id,
            config=_config(),
            tool_name="artifact_review_requires_approval",
            expected_content=unknown.content,
            result_state={"completed": False},
        )


async def test_prewrite_failure_release_is_snapshot_and_claim_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    released = _artifact(state={"completed": None, "executing": False})
    update = AsyncMock(return_value=(released, {"executing": True}, True))
    monkeypatch.setattr(action_execution.ArtifactWriter, "update_artifact_state_if_matches", update)

    await action_execution.release_artifact_tool_action_claim(
        released.id,
        config=_config(),
        expected_content=released.content,
    )

    assert update.await_args.args[2] == {
        "completed": None,
        "executing": True,
        "execute_outcome_unknown": None,
    }
    assert update.await_args.kwargs["expected_content"] == released.content


async def test_stale_claim_becomes_unknown_instead_of_retrying(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact = _artifact(
        state={
            "executing": True,
            "executing_at": "2026-01-01T00:00:00+00:00",
        }
    )
    update = AsyncMock(return_value=(artifact, artifact.state, True))
    monkeypatch.setattr(action_execution.ArtifactWriter, "update_artifact_state_if_matches", update)

    with pytest.raises(action_execution.ArtifactToolActionOutcomeUnknownError):
        await action_execution.claim_artifact_tool_action(
            artifact,
            config=_config(),
            expected_content=artifact.content,
        )

    assert update.await_args.args[1]["execute_outcome_unknown"] is True


async def test_stale_claim_race_returns_concurrent_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    stale = _artifact(
        state={
            "executing": True,
            "executing_at": "2026-01-01T00:00:00+00:00",
        }
    )
    completed = _artifact(state={"completed": True, "executing": False})
    monkeypatch.setattr(
        action_execution.ArtifactWriter,
        "update_artifact_state_if_matches",
        AsyncMock(return_value=(completed, completed.state, False)),
    )

    claim = await action_execution.claim_artifact_tool_action(
        stale,
        config=_config(),
        expected_content=stale.content,
    )

    assert claim.artifact is completed
    assert claim.already_completed is True
