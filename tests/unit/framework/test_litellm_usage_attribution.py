"""Cost-attribution fallbacks for the LLM usage recorder.

The recorder reads ``agent_name`` from three sources in order:

    1. ``context.agent_name`` (direct attribute)
    2. ``context.metadata.additional_data['agent_name']``
    3. ``get_agent_name()`` contextvar — set by ``Agent.run`` at turn entry

Without (3), every Agent.run loop using ``ExecutionContext`` (which has no
``agent_name`` attribute) ended up tagged "Unattributed" in the cost
dashboard. These tests pin the fallback chain so a future refactor can't
silently revert it.
"""

from __future__ import annotations

import pytest

from framework.context.tool_context import clear_context, set_agent_name
from framework.llm.litellm_service import _resolve_usage_agent_name

pytestmark = pytest.mark.unit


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
