from __future__ import annotations

import importlib
import json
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
    search_web_module._http_clients_by_loop.clear()
    calls: list[dict[str, Any]] = []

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
            calls.append({"args": args, "kwargs": kwargs})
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
    assert calls[0]["args"][0] == "https://api.perplexity.ai/v1/sonar"
    assert calls[0]["kwargs"]["json"]["model"] == "sonar-pro"


async def test_search_web_rejects_invalid_result_count() -> None:
    from framework.exceptions import ToolError

    search_web_module = importlib.import_module("tools.research.search_web")

    with pytest.raises(ToolError, match="num_results must be between 1 and 10"):
        await search_web_module.search_web_text("agentflow", num_results=0)


async def test_search_web_closes_pooled_perplexity_clients() -> None:
    search_web_module = importlib.import_module("tools.research.search_web")
    search_web_module._http_clients_by_loop.clear()

    client = search_web_module._get_perplexity_http_client()
    assert not client.is_closed
    assert search_web_module._http_clients_by_loop

    await search_web_module.close_perplexity_http_clients()

    assert client.is_closed
    assert not search_web_module._http_clients_by_loop


async def test_deep_research_preserves_provider_urls_with_trailing_parenthesis() -> None:
    deep_research_module = importlib.import_module("tools.research.deep_research")

    provider_url = "https://example.com/docs/Foo_(bar)"
    assert deep_research_module._extract_result_urls("", {"citation": {"type": "web", "url": provider_url}}) == [
        provider_url
    ]
    assert deep_research_module._extract_result_urls(f"See {provider_url}.") == [provider_url]
    assert deep_research_module._extract_result_urls("See (https://example.com/docs).") == ["https://example.com/docs"]


async def test_deep_research_compact_sources_keep_distinct_urls_with_same_text() -> None:
    deep_research_module = importlib.import_module("tools.research.deep_research")

    findings = [
        {
            "summary": "**Shared title**\n\nShared snippet.",
            "search_query": "agentflow",
            "metadata": {
                "citation": {
                    "type": "web",
                    "url": "https://example.com/a",
                    "title": "Shared title",
                    "description": "Shared snippet.",
                }
            },
        },
        {
            "summary": "**Shared title**\n\nShared snippet.",
            "search_query": "agentflow",
            "metadata": {
                "citation": {
                    "type": "web",
                    "url": "https://example.com/b",
                    "title": "Shared title",
                    "description": "Shared snippet.",
                }
            },
        },
        {
            "summary": "**Duplicate title**\n\nDuplicate snippet.",
            "search_query": "agentflow",
            "metadata": {
                "citation": {
                    "type": "web",
                    "url": "https://example.com/a",
                    "title": "Duplicate title",
                    "description": "Duplicate snippet.",
                }
            },
        },
    ]

    sources = deep_research_module._compact_sources_for_findings(findings)

    assert [source["url"] for source in sources] == ["https://example.com/a", "https://example.com/b"]
    assert sources[0]["title"] == "Shared title"


async def test_deep_research_compact_sources_drop_empty_uncited_findings() -> None:
    deep_research_module = importlib.import_module("tools.research.deep_research")

    sources = deep_research_module._compact_sources_for_findings(
        [{"summary": "", "search_query": "agentflow", "metadata": {}}]
    )

    assert sources == []


async def test_deep_research_compact_sources_text_key_keeps_pipe_distinctions() -> None:
    deep_research_module = importlib.import_module("tools.research.deep_research")

    findings = [
        {"summary": "**A|B**\n\nC", "search_query": "agentflow", "metadata": {"source_title": "A|B"}},
        {"summary": "**A**\n\nB|C", "search_query": "agentflow", "metadata": {"source_title": "A"}},
    ]

    sources = deep_research_module._compact_sources_for_findings(findings)

    assert [(source["title"], source["snippet"]) for source in sources] == [
        ("", "**A|B**\n\nC"),
        ("", "**A**\n\nB|C"),
    ]


async def test_deep_research_compact_sources_text_key_includes_query() -> None:
    deep_research_module = importlib.import_module("tools.research.deep_research")

    findings = [
        {
            "summary": "**Shared**\n\nSame snippet.",
            "search_query": "first query",
            "metadata": {"source_title": "Shared"},
        },
        {
            "summary": "**Shared**\n\nSame snippet.",
            "search_query": "second query",
            "metadata": {"source_title": "Shared"},
        },
    ]

    sources = deep_research_module._compact_sources_for_findings(findings)

    assert [source["query"] for source in sources] == ["first query", "second query"]


