"""A reply that breaks the artifact presentation contract gets one repair turn.

Production defect (paid eval ``eval_a473055fd8b84555b451f3d3``): a model wrote
``<artifact ref="art_email_draft" />`` for an artifact it never created, or a
marker in a slightly different form. The artifact middleware raised
``ArtifactPresentationContractError`` mid-stream, the whole run ended as an
``internal_error`` and the user saw "Agent run failed" instead of an answer.

The real agent turn loop runs against ``MockLLMService`` with the real
``ArtifactMiddleware``; only the artifact lookup (no such artifact) and the
durable ``agent_text`` row store are in-memory. The row store is the stateful
one the reflection-reject tests use, so the rows the discarded reply wrote, the
supersede, and the active read are the same rows.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from framework.models.executable import Event, EventType
from tests.component.streaming.test_reflection_reject_durable_row import (
    _DurableRowStore,
    _persistence_patches,
    _ReflectionDraftAgent,
    _reset_services as _reset_services,  # noqa: F401 - autouse fixture
    _timeline_assistant_texts,
    store as store,  # noqa: F401 - fixture
)
from tests.fixtures.nonpersistent_agent import (
    no_prompt_block_sources,  # noqa: F401
    nonpersistent_agent_admission,
)
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy
from tests.utils.mock_services import MockLLMService

pytestmark = [
    pytest.mark.usefixtures("no_prompt_block_sources"),
    pytest.mark.core,
    pytest.mark.mock_only,
    pytest.mark.streaming,
]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini"}), tenant_id="tenant-a"
    )


_NONEXISTENT_REF_REPLY = 'Here is a draft email about the Q2 review: <artifact ref="art_email_draft" />'
_MALFORMED_REF_REPLY = "Adams Group's health score is 58, yellow with medium churn risk. <artifact id=art_health />"
_REPAIRED_REPLY = "Subject: Q2 review next week. Hi John, can we meet Tuesday to walk through the Q2 numbers?"


async def _run(llm: MockLLMService) -> list[Event]:
    agent = _ReflectionDraftAgent(reflect_outcomes=[], enable_reflection=False, llm_service=llm)
    events: list[Event] = []
    p1, p2, p3, p4 = _persistence_patches()
    with (
        nonpersistent_agent_admission(),
        p1,
        p2,
        p3,
        p4,
        patch(
            "framework.streaming.artifact_middleware.ArtifactService.present_artifact",
            new=AsyncMock(side_effect=lambda artifact_id, **_kwargs: artifact_id),
        ),
        patch(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            new=AsyncMock(return_value=None),
        ),
    ):
        async for event in agent.run(
            input="Draft an email to john.carter@example.com about the Q2 review meeting next week.",
            stream=True,
            verbose=True,
            call_id="root_call",
            conversation_id="conv_artifact_contract",
            conversation_history=[],
            history_preloaded=True,
        ):
            events.append(event)
    return events


def _root_terminal(events: list[Event]) -> Event:
    terminals = [e for e in events if e.call_id == "root_call" and e.type in (EventType.END, EventType.ERROR)]
    assert len(terminals) == 1, terminals
    return terminals[0]


@pytest.mark.asyncio
async def test_nonexistent_artifact_reference_is_repaired_with_the_error_fed_back(store: _DurableRowStore):
    """The model sees the contract error and its corrected reply completes the run."""
    llm = MockLLMService(responses=[_NONEXISTENT_REF_REPLY, _REPAIRED_REPLY])

    events = await _run(llm)

    terminal = _root_terminal(events)
    assert terminal.type == EventType.END
    assert terminal.content["result"] == _REPAIRED_REPLY
    assert llm.call_count == 2
    repair_messages = llm.calls_made[1]["messages"]
    assert repair_messages[:-1] == llm.calls_made[0]["messages"]
    feedback = repair_messages[-1]
    assert feedback["role"] == "system"
    assert "art_email_draft" in feedback["content"]


@pytest.mark.asyncio
async def test_discarded_reply_is_not_part_of_the_answer(store: _DurableRowStore):
    """The violating reply streamed its prose; neither its row nor its text reaches the answer."""
    llm = MockLLMService(responses=[_MALFORMED_REF_REPLY, _REPAIRED_REPLY])

    events = await _run(llm)

    terminal = _root_terminal(events)
    assert terminal.type == EventType.END
    assert terminal.content["result"] == _REPAIRED_REPLY
    assert [(row.content, row.status) for row in store.replaced_rows()] == [
        ("Adams Group's health score is 58, yellow with medium churn risk. ", "failed_partial")
    ]
    assert [(row.content, row.status) for row in store.active_rows()] == [(_REPAIRED_REPLY, "completed")]
    assert _timeline_assistant_texts(store) == [_REPAIRED_REPLY]


@pytest.mark.asyncio
async def test_repeated_contract_violation_fails_as_generation_failure(store: _DurableRowStore):
    """One repair only: a second violating reply fails the run with an honest category."""
    llm = MockLLMService(responses=[_NONEXISTENT_REF_REPLY, _MALFORMED_REF_REPLY, _REPAIRED_REPLY])

    events = await _run(llm)

    terminal = _root_terminal(events)
    assert terminal.type == EventType.ERROR
    content: dict[str, Any] = terminal.content
    assert (content["error_type"], content["error_category"], content["retryable"]) == (
        "ArtifactPresentationContractError",
        "generation_failed",
        True,
    )
    assert llm.call_count == 2
