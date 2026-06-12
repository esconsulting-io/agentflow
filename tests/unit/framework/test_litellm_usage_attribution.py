"""Cost-attribution fallbacks for the LLM usage recorder.

The recorder reads ``agent_name`` from three sources in order:

    1. ``context.agent_name`` (direct attribute)
    2. ``context.metadata.additional_data['agent_name']``
    3. ``get_agent_name()`` contextvar — set by ``Agent.run`` at turn entry

Without (3), every Agent.run loop using ``ExecutionContext`` (which has no
``agent_name`` attribute) ended up tagged "Unattributed" in the cost
dashboard. These tests pin the fallback chain so a future refactor can't
silently revert it.

Also pins the ``LLMUsageContext`` call sites that attribute LLM calls made
outside an Agent.run turn — conversation title generation must carry its
``conversation_id`` so the by-agent rollup (conversations → agents) can
recover the owning agent.
"""

from __future__ import annotations

import types

import pytest

from framework.context.tool_context import clear_context, set_agent_id, set_agent_name
from framework.llm.litellm_service import _resolve_usage_agent_id, _resolve_usage_agent_name
from framework.observability.usage_context import LLMUsageContext
from framework.services.conversation_service import ConversationService
from framework.services.conversation_title_service import ConversationTitleService

pytestmark = pytest.mark.unit

AGENT_ID = "8f9e0d1c-2b3a-4c5d-9e6f-7a8b9c0d1e2f"


@pytest.fixture(autouse=True)
def _reset_context():
    clear_context()
    yield
    clear_context()


class _Ctx:
    """Lightweight stand-in for an LLM call context."""

    def __init__(self, *, agent_name=None, metadata=None):
        if agent_name is not None:
            self.agent_name = agent_name
        if metadata is not None:
            self.metadata = metadata


class _Metadata:
    def __init__(self, additional_data):
        self.additional_data = additional_data


def test_resolves_from_direct_context_attribute():
    """When the LLM call's context object carries ``agent_name`` directly
    (e.g. a custom call-site wrapper), that wins over everything else."""
    set_agent_name("RecordsTable")
    resolved = _resolve_usage_agent_name(_Ctx(agent_name="ExplicitName"))
    assert resolved == "ExplicitName"


def test_resolves_from_metadata_additional_data():
    """Some call sites pass the name in ``EventMetadata.additional_data``;
    the recorder should pick that up before falling through."""
    set_agent_name("RecordsTable")
    metadata = _Metadata({"agent_name": "FromMetadata"})
    resolved = _resolve_usage_agent_name(_Ctx(metadata=metadata))
    assert resolved == "FromMetadata"


def test_agent_id_resolves_from_metadata_additional_data():
    """Pin the recorder's metadata fallback for call contexts that carry the
    agent id in ``EventMetadata.additional_data`` rather than a direct attr."""
    set_agent_id("11111111-2222-4333-8444-555555555555")
    metadata = _Metadata({"agent_id": AGENT_ID})
    resolved = _resolve_usage_agent_id(_Ctx(metadata=metadata))
    assert resolved == AGENT_ID


def test_falls_back_to_contextvar_when_context_silent():
    """The common Agent.run path passes an ``ExecutionContext`` that has no
    ``agent_name`` attribute. The contextvar set by ``Agent.run`` is the
    only signal available — without this fallback every sub-agent LLM call
    is mis-attributed as ``Unattributed`` on the cost dashboard."""
    set_agent_name("SnowflakeAgent")
    resolved = _resolve_usage_agent_name(_Ctx())
    assert resolved == "SnowflakeAgent"


def test_returns_none_when_nothing_is_set():
    """No context, no metadata, no contextvar — the recorder reports None
    (the dashboard renders ``Unattributed``). This is the genuine
    "unknown" state and shouldn't be papered over."""
    resolved = _resolve_usage_agent_name(_Ctx())
    assert resolved is None


def test_metadata_blank_string_does_not_block_contextvar_fallback():
    """A whitespace-only ``metadata.additional_data['agent_name']`` is not
    a usable name — the resolver should keep searching and land on the
    contextvar instead of returning the blank value."""
    set_agent_name("RecordsTable")
    metadata = _Metadata({"agent_name": "   "})
    resolved = _resolve_usage_agent_name(_Ctx(metadata=metadata))
    assert resolved == "RecordsTable"


def test_llm_usage_context_resolves_through_recorder_chain():
    """``LLMUsageContext`` is the shared call-site idiom for attributing LLM
    calls made outside an Agent.run turn. Its attributes must satisfy the
    exact ``getattr`` reads the usage recorder performs."""
    ctx = LLMUsageContext(agent_id=AGENT_ID, agent_name="MainAgent", conversation_id="conv-1")
    assert _resolve_usage_agent_id(ctx) == AGENT_ID
    assert _resolve_usage_agent_name(ctx) == "MainAgent"
    assert getattr(ctx, "conversation_id", None) == "conv-1"


class _RecordingLLMService:
    """Captures ``create_chat_completion`` kwargs and returns a canned title."""

    def __init__(self, content: str) -> None:
        self.calls: list[dict] = []
        self._content = content

    async def create_chat_completion(self, **kwargs):
        self.calls.append(kwargs)
        return types.SimpleNamespace(
            choices=[types.SimpleNamespace(message=types.SimpleNamespace(content=self._content))]
        )


@pytest.mark.asyncio
async def test_title_generation_carries_conversation_id_into_usage_context(monkeypatch):
    """Title generation runs outside an Agent.run turn, so the recorder has no
    agent contextvar to fall back on. The LLM call must carry the
    conversation_id so the by-agent rollup can recover the owning agent."""

    async def _noop_update(conversation_id: str, **kwargs):  # noqa: ARG001
        return None

    async def _no_existing_conversation(conversation_id: str):  # noqa: ARG001
        return None

    monkeypatch.setattr(ConversationService, "update_conversation", staticmethod(_noop_update))
    monkeypatch.setattr(ConversationService, "get_conversation", staticmethod(_no_existing_conversation))

    llm = _RecordingLLMService("Quarterly Revenue Questions")
    service = ConversationTitleService(llm_service=llm)

    title = await service.generate_title("What was Q3 revenue?", "conv-title-1")

    # The LLM path ran (not the fallback-title path).
    assert title == "Quarterly Revenue Questions"
    assert len(llm.calls) == 1

    ctx = llm.calls[0]["context"]
    assert getattr(ctx, "conversation_id", None) == "conv-title-1"
    # No agent attribution is claimed — recovery happens via the
    # conversations → agents join in the rollup.
    assert _resolve_usage_agent_id(ctx) is None
    assert _resolve_usage_agent_name(ctx) is None