async def test_deep_research_compact_sources_url_and_text_keys_do_not_collide() -> None:
    deep_research_module = importlib.import_module("tools.research.deep_research")

    findings = [
        {
            "summary": "**Shared**\n\nSame snippet.",
            "search_query": "agentflow",
            "metadata": {"citation": {"type": "web", "url": "https://example.com/a", "title": "Shared"}},
        },
        {"summary": "**Shared**\n\nSame snippet.", "search_query": "agentflow", "metadata": {"source_title": "Shared"}},
    ]

    sources = deep_research_module._compact_sources_for_findings(findings)

    assert [source["url"] for source in sources] == ["https://example.com/a", ""]


async def test_deep_research_compact_sources_keep_identical_url_less_findings() -> None:
    deep_research_module = importlib.import_module("tools.research.deep_research")

    findings = [
        {
            "summary": "**Shared**\n\nSame snippet.",
            "search_query": "agentflow",
            "iteration": 1,
            "metadata": {"source_title": "Shared"},
        },
        {
            "summary": "**Shared**\n\nSame snippet.",
            "search_query": "agentflow",
            "iteration": 2,
            "metadata": {"source_title": "Shared"},
        },
    ]

    sources = deep_research_module._compact_sources_for_findings(findings)

    assert [(source["title"], source["snippet"], source["query"]) for source in sources] == [
        ("", "**Shared**\n\nSame snippet.", "agentflow"),
        ("", "**Shared**\n\nSame snippet.", "agentflow"),
    ]


async def test_deep_research_schema_description_contains_routing_guidance() -> None:
    deep_research_module = importlib.import_module("tools.research.deep_research")

    tool_definition = deep_research_module.deep_research.get().get_tool_definition()
    description = tool_definition["function"]["description"]
    normalized_description = " ".join(description.split())
    parameters = tool_definition["function"]["parameters"]

    assert "Call this tool when you need to perform deep research" in normalized_description
    assert "prefer search_web for quick lookups" in normalized_description
    assert "repeated source gathering, extraction" in normalized_description
    assert "Args:" not in description
    assert "Returns:" not in description
    assert "Yields:" not in description
    assert "Raises:" not in description
    assert (
        parameters["properties"]["query"]["description"] == "The research question or topic to investigate thoroughly."
    )
    assert "Maximum research cycles" in parameters["properties"]["max_iterations"]["description"]


async def test_deep_research_keeps_sources_when_synthesis_has_same_citations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deep_research_module = importlib.import_module("tools.research.deep_research")

    monkeypatch.setattr(deep_research_module, "DEFAULT_ENABLE_REFLECTION", False)
    monkeypatch.setattr(deep_research_module.ServiceRegistry, "get", lambda _name: SimpleNamespace())
    monkeypatch.setattr(deep_research_module, "_generate_initial_queries", AsyncMock(return_value=["agentflow"]))
    monkeypatch.setattr(
        deep_research_module,
        "search_web_text",
        AsyncMock(
            return_value={
                "results": [
                    {
                        "content": "**AI Research Overview**\n\nSynthesis cites both sources.",
                        "metadata": {
                            "source_type": "ai_synthesis",
                            "source_title": "Perplexity AI Research Overview",
                        },
                    },
                    {
                        "content": "**Source A**\n\nFirst source.",
                        "metadata": {
                            "source_type": "individual_source",
                            "citation": {
                                "type": "web",
                                "url": "https://example.com/a",
                                "title": "Source A",
                                "description": "First source.",
                            },
                            "result_rank": 1,
                        },
                    },
                    {
                        "content": "**Source B**\n\nSecond source.",
                        "metadata": {
                            "source_type": "individual_source",
                            "citation": {
                                "type": "web",
                                "url": "https://example.com/b",
                                "title": "Source B",
                                "description": "Second source.",
                            },
                            "result_rank": 2,
                        },
                    },
                ]
            }
        ),
    )
    monkeypatch.setattr(
        deep_research_module,
        "_gap_analysis_phase",
        AsyncMock(return_value={"knowledge_gaps": [], "quality_score": 0.9, "assessment_notes": "Good"}),
    )
    monkeypatch.setattr(
        deep_research_module,
        "_synthesize_final_response",
        AsyncMock(return_value="Synthesized answer."),
    )

    chunks: list[dict[str, Any]] = []
    async for chunk in deep_research_module.deep_research(
        "Research AgentFlow",
        max_iterations=1,
        sources_per_iteration=1,
    ):
        chunks.append(_as_dict(chunk))

    assert chunks[-1]["sources"] == [
        {
            "title": "Source A",
            "url": "https://example.com/a",
            "date": "",
            "snippet": "First source.",
            "query": "agentflow",
        },
        {
            "title": "Source B",
            "url": "https://example.com/b",
            "date": "",
            "snippet": "Second source.",
            "query": "agentflow",
        },
    ]
    assert "detailed_findings" not in chunks[-1]
    assert "citations" not in chunks[-1]
    assert all("content" not in source for source in chunks[-1]["sources"])


