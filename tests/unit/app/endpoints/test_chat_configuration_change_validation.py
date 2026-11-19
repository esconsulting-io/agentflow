"""Selector provenance checks for turns that carry no reasoning intent.

Every model in a Bedrock-only catalog declares reasoning ``unsupported``, so
the composer renders no effort picker and the turn goes out with neither
``reasoning`` nor ``reasoning_effort``. That absence is an intent — the omitted
one — and a model switch between two such models has to be representable.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from app.endpoints import chat_configuration_events, execution as execution_module
from framework.llm.reasoning import ReasoningConfig

pytestmark = [pytest.mark.unit, pytest.mark.fast]

NO_REASONING_FROM = "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"
NO_REASONING_TO = "bedrock/anthropic.claude-3-5-sonnet-20241022-v2:0"


def _validate(request: execution_module.BaseAgentRequest) -> None:
    chat_configuration_events.validate_applied_chat_configuration_changes(
        request=request,
        previous_agent_id="agent-1",
        target_agent_id="agent-1",
        root_agent_switch_requested=False,
    )


def test_model_change_without_reasoning_controls_is_accepted() -> None:
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model=NO_REASONING_TO,
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": NO_REASONING_FROM,
                "to_id": NO_REASONING_TO,
            }
        ],
    )

    _validate(request)


@pytest.mark.parametrize(
    "change",
    [
        {"from_reasoning": {"mode": "effort", "effort": "low"}},
        {"to_reasoning": {"mode": "effort", "effort": "low"}},
        {"from_reasoning": None, "to_reasoning": {"mode": "effort", "effort": "low"}},
        {"from_reasoning_effort": "low", "to_reasoning_effort": "low"},
    ],
)
def test_model_change_rejects_partial_or_mixed_reasoning_pairs(change: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="reasoning"):
        execution_module.BaseAgentRequest(
            message="Continue",
            message_id="msg-1",
            model=NO_REASONING_TO,
            chat_configuration_changes=[
                {
                    "kind": "model",
                    "from_id": NO_REASONING_FROM,
                    "to_id": NO_REASONING_TO,
                    **change,
                }
            ],
        )


def test_model_change_claiming_an_unapplied_effort_is_rejected() -> None:
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model=NO_REASONING_TO,
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": NO_REASONING_FROM,
                "to_id": NO_REASONING_TO,
                "from_reasoning": {"mode": "effort", "effort": "medium"},
                "to_reasoning": {"mode": "effort", "effort": "medium"},
            }
        ],
    )

    with pytest.raises(HTTPException) as excinfo:
        _validate(request)

    assert excinfo.value.status_code == 400
    assert excinfo.value.detail["error_code"] == "invalid_chat_configuration_change"
    assert "reasoning change does not match" in excinfo.value.detail["message"]


def test_model_change_without_a_model_target_is_rejected() -> None:
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": NO_REASONING_FROM,
                "to_id": NO_REASONING_TO,
                "from_reasoning": {"mode": "omitted"},
                "to_reasoning": {"mode": "omitted"},
            }
        ],
    )

    with pytest.raises(HTTPException) as excinfo:
        _validate(request)

    assert excinfo.value.status_code == 400
    assert "requires the model this turn applies" in excinfo.value.detail["message"]


@pytest.mark.asyncio
async def test_model_only_transition_persists_structured_omitted_intent(monkeypatch) -> None:
    write_event = AsyncMock()
    monkeypatch.setattr(
        chat_configuration_events,
        "write_model_chat_configuration_change_event",
        write_event,
    )
    request = execution_module.BaseAgentRequest(
        message="Continue",
        message_id="msg-1",
        model=NO_REASONING_TO,
        chat_configuration_changes=[
            {
                "kind": "model",
                "from_id": NO_REASONING_FROM,
                "to_id": NO_REASONING_TO,
            }
        ],
    )

    await chat_configuration_events.persist_applied_chat_configuration_changes_best_effort(
        request=request,
        conversation_id="conv-1",
        message_id="msg-1",
        target_agent=SimpleNamespace(),
        persist_root_agent=False,
        persist_model=True,
    )

    assert write_event.await_count == 1
    recorded = write_event.await_args.kwargs
    assert recorded["from_model_id"] == NO_REASONING_FROM
    assert recorded["to_model_id"] == NO_REASONING_TO
    assert recorded["from_reasoning"] == ReasoningConfig(mode="omitted")
    assert recorded["to_reasoning"] == ReasoningConfig(mode="omitted")
