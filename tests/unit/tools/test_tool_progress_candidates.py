from __future__ import annotations

import importlib
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _as_dict(chunk: Any) -> dict[str, Any]:
    if hasattr(chunk, "model_dump"):
        return chunk.model_dump()
    assert isinstance(chunk, dict)
    return chunk


async def test_search_web_streams_tool_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    search_web_module = importlib.import_module("tools.research.search_web")

    class _FakeResponse:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {
                "choices": [{"message": {"content": "AgentFlow announced live tool progress."}}],
                "search_results": [
                    {
                        "title": "AgentFlow",
                        "url": "https://example.com/agentflow",
                        "snippet": "Live progress for tools.",
                        "date": "2026-05-01",
                    }
                ],
                "citations": ["https://example.com/agentflow"],
            }

    class _FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, *args: Any, **kwargs: Any) -> _FakeResponse:
            return _FakeResponse()

    monkeypatch.setenv("PERPLEXITY_API_KEY", "test-key")
    monkeypatch.setattr(search_web_module.httpx, "AsyncClient", _FakeAsyncClient)

    chunks: list[dict[str, Any]] = []
    async for chunk in search_web_module.search_web("agentflow live progress", num_results=2):
        chunks.append(_as_dict(chunk))

    assert search_web_module.search_web.get().show_in_panel is False
    assert [chunk["type"] for chunk in chunks] == [
        "tool_progress",
        "tool_progress",
        "search_web_result",
    ]
    assert chunks[0]["phase"] == "requesting"
    assert chunks[1]["phase"] == "received_results"
    assert chunks[-1]["search_metadata"]["num_results"] == 2


async def test_deep_research_streams_structured_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    deep_research_module = importlib.import_module("tools.research.deep_research")

    monkeypatch.setattr(deep_research_module.ServiceRegistry, "get", lambda _name: SimpleNamespace())
    monkeypatch.setattr(
        deep_research_module,
        "_planning_phase",
        AsyncMock(
            return_value={
                "search_strategies": ["agentflow live progress"],
                "information_areas": ["tool streaming"],
                "priority_sources": ["docs"],
                "methodology_notes": "Search primary sources.",
            }
        ),
    )
    monkeypatch.setattr(
        deep_research_module,
        "search_web_text",
        AsyncMock(
            return_value={
                "results": [
                    {
                        "content": "AgentFlow streams tool progress.",
                        "metadata": {
                            "source_urls": ["https://example.com/progress"],
                            "word_count": 4,
                            "result_rank": 1,
                        },
                    }
                ]
            }
        ),
    )
    monkeypatch.setattr(
        deep_research_module,
        "_gap_analysis_phase",
        AsyncMock(return_value={"knowledge_gaps": ["SDK docs"], "quality_score": 0.7, "assessment_notes": "Good"}),
    )
    monkeypatch.setattr(
        deep_research_module,
        "_quality_assessment_phase",
        AsyncMock(
            return_value={
                "quality_score": 0.91,
                "coverage_score": 0.9,
                "depth_score": 0.88,
                "reliability_score": 0.95,
                "is_complete": True,
                "assessment_reasoning": "Enough coverage.",
            }
        ),
    )
    monkeypatch.setattr(
        deep_research_module,
        "_synthesize_final_response",
        AsyncMock(return_value="AgentFlow now supports live tool progress."),
    )

    chunks: list[dict[str, Any]] = []
    async for chunk in deep_research_module.deep_research(
        "How does AgentFlow stream tool progress?",
        max_iterations=1,
        sources_per_iteration=1,
        use_planning=True,
    ):
        chunks.append(_as_dict(chunk))

    assert deep_research_module.deep_research.get().show_in_panel is True
    assert chunks[0]["type"] == "tool_progress"
    assert chunks[0]["phase"] == "starting"
    assert "iteration_search_complete" in [chunk.get("phase") for chunk in chunks]
    assert "synthesizing" in [chunk.get("phase") for chunk in chunks]
    assert chunks[-1]["type"] == "deep_research_result"
    assert chunks[-1]["summary"] == "AgentFlow now supports live tool progress."
