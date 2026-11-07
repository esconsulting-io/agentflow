from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.endpoints import management, subagents
from app.endpoints.shared import AgentConfigUpdate
from framework.llm.model_registry import ReasoningNotSupportedError

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _SessionContext:
    def __init__(self, session: object) -> None:
        self.session = session

    async def __aenter__(self) -> object:
        return self.session

    async def __aexit__(self, *_exc_info: object) -> None:
        return None


@pytest.mark.asyncio
async def test_agent_config_update_preserves_typed_reasoning_error_from_llm_config_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = ReasoningNotSupportedError("the selected model cannot honor this reasoning intent")
    db = SimpleNamespace(
        get_agent=AsyncMock(
            return_value=SimpleNamespace(is_system_agent=False, llm_config={}, metadata={}, name="agent")
        )
    )

    def raise_from_merge(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(management, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(management, "apply_llm_config_update", raise_from_merge)

    with pytest.raises(ReasoningNotSupportedError) as exc_info:
        await management._apply_agent_config_updates("agent", AgentConfigUpdate(llm_config={"temperature": 0.2}))

    assert exc_info.value is error


@pytest.mark.asyncio
async def test_agent_config_update_preserves_typed_reasoning_error_from_database_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = ReasoningNotSupportedError("the selected model cannot honor this reasoning intent")

    class _Session:
        async def commit(self) -> None:
            raise AssertionError("failed configuration must not commit")

    async def raise_from_update(*_args: object, **_kwargs: object) -> None:
        raise error

    db = SimpleNamespace(
        get_agent=AsyncMock(
            return_value=SimpleNamespace(is_system_agent=False, llm_config={}, metadata={}, name="agent")
        ),
        async_session_factory=lambda: _SessionContext(_Session()),
        update_agent_configuration_in_session=raise_from_update,
    )
    monkeypatch.setattr(management, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(management, "lock_catalog_resource_assignments", AsyncMock())

    with pytest.raises(ReasoningNotSupportedError) as exc_info:
        await management._apply_agent_config_updates("agent", AgentConfigUpdate(description="Updated"))

    assert exc_info.value is error


@pytest.mark.asyncio
async def test_sub_agent_update_preserves_typed_reasoning_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    error = ReasoningNotSupportedError("the selected model cannot honor this reasoning intent")

    async def no_op(*_args: object, **_kwargs: object) -> None:
        return None

    async def raise_from_update(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", no_op)
    monkeypatch.setattr(subagents.SubAgentService, "list_parent_agent_ids", no_op)
    monkeypatch.setattr(subagents.SubAgentService, "update_sub_agent", raise_from_update)

    with pytest.raises(ReasoningNotSupportedError) as exc_info:
        await subagents.update_sub_agent(
            subagents.SubAgentUpdateRequest(description="Updated"),
            id="parent",
            subagent_id="child",
            current_user=SimpleNamespace(),
        )

    assert exc_info.value is error
