"""Chart schema failures recover privately or end with an honest explanation.

Regression: conv_47c4b4af9ea4 had search data, but missing rows and retired x/y
shapes exhausted repairs and were presented as unavailable source data.
"""

import json
from unittest.mock import AsyncMock

import pytest

from framework.artifacts.defaults import get_artifact_default
from framework.artifacts.markers import artifact_marker_ids
from framework.models.executable import EventType
from tests.component.streaming.test_inline_visual_artifacts import persisted as persisted  # noqa: F401
from tests.component.streaming.test_reflection_reject_durable_row import (
    _DurableRowStore,
    _ReflectionDraftAgent,
    _reset_services as _reset_services,  # noqa: F401
    _run,
    _tenant_model_policy as _tenant_model_policy,  # noqa: F401
    _timeline_assistant_texts,
    store as store,  # noqa: F401
)
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.core, pytest.mark.unit]

ROWS = [{"date": "2025-08-28", "pe": 16.16}, {"date": "2026-09-03", "pe": 12.75}]
VALID_CHART = (
    "<line_chart>"
    + json.dumps({"rows": ROWS, "label_key": "date", "series": [{"key": "pe", "label": "P/E"}]})
    + "</line_chart>"
)
MISSING_SOURCE = '<line_chart>{"title":"Micron P/E","series":[{"key":"pe","label":"P/E"}]}</line_chart>'
RETIRED_SHAPE = '<line_chart>{"x":["2025-08-28","2026-09-03"],"y":[16.16,12.75]}</line_chart>'


async def run_chart(monkeypatch, responses):
    llm = MockLLMService(responses=responses)
    agent = _ReflectionDraftAgent(reflect_outcomes=[], enable_reflection=False, llm_service=llm)
    # Assignment is the resource-catalog boundary; parsing, validation, repair,
    # provider requests and durable text projection run unchanged.
    monkeypatch.setattr(agent, "bind_runtime_artifact_types", AsyncMock(return_value=frozenset({"line_chart"})))
    events = await _run(agent)
    terminals = [e for e in events if e.call_id == "root_call" and e.type in (EventType.END, EventType.ERROR)]
    assert len(terminals) == 1
    return llm, events, terminals[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", [MISSING_SOURCE, RETIRED_SHAPE])
async def test_chart_repair_receives_spec_and_presents_only_corrected_chart(
    monkeypatch, persisted, store: _DurableRowStore, invalid
):
    llm, events, terminal = await run_chart(monkeypatch, [invalid, VALID_CHART])

    assert terminal.type == EventType.END
    assert llm.call_count == 2
    repair = llm.calls_made[1]
    feedback = next(
        m["content"] for m in repair["messages"] if "failed validation and could not be finalized" in str(m)
    )
    assert get_artifact_default("line_chart").body in feedback
    assert invalid in feedback
    assert repair["tool_choice"] == "none"
    assert len(persisted) == 1
    assert persisted[0].content["dataset"]["rows"] == ROWS
    visible = "".join(e.content for e in events if e.type == EventType.DELTA and isinstance(e.content, str))
    assert artifact_marker_ids(visible) == [persisted[0].id]
    assert "<line_chart>" not in visible
    assert "Authoritative artifact specification" not in visible
    assert artifact_marker_ids("".join(_timeline_assistant_texts(store))) == [persisted[0].id]


@pytest.mark.asyncio
async def test_exhausted_missing_source_repair_does_not_claim_search_data_unavailable(monkeypatch, persisted, store):
    llm, events, terminal = await run_chart(monkeypatch, [MISSING_SOURCE, RETIRED_SHAPE, MISSING_SOURCE])

    expected = (
        "I couldn't draw the line chart because the chart's data input was missing or invalid. "
        "I can summarize the data in words or try a different view instead."
    )
    assert llm.call_count == 3
    assert terminal.type == EventType.END
    assert terminal.content["result"] == expected
    streamed = "".join(e.content for e in events if e.type == EventType.DELTA and isinstance(e.content, str))
    assert streamed == expected
    assert persisted == []
    assert not [e for e in events if e.type == EventType.ERROR]
