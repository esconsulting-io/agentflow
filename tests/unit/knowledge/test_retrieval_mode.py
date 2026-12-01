"""Retrieval policy changes search behavior without granting access."""

from pydantic import ValidationError
import pytest

from app.endpoints.agents import AgentUpdateRequest
from app.endpoints.shared import BaseAgentRequest
from framework.execution.runtime_context import RuntimeContext
from framework.knowledge.retrieval_mode import resolve_retrieval_mode, validate_retrieval_tool_access
from framework.services.run_tool_catalog import run_tool_names


def test_run_override_and_child_inheritance_survive_serialization():
    context = RuntimeContext(memory_enabled=True, retrieval_mode="tool_calls", knowledge_bases=[])
    restored = RuntimeContext.from_payload(context.to_payload())
    assert restored.retrieval_mode == "tool_calls"
    assert restored.knowledge_bases == []
    assert restored.for_child_agent().retrieval_mode is None
    assert resolve_retrieval_mode("automatic", restored.retrieval_mode) == "tool_calls"
    assert resolve_retrieval_mode("automatic", restored.for_child_agent().retrieval_mode) == "automatic"


@pytest.mark.parametrize("value", [None, "AUTO", " tool_calls", "tool_calls ", True, {}, []])
def test_request_rejects_invalid_modes(value):
    with pytest.raises(ValidationError):
        BaseAgentRequest(message="hello", message_id="message-1", retrieval_mode=value)
    with pytest.raises(ValidationError):
        AgentUpdateRequest(retrieval_mode=value)


def test_tool_only_never_overrides_an_explicit_tool_disable():
    with pytest.raises(ValueError, match="Tool calls only requires the retrieval tool"):
        validate_retrieval_tool_access("tool_calls", ["kb-1"], set())
    validate_retrieval_tool_access("tool_calls", [], set())
    validate_retrieval_tool_access("tool_calls", ["kb-1"], {"retrieval"})
    validate_retrieval_tool_access("both", ["kb-1"], set())


@pytest.mark.parametrize("mode", ["automatic", "tool_calls", "both"])
def test_run_kb_tools_follow_resource_scope_not_prefetch_mode(mode):
    context = RuntimeContext(memory_enabled=True, retrieval_mode=mode, knowledge_bases=["kb-1"])
    assert run_tool_names(context) == {"retrieval", "read_kb_document"}
    context.knowledge_bases = []
    assert run_tool_names(context) == set()
