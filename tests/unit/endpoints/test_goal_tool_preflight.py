"""Goal-mode tool visibility at the agent-chat preflight boundary."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from app.endpoints import execution as execution_module
from app.endpoints.execution import _resolve_and_validate_tools, _resolve_selected_tools_for_request
from app.endpoints.shared import BaseAgentRequest
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.execution.runtime_context import RuntimeContext
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

GOAL_TOOL = "checkpoint_goal"
REGULAR_TOOL = "search_web"

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _GoalAwareToolCatalog:
    """Small catalog that mirrors Agent goal-mode runtime filtering."""

    def __init__(self) -> None:
        self.seen_goal_modes: list[bool] = []

    async def bind_runtime_artifact_types(self, request_context: RuntimeContext) -> frozenset[str]:
        return frozenset()

    def resolve_selected_tool_names(
        self,
        selected_tools: list[str] | None,
        *,
        request_context: RuntimeContext | None = None,
    ) -> set[str]:
        self.seen_goal_modes.append(bool(request_context and request_context.goal_mode_active))
        visible = {REGULAR_TOOL}
        if request_context is not None and request_context.goal_mode_active:
            visible.add(GOAL_TOOL)
        if selected_tools is None:
            return visible
        unknown = set(selected_tools) - {REGULAR_TOOL, GOAL_TOOL}
        if unknown:
            raise ValueError(f"unknown tools: {sorted(unknown)}")
        return set(selected_tools) & visible


def _machine_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("machine|workflow", kind="service"),
        tenant_name="test",
        principal_type="machine",
    )


def _request_for(field: str) -> BaseAgentRequest:
    values: dict[str, Any] = {"message": "continue the goal", "message_id": "message-1"}
    if field == "selected_tools":
        values["selected_tools"] = [GOAL_TOOL]
    elif field == "tool_choice":
        values["tool_choice"] = {"type": "function", "function": {"name": GOAL_TOOL}}
    elif field == "tool_approval_policies":
        values["tool_approval_policies"] = {"always": {"tool_names": [GOAL_TOOL]}}
    else:  # pragma: no cover - protects the test helper contract
        raise AssertionError(field)
    return BaseAgentRequest(**values)


@pytest.mark.parametrize("field", ["selected_tools", "tool_choice", "tool_approval_policies"])
def test_goal_tool_preflight_accepts_every_selection_surface_for_active_goal(field: str) -> None:
    request = _request_for(field)
    request_context = RuntimeContext(memory_enabled=True, goal_mode_active=True)
    if field == "selected_tools":
        assert _resolve_selected_tools_for_request(
            _GoalAwareToolCatalog(),
            request,
            request_context=request_context,
        ) == {GOAL_TOOL}
    result = _resolve_and_validate_tools(
        _GoalAwareToolCatalog(),
        request,
        _machine_user(),
        request_context=request_context,
    )

    if field == "tool_approval_policies":
        assert result == {"always": [GOAL_TOOL]}
    else:
        assert result is None


def test_selected_goal_tool_is_filtered_without_active_goal() -> None:
    resolved = _resolve_selected_tools_for_request(
        _GoalAwareToolCatalog(),
        _request_for("selected_tools"),
        request_context=RuntimeContext(memory_enabled=True, goal_mode_active=False),
    )

    assert resolved == set()


def test_origin_winner_and_race_loser_both_require_turn_serialization() -> None:
    request = BaseAgentRequest(message="continue", message_id="message-1")

    assert execution_module._request_needs_conversation_turn_serialization(
        request,
        is_new_conversation=True,
        origin_id="workflow:node:1",
    )
    assert execution_module._request_needs_conversation_turn_serialization(
        request,
        is_new_conversation=False,
        origin_id="workflow:node:1",
    )
    assert not execution_module._request_needs_conversation_turn_serialization(
        request,
        is_new_conversation=True,
        origin_id=None,
    )


@pytest.mark.parametrize(
    ("field", "status_code"),
    [("tool_choice", 422), ("tool_approval_policies", 400)],
)
def test_goal_tool_preflight_rejects_forcing_surfaces_without_active_goal(
    field: str,
    status_code: int,
) -> None:
    with pytest.raises(HTTPException) as exc_info:
        _resolve_and_validate_tools(
            _GoalAwareToolCatalog(),
            _request_for(field),
            _machine_user(),
            request_context=RuntimeContext(memory_enabled=True, goal_mode_active=False),
        )

    assert exc_info.value.status_code == status_code
    assert GOAL_TOOL in str(exc_info.value.detail)


@pytest.mark.asyncio
async def test_fresh_origin_forced_goal_failure_precedes_conversation_or_assignment_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    find_origin = AsyncMock(return_value=None)
    get_or_create = AsyncMock()
    sync_grants = AsyncMock()
    sync_refs = AsyncMock()
    monkeypatch.setattr(execution_module.ConversationService, "find_conversation_by_origin", find_origin)
    monkeypatch.setattr(execution_module.ConversationService, "get_or_create_conversation_by_origin", get_or_create)
    monkeypatch.setattr(execution_module.ConversationService, "sync_managed_access_grants", sync_grants)
    monkeypatch.setattr(execution_module.ConversationService, "sync_context_refs", sync_refs)

    async def fresh_origin_preflight() -> None:
        _resolve_and_validate_tools(
            _GoalAwareToolCatalog(),
            _request_for("tool_choice"),
            _machine_user(),
            request_context=RuntimeContext(memory_enabled=True, goal_mode_active=False),
        )

    with pytest.raises(HTTPException, match=GOAL_TOOL):
        await execution_module._resolve_origin_conversation_before_sync(
            current_user=_machine_user(),
            owner_user_id=_machine_user().user_id,
            agent_id="MainAgent",
            title="New Conversation",
            metadata={},
            origin_type="workflow_chat",
            origin_id="workflow:node:1",
            origin_metadata={"surface": "workflow"},
            access_grants=[],
            context_refs=[],
            before_origin_create=fresh_origin_preflight,
        )

    find_origin.assert_awaited_once()
    get_or_create.assert_not_awaited()
    sync_grants.assert_not_awaited()
    sync_refs.assert_not_awaited()


@pytest.mark.asyncio
async def test_origin_create_race_reloads_goal_visibility_before_staged_sync(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = SimpleNamespace(
        id="conv-race",
        agent_id="MainAgent",
        metadata={"active_goal_id": "goal-1", "active_goal_status": "active"},
    )
    monkeypatch.setattr(
        execution_module.ConversationService,
        "find_conversation_by_origin",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_or_create_conversation_by_origin",
        AsyncMock(return_value=(existing, False)),
    )
    monkeypatch.setattr(execution_module, "require_conversation_access", AsyncMock(return_value=None))
    sync_order: list[str] = []
    sync_grants = AsyncMock(side_effect=lambda **_kwargs: sync_order.append("grants"))
    sync_refs = AsyncMock(side_effect=lambda **_kwargs: sync_order.append("refs"))
    monkeypatch.setattr(execution_module.ConversationService, "sync_managed_access_grants", sync_grants)
    monkeypatch.setattr(execution_module.ConversationService, "sync_context_refs", sync_refs)

    catalog = _GoalAwareToolCatalog()
    request = _request_for("selected_tools")
    state = execution_module._ToolPreflightState(memory_enabled=True)

    async def fresh_origin_preflight() -> None:
        await execution_module._prepare_tool_preflight(
            None,
            state=state,
            tool_catalog=catalog,
            request=request,
            current_user=_machine_user(),
            surface="chat",
        )

    resolve_result = await execution_module._resolve_origin_conversation_before_sync(
        current_user=_machine_user(),
        owner_user_id=_machine_user().user_id,
        agent_id="MainAgent",
        title="New Conversation",
        metadata={},
        origin_type="workflow_chat",
        origin_id="workflow:node:race",
        origin_metadata={"surface": "workflow"},
        access_grants=[],
        context_refs=[],
        before_origin_create=fresh_origin_preflight,
    )
    sync_pending = execution_module._stage_existing_origin_sync(resolve_result, state=state)

    assert sync_pending is True
    assert state.prepared_active_goal is None
    sync_grants.assert_not_awaited()
    sync_refs.assert_not_awaited()

    async def prepare_active_goal(*_args: Any, **_kwargs: Any):
        sync_order.append("goal_preflight")
        return execution_module._PreparedActiveGoal(
            snapshot=SimpleNamespace(goal=SimpleNamespace(id="goal-1", version=1)),
            duration_ms=1.0,
        )

    monkeypatch.setattr(execution_module, "_prepare_active_goal_review_target", prepare_active_goal)
    await execution_module._complete_tool_preflight_and_origin_sync(
        existing,
        state=state,
        tool_catalog=catalog,
        request=request,
        current_user=_machine_user(),
        surface="chat",
        origin_sync_pending=sync_pending,
        access_grants=[],
        context_refs=[],
        managed_access_grant_sources=frozenset({"conversation_access_visibility"}),
    )

    assert catalog.seen_goal_modes == [False, True]
    assert sync_order == ["goal_preflight", "grants", "refs"]