async def test_deep_research_three_iterations_return_each_source_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deep_research_module = importlib.import_module("tools.research.deep_research")

    def search_result(title: str, url: str) -> dict[str, Any]:
        return {
            "content": f"**{title}**\n\nFinding from {title}.",
            "metadata": {
                "source_type": "individual_source",
                "citation": {"type": "web", "url": url, "title": title, "description": f"Finding from {title}."},
                "result_rank": 1,
            },
        }

    async def search_web_text(query: str, **_kwargs: Any) -> dict[str, Any]:
        results_by_query = {
            "q1": [search_result("Source A", "https://example.com/a")],
            "q2": [
                search_result("Source A duplicate", "https://example.com/a"),
                search_result("Source B", "https://example.com/b"),
            ],
            "q3": [search_result("Source C", "https://example.com/c")],
        }
        return {"results": results_by_query[query]}

    monkeypatch.setattr(deep_research_module, "DEFAULT_ENABLE_REFLECTION", False)
    monkeypatch.setattr(deep_research_module.ServiceRegistry, "get", lambda _name: SimpleNamespace())
    monkeypatch.setattr(deep_research_module, "_generate_initial_queries", AsyncMock(return_value=["q1"]))
    monkeypatch.setattr(deep_research_module, "_generate_gap_targeted_queries", AsyncMock(side_effect=[["q2"], ["q3"]]))
    monkeypatch.setattr(deep_research_module, "search_web_text", search_web_text)
    monkeypatch.setattr(
        deep_research_module,
        "_gap_analysis_phase",
        AsyncMock(return_value={"knowledge_gaps": ["more"], "quality_score": 0.1, "assessment_notes": "Continue"}),
    )
    monkeypatch.setattr(
        deep_research_module, "_synthesize_final_response", AsyncMock(return_value="Synthesized answer.")
    )

    chunks: list[dict[str, Any]] = []
    async for chunk in deep_research_module.deep_research(
        "Research AgentFlow",
        max_iterations=3,
        sources_per_iteration=2,
    ):
        chunks.append(_as_dict(chunk))

    result = chunks[-1]
    assert result["iterations_used"] == 3
    assert [source["url"] for source in result["sources"]] == [
        "https://example.com/a",
        "https://example.com/b",
        "https://example.com/c",
    ]
    assert all("content" not in source for source in result["sources"])


