"""
Final verification test for the retrieval streaming fix.

This validates the historical failing scenario where retrieval streaming could
terminate incorrectly.
"""

import time

import pytest

from framework.logging.enhanced_logger import get_logger
from tests.utils.agent_dispatch import execute_agent_tool

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.slow,
    pytest.mark.streaming,
]

logger = get_logger()


@pytest.mark.asyncio
async def test_retrieval_through_agent_framework():
    """The retrieval tool call should complete and emit well-formed events."""
    from framework.agents.agent import Agent
    from framework.models.agent_models import RetrievalResult
    from framework.models.executable import Event, EventType

    query = "mariana tek's xplor growth product"
    arguments = {"query": query, "top_k": 5, "search_type": "hybrid"}

    agent = Agent(name="MainAgent")
    agent._ensure_initialized()

    start_time = time.time()
    events_received: list[Event] = []
    error_occurred = False

    async for event in execute_agent_tool(agent, "retrieval", arguments):
        events_received.append(event)
        if event.type == EventType.ERROR:
            error_occurred = True

    execution_time = time.time() - start_time
    logger.info(
        "Retrieval verification complete (events=%s, execution_time=%.2fs, had_error=%s)",
        len(events_received),
        execution_time,
        error_occurred,
    )

    assert events_received, "Expected at least one streamed event"

    for i, event in enumerate(events_received):
        assert hasattr(event, "type"), f"Event {i} missing type"
        assert hasattr(event, "call_id"), f"Event {i} missing call_id"
        assert hasattr(event, "content"), f"Event {i} missing content"
        assert event.call_id, f"Event {i} has empty call_id"

    result_events = [e for e in events_received if e.type.value not in ["START", "END", "ERROR"]]
    assert result_events, "Expected at least one non-terminal result event"

    retrieval_results = [e for e in events_received if isinstance(e.content, RetrievalResult)]
    if retrieval_results:
        result = retrieval_results[0].content
        assert hasattr(result, "results"), "RetrievalResult missing results"
        assert hasattr(result, "search_metadata"), "RetrievalResult missing search_metadata"
        assert "query" in result.search_metadata, "Missing query in search_metadata"
        assert result.search_metadata["query"] == query, f"Query mismatch: {result.search_metadata['query']} != {query}"