async def test_deep_research_title_only_source_has_empty_snippet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deep_research_module = importlib.import_module("tools.research.deep_research")

    monkeypatch.setattr(deep_research_module, "DEFAULT_ENABLE_REFLECTION", False)
    monkeypatch.setattr(deep_research_module.ServiceRegistry, "get", lambda _name: SimpleNamespace())
    monkeypatch.setattr(deep_research_module, "_generate_initial_queries", AsyncMock(return_value=["agentflow"]))
    monkeypatch.setattr(
        deep_research_module,
        "search_web_text",
        AsyncMock(
            return_value={
                "results": [
                    {
                        "content": "**Source A**",
                        "metadata": {
                            "source_type": "individual_source",
                            "citation": {
                                "type": "web",
                                "url": "https://example.com/a",
                                "title": "Source A",
                            },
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
        AsyncMock(return_value={"knowledge_gaps": [], "quality_score": 0.9, "assessment_notes": "Good"}),
    )
    monkeypatch.setattr(
        deep_research_module, "_synthesize_final_response", AsyncMock(return_value="Synthesized answer.")
    )

    chunks: list[dict[str, Any]] = []
    async for chunk in deep_research_module.deep_research(
        "Research AgentFlow",
        max_iterations=1,
        sources_per_iteration=1,
    ):
        chunks.append(_as_dict(chunk))

    assert chunks[-1]["sources"][0]["snippet"] == ""
    assert chunks[-1]["research_metadata"]["cognitive_phases_used"]["reflection"] is False


async def test_deep_research_rejects_out_of_range_tool_knobs() -> None:
    deep_research_module = importlib.import_module("tools.research.deep_research")

    with pytest.raises(ValueError, match="max_iterations must be between 1 and 5"):
        async for _chunk in deep_research_module.deep_research("Research AgentFlow", max_iterations=6):
            pass

    with pytest.raises(ValueError, match="sources_per_iteration must be between 1 and 5"):
        async for _chunk in deep_research_module.deep_research("Research AgentFlow", sources_per_iteration=6):
            pass


def _single_source_search_result() -> dict[str, Any]:
    return {
        "results": [
            {
                "content": "**Source A**\n\nA real finding about AgentFlow.",
                "metadata": {
                    "source_type": "individual_source",
                    "citation": {
                        "type": "web",
                        "url": "https://example.com/a",
                        "title": "Source A",
                        "description": "A real finding about AgentFlow.",
                    },
                    "result_rank": 1,
                },
            }
        ]
    }


async def test_deep_research_assessment_failure_stops_and_synthesizes_real_findings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed gap analysis must stop iterating and synthesize the real findings,
    without fabricating a confidence score."""
    deep_research_module = importlib.import_module("tools.research.deep_research")

    monkeypatch.setattr(deep_research_module, "DEFAULT_ENABLE_REFLECTION", False)
    monkeypatch.setattr(deep_research_module.ServiceRegistry, "get", lambda _name: SimpleNamespace())
    monkeypatch.setattr(deep_research_module, "_generate_initial_queries", AsyncMock(return_value=["agentflow"]))
    monkeypatch.setattr(
        deep_research_module,
        "search_web_text",
        AsyncMock(return_value=_single_source_search_result()),
    )
    monkeypatch.setattr(
        deep_research_module,
        "_gap_analysis_phase",
        AsyncMock(side_effect=RuntimeError("gap boom")),
    )
    synthesize = AsyncMock(return_value="Answer built from the real finding.")
    monkeypatch.setattr(deep_research_module, "_synthesize_final_response", synthesize)

    chunks: list[dict[str, Any]] = []
    async for chunk in deep_research_module.deep_research(
        "Research AgentFlow",
        max_iterations=3,
        sources_per_iteration=1,
    ):
        chunks.append(_as_dict(chunk))

    fallback = next(chunk for chunk in chunks if chunk.get("phase") == "gap_analysis_fallback")
    assert "gap boom" in fallback["error"]

    result = chunks[-1]
    assert result["type"] == "deep_research_result"
    assert result["summary"] == "Answer built from the real finding."
    assert result["sources"][0]["url"] == "https://example.com/a"
    # Stopped after the first iteration instead of looping on unknown numbers.
    assert result["iterations_used"] == 1
    assert result["research_metadata"]["completion_reason"] == "assessment_unavailable"
    # No fabricated confidence: unavailable score is dropped from the payload.
    assert "confidence_score" not in result
    # Synthesis still ran with the real findings gathered so far.
    synthesize.assert_awaited_once()


async def test_deep_research_synthesis_failure_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Synthesis is the deliverable — its failure must surface as an error, not canned prose."""
    from framework.exceptions import ToolError

    deep_research_module = importlib.import_module("tools.research.deep_research")

    monkeypatch.setattr(deep_research_module, "DEFAULT_ENABLE_REFLECTION", False)
    monkeypatch.setattr(deep_research_module.ServiceRegistry, "get", lambda _name: SimpleNamespace())
    monkeypatch.setattr(deep_research_module, "_generate_initial_queries", AsyncMock(return_value=["agentflow"]))
    monkeypatch.setattr(
        deep_research_module,
        "search_web_text",
        AsyncMock(return_value=_single_source_search_result()),
    )
    monkeypatch.setattr(
        deep_research_module,
        "_gap_analysis_phase",
        AsyncMock(return_value={"knowledge_gaps": [], "quality_score": 0.9, "assessment_notes": "Good"}),
    )
    monkeypatch.setattr(
        deep_research_module,
        "_synthesize_final_response",
        AsyncMock(side_effect=RuntimeError("synth boom")),
    )

    with pytest.raises(ToolError, match="synth boom"):
        async for _chunk in deep_research_module.deep_research(
            "Research AgentFlow",
            max_iterations=1,
            sources_per_iteration=1,
        ):
            pass


async def test_search_web_text_degrades_malformed_optional_provider_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    search_web_module = importlib.import_module("tools.research.search_web")
    search_web_module._http_clients_by_loop.clear()

    class _FakeResponse:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"choices": "bad", "search_results": "bad", "citations": "bad"}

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

    result = await search_web_module.search_web_text("agentflow", num_results=2)

    assert result["results"] == []
    assert result["search_metadata"]["num_results"] == 0
    assert result["search_metadata"]["no_results_reason"] == "no_results_found"


async def test_search_web_text_skips_malformed_individual_results(monkeypatch: pytest.MonkeyPatch) -> None:
    search_web_module = importlib.import_module("tools.research.search_web")
    search_web_module._http_clients_by_loop.clear()

    class _FakeResponse:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {
                "choices": [{"message": {"content": 123}}],
                "search_results": [
                    "bad",
                    {},
                    {
                        "title": "AgentFlow progress",
                        "url": "https://example.com/progress",
                        "snippet": "Progress updates are streamed as tool output.",
                        "date": "2026-05-02",
                    },
                ],
                "citations": ["https://example.com/progress", 123],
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

    result = await search_web_module.search_web_text("agentflow", num_results=1)

    assert result["results"][0]["content"].startswith("**AgentFlow progress**")
    assert json.dumps(result["results"][0]).count("https://example.com/progress") == 1
    assert result["results"][0]["metadata"]["citation"] == {
        "type": "web",
        "url": "https://example.com/progress",
        "title": "AgentFlow progress",
        "description": "Progress updates are streamed as tool output.",
    }
    assert "source_url" not in result["results"][0]["metadata"]
    assert "citations" not in result["search_metadata"]


async def test_search_web_text_labels_split_synthesis_sections_as_ai(monkeypatch: pytest.MonkeyPatch) -> None:
    search_web_module = importlib.import_module("tools.research.search_web")
    search_web_module._http_clients_by_loop.clear()
    long_one = "First section " + ("covers launch timing and customer impact. " * 8)
    long_two = "Second section " + ("covers rollout details and operational risk. " * 8)

    class _FakeResponse:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {
                "choices": [{"message": {"content": f"{long_one}\n\n{long_two}"}}],
                "search_results": [],
                "citations": ["https://example.com/source"],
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

    result = await search_web_module.search_web_text("agentflow", num_results=2)

    assert [item["metadata"]["source_type"] for item in result["results"]] == ["ai_synthesis", "ai_synthesis"]
    assert result["results"][1]["metadata"]["source_title"].endswith("Section 2")


async def test_deep_research_streams_structured_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    deep_research_module = importlib.import_module("tools.research.deep_research")

    monkeypatch.setattr(deep_research_module, "DEFAULT_ENABLE_REFLECTION", True)
    monkeypatch.setattr(deep_research_module.ServiceRegistry, "get", lambda _name: SimpleNamespace())
    monkeypatch.setattr(
        deep_research_module,
        "_generate_initial_queries",
        AsyncMock(return_value=["agentflow live progress"]),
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
                            "citation": {
                                "type": "web",
                                "url": "https://example.com/progress",
                                "title": "Progress docs",
                                "description": "AgentFlow streams tool progress.",
                            },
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
    ):
        chunks.append(_as_dict(chunk))

    assert deep_research_module.deep_research.get().show_in_panel is True
    assert chunks[0]["type"] == "tool_progress"
    assert chunks[0]["phase"] == "starting"
    phases = [chunk.get("phase") for chunk in chunks]
    assert "searching" in phases
    assert "search_result_received" in phases
    assert "iteration_search_complete" in phases
    assert "synthesizing" in phases
    assert "complete" in phases
    progress_statuses = [chunk.get("status", "") for chunk in chunks if chunk.get("type") == "tool_progress"]
    assert not any("knowledge gap" in status.lower() for status in progress_statuses)
    search_progress = next(chunk for chunk in chunks if chunk.get("phase") == "search_result_received")
    assert search_progress["progress_percent"] > chunks[0]["progress_percent"]
    assert "quality_score" not in search_progress
    assert "knowledge_gaps" not in search_progress
    assert search_progress["latest_sources"] == [
        {
            "title": "Progress docs",
            "url": "https://example.com/progress",
            "query": "agentflow live progress",
            "rank": 1,
        }
    ]
    complete_progress = next(chunk for chunk in chunks if chunk.get("phase") == "complete")
    assert complete_progress["progress_percent"] == 100
    assert chunks[-1]["type"] == "deep_research_result"
    assert chunks[-1]["summary"] == "AgentFlow now supports live tool progress."
    assert chunks[-1]["sources"][0] == {
        "title": "Progress docs",
        "url": "https://example.com/progress",
        "date": "",
        "snippet": "AgentFlow streams tool progress.",
        "query": "agentflow live progress",
    }
    assert chunks[-1]["research_metadata"]["cognitive_phases_used"]["reflection"] is True
