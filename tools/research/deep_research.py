"""
Deep Research Tool

Comprehensive web research tool with iterative research and quality assessment.
Features parallel search execution, AI-driven gap analysis, and intelligent synthesis.
"""

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
import json
from math import isfinite
import re
from typing import Annotated, Any

from pydantic import Field

from config.settings import (
    DEFAULT_ENABLE_PLANNING,
    DEFAULT_ENABLE_REFLECTION,
    DEFAULT_RESEARCH_MAX_ITERATIONS,
    DEFAULT_RESEARCH_PLANNING_LLM_CONFIG,
    DEFAULT_RESEARCH_QUALITY_THRESHOLD,
    DEFAULT_RESEARCH_REFLECTION_LLM_CONFIG,
    DEFAULT_RESEARCH_SOURCES_PER_ITERATION,
    DEFAULT_RESEARCH_SYNTHESIS_LLM_CONFIG,
)
from framework import tool
from framework.context.tool_context import get_tenant_id
from framework.exceptions import ToolError
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import DeepResearchOutcome
from framework.models.core_models import RetryConfig
from framework.models.enums import RetryStrategy
from framework.services import ServiceRegistry
from framework.tools.progress import ToolProgress
from tools.research.search_web import search_web_text
from tools.research.validation import require_float_range, require_int_range

logger = get_logger()

# Content processing constants
SUMMARY_LIMIT = 200
ANALYSIS_LIMIT = 150
BRIEF_LIMIT = 100
MAX_RECENT_FINDINGS = 10
MAX_RECENT_QUERIES = 5
MAX_DEEP_RESEARCH_ITERATIONS = 5
MAX_SOURCES_PER_ITERATION = 5
_URL_PATTERN = re.compile(r'https?://[^\s<>"{}|\\^`\[\]]+')
DeepResearchIterations = Annotated[int, Field(ge=1, le=MAX_DEEP_RESEARCH_ITERATIONS)]
DeepResearchSourcesPerIteration = Annotated[int, Field(ge=1, le=MAX_SOURCES_PER_ITERATION)]
DeepResearchQualityThreshold = Annotated[float, Field(ge=0.0, le=1.0)]


# Strict JSON schemas for each research-phase LLM call. Using structured
# output eliminates the previous fence-stripping + brace-matching helper
# and guarantees the LLM emits a well-typed dict.

_PLANNING_SCHEMA = strict_json_schema(
    "research_plan",
    properties={
        "search_strategies": {"type": "array", "items": {"type": "string"}},
        "information_areas": {"type": "array", "items": {"type": "string"}},
        "priority_sources": {"type": "array", "items": {"type": "string"}},
        "methodology_notes": {"type": "string"},
    },
    required=["search_strategies", "information_areas", "priority_sources", "methodology_notes"],
)

_QUERIES_SCHEMA = strict_json_schema(
    "research_queries",
    properties={"queries": {"type": "array", "items": {"type": "string"}}},
    required=["queries"],
)

_GAP_ANALYSIS_SCHEMA = strict_json_schema(
    "gap_analysis",
    properties={
        "knowledge_gaps": {"type": "array", "items": {"type": "string"}},
        "quality_score": {"type": "number", "minimum": 0, "maximum": 1},
        "assessment_notes": {"type": "string"},
    },
    required=["knowledge_gaps", "quality_score", "assessment_notes"],
)

_QUALITY_ASSESSMENT_SCHEMA = strict_json_schema(
    "quality_assessment",
    properties={
        "quality_score": {"type": "number", "minimum": 0, "maximum": 1},
        "coverage_score": {"type": "number", "minimum": 0, "maximum": 1},
        "depth_score": {"type": "number", "minimum": 0, "maximum": 1},
        "reliability_score": {"type": "number", "minimum": 0, "maximum": 1},
        "is_complete": {"type": "boolean"},
        "assessment_reasoning": {"type": "string"},
    },
    required=[
        "quality_score",
        "coverage_score",
        "depth_score",
        "reliability_score",
        "is_complete",
        "assessment_reasoning",
    ],
)


async def _llm_structured_json(
    llm_service: Any,
    prompt: str,
    config: dict[str, Any],
    response_format: dict[str, Any],
    model_use_case: str = "research_planning",
) -> dict[str, Any]:
    """Call the LLM with a strict json_schema response_format and return the parsed payload.

    The schema guarantees shape, so this is a thin wrapper — any failure is
    surfaced to the caller which already has phase-specific fallbacks.
    """
    response = await llm_service.create_chat_completion(
        messages=[{"role": "user", "content": prompt}],
        model=config["model"],
        temperature=config.get("temperature", 0.3),
        stream=False,
        response_format=response_format,
        tenant_id=get_tenant_id(),
        model_use_case=model_use_case,
    )
    content = response.choices[0].message.content
    if not content:
        raise ValueError("Empty LLM response")
    parsed = json.loads(content)
    if not isinstance(parsed, dict):
        raise ValueError("LLM response must be a JSON object")
    return parsed


@dataclass
class ResearchState:
    """Manages the state of an ongoing research session."""

    query: str
    iterations_completed: int = 0
    max_iterations: int = DEFAULT_RESEARCH_MAX_ITERATIONS
    quality_threshold: float = DEFAULT_RESEARCH_QUALITY_THRESHOLD

    # Research data
    all_findings: list[dict[str, Any]] = field(default_factory=list)
    search_queries_tried: list[str] = field(default_factory=list)
    knowledge_gaps: list[str] = field(default_factory=list)
    current_quality_score: float = 0.0

    # Phase flags
    use_planning: bool = DEFAULT_ENABLE_PLANNING
    use_reflection: bool = DEFAULT_ENABLE_REFLECTION

    # Cognitive phase results
    research_plan: dict[str, Any] | None = None
    gap_analysis: dict[str, Any] | None = None
    completion_assessment: dict[str, Any] | None = None


def _tool_progress(phase: str, status: str, state: ResearchState, **extra: Any) -> ToolProgress:
    payload = {
        "phase": phase,
        "status": status,
        "query": state.query,
        "iteration": state.iterations_completed,
        "max_iterations": state.max_iterations,
        "progress_percent": _phase_progress_percent(phase, state, extra),
        "sources_found": len(state.all_findings),
        "total_findings": len(state.all_findings),
        "recent_queries": _recent_search_queries(state),
        "latest_sources": _latest_source_previews(state),
    }
    payload.update(extra)
    return ToolProgress(**payload)


def _phase_progress_percent(phase: str, state: ResearchState, extra: dict[str, Any]) -> int:
    explicit = extra.get("progress_percent")
    if isinstance(explicit, (int, float)) and isfinite(float(explicit)):
        return _clamp_percent(float(explicit))

    fixed_progress = {
        "starting": 3,
        "planning": 8,
        "planning_complete": 15,
        "planning_fallback": 15,
        "synthesizing": 94,
    }
    if phase in fixed_progress:
        return fixed_progress[phase]

    iteration = max(state.iterations_completed, 1)
    max_iterations = max(state.max_iterations, 1)
    span = 74.0 / max_iterations
    base = 18.0 + (iteration - 1) * span
    phase_offsets = {
        "iteration_start": 2,
        "queries_generated": 8,
        "searching": 14,
        "search_result_received": 22,
        "iteration_search_complete": 35,
        "gap_analysis": 44,
        "gap_analysis_complete": 52,
        "gap_analysis_fallback": 52,
        "quality_assessment": 58,
        "quality_assessment_complete": 66,
        "quality_assessment_fallback": 66,
    }
    offset = phase_offsets.get(phase)
    if offset is None:
        return _clamp_percent(base)

    if phase == "search_result_received":
        completed_queries = extra.get("completed_queries")
        total_queries = extra.get("total_queries")
        if isinstance(completed_queries, int) and isinstance(total_queries, int) and total_queries > 0:
            offset = 14 + (18 * completed_queries / total_queries)

    return _clamp_percent(min(base + offset, base + span - 2, 98))


def _clamp_percent(value: float) -> int:
    return max(0, min(100, round(value)))


def _recent_search_queries(state: ResearchState, *, limit: int = MAX_RECENT_QUERIES) -> list[str]:
    queries: list[str] = []
    seen: set[str] = set()
    for query in reversed(state.search_queries_tried):
        if query in seen:
            continue
        seen.add(query)
        queries.append(query)
        if len(queries) >= limit:
            break
    return list(reversed(queries))


def _latest_source_previews(state: ResearchState, *, limit: int = MAX_RECENT_FINDINGS) -> list[dict[str, Any]]:
    previews: list[dict[str, Any]] = []
    for finding in reversed(state.all_findings):
        preview = _source_preview_from_finding(finding)
        if not preview:
            continue
        previews.append(preview)
        if len(previews) >= limit:
            break
    return previews


def _normalize_search_queries(values: Any, fallback: str, *, limit: int | None = None) -> list[str]:
    """Return non-empty, de-duplicated search query strings."""
    raw_values = values if isinstance(values, (list, tuple, set)) else [values]
    queries: list[str] = []
    seen: set[str] = set()
    for value in raw_values:
        query = str(value or "").strip()
        if not query or query in seen:
            continue
        seen.add(query)
        queries.append(query)

    if not queries:
        fallback_query = fallback.strip()
        if fallback_query:
            queries = [fallback_query]

    return queries[:limit] if limit is not None else queries


def _require_score(value: Any, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a number")
    parsed = float(value)
    if not isfinite(parsed) or not 0.0 <= parsed <= 1.0:
        raise ValueError(f"{field_name} must be between 0 and 1")
    return parsed


def _ordered_source_urls(values: Any, *, strip_trailing_punctuation: bool = False) -> list[str]:
    raw_values = values if isinstance(values, (list, tuple, set)) else [values]
    urls: list[str] = []
    seen: set[str] = set()
    for value in raw_values:
        if not isinstance(value, str):
            continue
        candidate = value.strip()
        if strip_trailing_punctuation:
            candidate = candidate.rstrip(".,;]")
            while candidate.endswith(")") and candidate.count("(") < candidate.count(")"):
                candidate = candidate[:-1]
        if not candidate.startswith(("http://", "https://")) or candidate in seen:
            continue
        seen.add(candidate)
        urls.append(candidate)
    return urls


def _extract_result_urls(content: Any, metadata: dict[str, Any] | None = None) -> list[str]:
    """Extract real source URLs from search_web metadata before scanning text."""
    metadata = metadata or {}
    urls: list[str] = []
    urls.extend(_ordered_source_urls(metadata.get("source_urls")))
    urls.extend(_ordered_source_urls(metadata.get("source_url")))
    urls.extend(_ordered_source_urls(metadata.get("citations")))

    search_result = metadata.get("search_result")
    if isinstance(search_result, dict):
        urls.extend(_ordered_source_urls(search_result.get("url")))

    if isinstance(content, str):
        urls.extend(_ordered_source_urls(_URL_PATTERN.findall(content), strip_trailing_punctuation=True))

    return _ordered_source_urls(urls)


def _source_urls_for_finding(finding: dict[str, Any]) -> list[str]:
    metadata = finding.get("metadata") if isinstance(finding.get("metadata"), dict) else {}
    return _extract_result_urls(finding.get("content", ""), metadata)


def _first_source_url(finding: dict[str, Any]) -> str:
    urls = _source_urls_for_finding(finding)
    return urls[0] if urls else ""


def _source_title_for_finding(finding: dict[str, Any]) -> str:
    metadata = finding.get("metadata") if isinstance(finding.get("metadata"), dict) else {}
    if isinstance(metadata.get("source_title"), str):
        return metadata["source_title"]
    search_result = metadata.get("search_result")
    if isinstance(search_result, dict) and isinstance(search_result.get("title"), str):
        return search_result["title"]
    return ""


def _source_preview_from_finding(finding: dict[str, Any]) -> dict[str, Any]:
    url = _first_source_url(finding)
    title = _source_title_for_finding(finding)
    if not url and not title:
        return {}
    return {
        "title": title or url,
        "url": url,
        "query": finding.get("search_query", ""),
        "rank": finding.get("result_rank", 0),
        "iteration": finding.get("iteration", 0),
    }


def _source_previews_from_search_results(
    search_query: str,
    search_results: dict[str, Any],
    *,
    limit: int = MAX_RECENT_FINDINGS,
) -> list[dict[str, Any]]:
    raw_results = search_results.get("results")
    if not isinstance(raw_results, list):
        return []

    previews: list[dict[str, Any]] = []
    for rank, result in enumerate(raw_results, start=1):
        if not isinstance(result, dict):
            continue
        metadata = result.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        if metadata.get("source_type") == "ai_synthesis":
            continue

        urls = _extract_result_urls(result.get("content", ""), metadata)
        title = ""
        if isinstance(metadata.get("source_title"), str):
            title = metadata["source_title"]
        search_result = metadata.get("search_result")
        if not title and isinstance(search_result, dict) and isinstance(search_result.get("title"), str):
            title = search_result["title"]
        if not urls and not title:
            continue

        result_rank = metadata.get("result_rank", rank)
        previews.append(
            {
                "title": title or urls[0],
                "url": urls[0] if urls else "",
                "query": search_query,
                "rank": result_rank,
            }
        )
        if len(previews) >= limit:
            break
    return previews


def _dedupe_urls_for_result(content: Any, metadata: dict[str, Any]) -> list[str]:
    if metadata.get("source_type") == "ai_synthesis":
        return []
    return _extract_result_urls(content, metadata)


def _format_finding_citation(index: int, finding: dict[str, Any]) -> str:
    url = _first_source_url(finding)
    title = _source_title_for_finding(finding)
    label = title or url or f"Search for '{finding.get('search_query', 'query')}'"
    rank = finding.get("result_rank", 0)
    if url:
        return f"Source {index + 1}: {label} - {url} (Rank: {rank})"
    return f"Source {index + 1}: {label} (Rank: {rank})"


async def _run_search_query(search_query: str, sources_per_iteration: int) -> tuple[str, dict[str, Any] | Exception]:
    try:
        result = await search_web_text(
            query=search_query,
            num_results=sources_per_iteration,
            include_metadata=True,
        )
        return search_query, result
    except Exception as exc:  # noqa: BLE001 - stream the failed search as a per-query progress update.
        return search_query, exc


@tool(
    agent="ResearchAgent",
    label="Run Deep Research",
    tags=["research", "web", "analysis"],
    group="Research & Analysis",
    icon="document_magnifying_glass",
    retry_config=RetryConfig(strategy=RetryStrategy.NONE, max_retries=0),
    show_in_panel=True,
    evictable=True,
)
async def deep_research(
    query: str,
    max_iterations: DeepResearchIterations = DEFAULT_RESEARCH_MAX_ITERATIONS,
    quality_threshold: DeepResearchQualityThreshold = DEFAULT_RESEARCH_QUALITY_THRESHOLD,
    sources_per_iteration: DeepResearchSourcesPerIteration = DEFAULT_RESEARCH_SOURCES_PER_ITERATION,
    # Optional cognitive phases
    use_planning: bool = DEFAULT_ENABLE_PLANNING,  # Strategic research planning
    use_reflection: bool = DEFAULT_ENABLE_REFLECTION,  # Quality evaluation and completion assessment
    # Advanced options
    include_citations: bool = True,  # Include source citations
) -> AsyncGenerator[Any, None]:
    """
    Performs comprehensive iterative web research with AI-driven cognitive phases.

    Call this tool when you need to perform a deep research on a complex topic.
    This tool is good for providing a comprehensive survey and deep analysis of a
    topic or niche answers that are hard to find with single search. You can also
    use this tool to gain large amount of context information.

    This tool implements a sophisticated 5-phase research process:

    1. **Strategic Planning** (optional) - AI generates diverse search strategies tailored to the query
    2. **Web Research Execution** - Enhanced search with quality filtering and metadata extraction
    3. **Gap Analysis** - AI identifies missing information and contradictions
    4. **Quality Assessment** (optional) - AI evaluates research completeness and confidence
    5. **Synthesis & Citation** - AI combines findings into comprehensive, well-cited responses

    Args:
        query (str): The research question or topic to investigate thoroughly
        max_iterations (int, optional): Maximum research cycles (1-5).
        quality_threshold (float, optional): Minimum quality score for completion (0.0-1.0).
        sources_per_iteration (int, optional): Number of sources to gather per iteration (1-5).

        use_planning (bool, optional): Enable AI-driven strategic research planning.
        use_reflection (bool, optional): Enable AI-driven quality assessment and completion evaluation.

        include_citations (bool, optional): Generate formatted citations for all sources. Defaults to True.


    Yields:
        Tool progress updates and final research outcome

    Returns:
        The final research outcome contains a comprehensive ResearchOutcome with:
            - summary: AI-synthesized comprehensive response
            - detailed_findings: List of key findings with source attribution
            - sources: Detailed source information with confidence scores
            - citations: Formatted citations for all sources
            - confidence_score: Overall research quality score (0.0-1.0)
            - iterations_used: Number of research cycles completed
            - search_queries_tried: All search queries attempted
            - knowledge_gaps_identified: Remaining areas needing investigation
            - research_metadata: Additional metadata about the research process

    Raises:
        RuntimeError: If LLM service is unavailable for cognitive phases
        ValueError: If parameters are outside valid ranges
        Exception: For other research execution errors
    """
    if not isinstance(query, str) or not query.strip():
        raise ValueError("Query cannot be empty")
    query = query.strip()
    max_iterations = require_int_range(
        max_iterations,
        minimum=1,
        maximum=MAX_DEEP_RESEARCH_ITERATIONS,
        field_name="max_iterations",
    )
    sources_per_iteration = require_int_range(
        sources_per_iteration,
        minimum=1,
        maximum=MAX_SOURCES_PER_ITERATION,
        field_name="sources_per_iteration",
    )
    quality_threshold = require_float_range(
        quality_threshold,
        minimum=0.0,
        maximum=1.0,
        field_name="quality_threshold",
    )
    logger.info(f"Starting deep research: query='{query[:50]}...', max_iterations={max_iterations}")

    # Initialize research state
    state = ResearchState(
        query=query,
        max_iterations=max_iterations,
        quality_threshold=quality_threshold,
        use_planning=use_planning,
        use_reflection=use_reflection,
    )

    # Initialize LLM service
    llm_service = ServiceRegistry.get("llm_service")
    if not llm_service:
        raise Exception("LLM service not available")

    try:
        yield _tool_progress(
            phase="starting",
            status="Preparing research",
            state=state,
        )

        # Phase 1: Strategic Planning (Optional)
        if use_planning:
            logger.info("Starting planning phase...")
            yield _tool_progress(
                phase="planning",
                status="Planning research",
                state=state,
            )
            try:
                state.research_plan = await _planning_phase(llm_service, query)
                strategies_count = len(state.research_plan.get("search_strategies", []))
                logger.info(f"Research strategy developed with {strategies_count} search approaches")
                yield _tool_progress(
                    phase="planning_complete",
                    status="Research plan ready",
                    state=state,
                    search_strategies=state.research_plan.get("search_strategies", []),
                    information_areas=state.research_plan.get("information_areas", []),
                )
            except (RuntimeError, ValueError, KeyError) as e:
                logger.warning(f"Planning phase failed: {e}. Using fallback strategy.")
                state.research_plan = None
                yield _tool_progress(
                    phase="planning_fallback",
                    status="Preparing research",
                    state=state,
                    error=str(e),
                )

        # Phase 2: Iterative Research with Gap Analysis
        logger.info(f"Starting main research loop (max_iterations={max_iterations})")
        is_complete = False  # Initialize completion flag
        for iteration in range(max_iterations):
            state.iterations_completed = iteration + 1
            logger.info(f"Starting iteration {state.iterations_completed}/{max_iterations}")
            yield _tool_progress(
                phase="iteration_start",
                status="Researching",
                state=state,
            )

            # Generate intelligent search queries based on planning and previous findings
            logger.info(f"Generating search queries for iteration {state.iterations_completed}")
            if iteration == 0 and state.research_plan and state.research_plan.get("search_strategies"):
                # Use AI-generated search strategies from planning phase
                search_queries = _normalize_search_queries(
                    state.research_plan["search_strategies"],
                    query,
                    limit=sources_per_iteration,
                )
            elif iteration == 0:
                # First iteration: generate diverse initial queries
                search_queries = await _generate_initial_queries(llm_service, query)
            else:
                # Subsequent iterations: generate gap-targeted queries based on findings
                search_queries = await _generate_gap_targeted_queries(
                    llm_service,
                    query,
                    state.all_findings,
                    state.search_queries_tried,
                    state.knowledge_gaps,
                )
            search_queries = _normalize_search_queries(search_queries, query, limit=sources_per_iteration)

            logger.info(f"Generated {len(search_queries)} search queries: {search_queries}")
            yield _tool_progress(
                phase="queries_generated",
                status="Preparing searches",
                state=state,
                search_queries=search_queries,
            )

            # Execute searches in parallel for this iteration.
            limited_queries = search_queries

            # Execute all searches in parallel
            logger.info(f"Starting {len(limited_queries)} parallel searches for iteration {state.iterations_completed}")
            yield _tool_progress(
                phase="searching",
                status="Searching the web",
                state=state,
                active_queries=limited_queries,
                search_queries=limited_queries,
            )
            completed_search_results: dict[str, dict[str, Any] | Exception] = {}
            search_coroutines = [
                _run_search_query(search_query, sources_per_iteration) for search_query in limited_queries
            ]
            for completed_count, completed_search in enumerate(asyncio.as_completed(search_coroutines), start=1):
                search_query, search_results = await completed_search
                completed_search_results[search_query] = search_results
                if isinstance(search_results, Exception):
                    logger.warning(f"Search failed for query '{search_query}': {search_results}")
                    yield _tool_progress(
                        phase="search_result_received",
                        status="Search finished",
                        state=state,
                        active_query=search_query,
                        completed_queries=completed_count,
                        total_queries=len(limited_queries),
                        query_results_count=0,
                    )
                    continue

                raw_results = search_results.get("results")
                query_results_count = len(raw_results) if isinstance(raw_results, list) else 0
                query_source_previews = _source_previews_from_search_results(search_query, search_results)
                yield _tool_progress(
                    phase="search_result_received",
                    status=f"Found {query_results_count} sources",
                    state=state,
                    active_query=search_query,
                    completed_queries=completed_count,
                    total_queries=len(limited_queries),
                    query_results_count=query_results_count,
                    source_urls=[source["url"] for source in query_source_previews if source.get("url")],
                    latest_sources=query_source_previews or _latest_source_previews(state),
                )
            logger.info(f"Completed parallel searches for iteration {state.iterations_completed}")

            # Track URLs across all results to avoid duplicates
            existing_urls = set()
            for existing_finding in state.all_findings:
                existing_metadata = existing_finding.get("metadata", {})
                if isinstance(existing_metadata, dict):
                    existing_urls.update(
                        _dedupe_urls_for_result(existing_finding.get("content", ""), existing_metadata)
                    )

            # Process all search results together
            iteration_results_count = 0
            iteration_source_urls = []
            iteration_total_word_count = 0

            for search_query in limited_queries:
                search_results = completed_search_results.get(search_query)
                state.search_queries_tried.append(search_query)

                # Handle search exceptions
                if isinstance(search_results, Exception) or search_results is None:
                    continue

                query_results_count = 0
                query_source_urls = []
                query_total_word_count = 0

                if search_results.get("results"):
                    for rank, result in enumerate(search_results["results"]):
                        # Handle both simple string results and metadata-enhanced results
                        if isinstance(result, dict):
                            raw_content = result.get("content")
                            content = "" if raw_content is None else str(raw_content)
                            metadata = result.get("metadata", {})
                            if not isinstance(metadata, dict):
                                metadata = {}
                            result_rank = metadata.get("result_rank", rank + 1)

                            current_urls = _extract_result_urls(content, metadata)
                            dedupe_urls = _dedupe_urls_for_result(content, metadata)
                            query_source_urls.extend(current_urls)
                            word_count = metadata.get("word_count", len(content.split()))
                            query_total_word_count += word_count
                        else:
                            content = str(result)
                            metadata = {}
                            result_rank = rank + 1

                            current_urls = _extract_result_urls(content, metadata)
                            dedupe_urls = current_urls
                            query_source_urls.extend(current_urls)
                            query_total_word_count += len(content.split())

                        # Check for duplicates based on URLs or content similarity
                        is_duplicate = False
                        if dedupe_urls:
                            # Check if any URL already exists
                            for url in dedupe_urls:
                                if url in existing_urls:
                                    is_duplicate = True
                                    logger.debug(f"Skipping duplicate URL: {url}")
                                    break
                        else:
                            # Check content similarity for results without URLs
                            content_snippet = content[:100].lower()
                            for existing_finding in state.all_findings:
                                existing_snippet = existing_finding.get("content", "")[:100].lower()
                                if content_snippet and existing_snippet and content_snippet == existing_snippet:
                                    is_duplicate = True
                                    logger.debug("Skipping duplicate content")
                                    break

                        if not is_duplicate:
                            finding_metadata = dict(metadata)
                            if current_urls:
                                finding_metadata["source_urls"] = current_urls
                                finding_metadata.setdefault("source_url", current_urls[0])
                            finding = {
                                "content": content,
                                "summary": (
                                    content[:SUMMARY_LIMIT] + "..." if len(content) > SUMMARY_LIMIT else content
                                ),
                                "search_query": search_query,
                                "iteration": state.iterations_completed,
                                "result_rank": result_rank,  # Use Perplexity's AI ranking
                                "metadata": finding_metadata,
                            }
                            state.all_findings.append(finding)
                            query_results_count += 1

                            # Add URLs to existing set
                            existing_urls.update(dedupe_urls)
                        else:
                            logger.debug(f"Skipped duplicate result from query: {search_query}")

                # Accumulate iteration totals
                iteration_results_count += query_results_count
                iteration_source_urls.extend(query_source_urls)
                iteration_total_word_count += query_total_word_count

                logger.info(f"Query '{search_query}' returned {query_results_count} unique results")

            # Report overall iteration completion
            logger.info(
                f"Parallel search iteration {state.iterations_completed} completed: "
                f"{iteration_results_count} total unique results from "
                f"{len(limited_queries)} queries"
            )

            yield _tool_progress(
                phase="iteration_search_complete",
                status=f"Found {iteration_results_count} sources",
                state=state,
                search_queries=limited_queries,
                iteration_results_count=iteration_results_count,
                total_findings=len(state.all_findings),
                source_urls=iteration_source_urls[:10],
            )

            # Phase 3: Gap Analysis - Analyze findings and identify gaps
            try:
                yield _tool_progress(
                    phase="gap_analysis",
                    status="Reviewing results",
                    state=state,
                    total_findings=len(state.all_findings),
                )
                gap_analysis = await _gap_analysis_phase(llm_service, state, query)
                state.gap_analysis = gap_analysis

                # Update state with gap analysis results
                state.knowledge_gaps = gap_analysis.get("knowledge_gaps", [])
                state.current_quality_score = gap_analysis["quality_score"]
                logger.info(f"Gap analysis completed: {len(state.knowledge_gaps)} gaps identified")
                yield _tool_progress(
                    phase="gap_analysis_complete",
                    status="Reviewed results",
                    state=state,
                )
            except (RuntimeError, ValueError, KeyError) as e:
                logger.warning(f"Gap analysis failed: {e}")
                # Fallback quality calculation - more conservative
                # Base score on unique findings, iteration progress, and reasonable thresholds
                unique_findings_score = min(0.6, len(state.all_findings) / 10.0)  # Max 60% from quantity alone
                iteration_progress = state.iterations_completed / state.max_iterations * 0.4  # Max 40% from progress
                state.current_quality_score = unique_findings_score + iteration_progress
                yield _tool_progress(
                    phase="gap_analysis_fallback",
                    status="Reviewed available results",
                    state=state,
                    error=str(e),
                )

            # Phase 4: Quality Assessment - Evaluate research completeness
            if use_reflection:
                try:
                    yield _tool_progress(
                        phase="quality_assessment",
                        status="Checking whether more research is needed",
                        state=state,
                    )
                    completion_assessment = await _quality_assessment_phase(
                        llm_service, state, query, quality_threshold
                    )
                    state.completion_assessment = completion_assessment

                    # Update state with quality assessment
                    state.current_quality_score = completion_assessment["quality_score"]
                    is_complete = completion_assessment["is_complete"]
                    completion_label = "complete" if is_complete else "continuing"
                    logger.info(f"Quality assessment: {state.current_quality_score:.1%} quality, {completion_label}")
                    yield _tool_progress(
                        phase="quality_assessment_complete",
                        status=("Research looks complete" if is_complete else "Continuing research"),
                        state=state,
                        is_complete=is_complete,
                    )
                except (RuntimeError, ValueError, KeyError) as e:
                    logger.warning(f"Quality assessment failed: {e}")
                    # Fallback completion check
                    is_complete = state.current_quality_score >= quality_threshold
                    yield _tool_progress(
                        phase="quality_assessment_fallback",
                        status=("Research looks complete" if is_complete else "Continuing research"),
                        state=state,
                        is_complete=is_complete,
                        error=str(e),
                    )
            else:
                # Simple completion check fallback
                is_complete = state.current_quality_score >= quality_threshold

            # Complete iteration
            logger.info(
                f"Iteration {state.iterations_completed} completed with {state.current_quality_score:.1%} quality"
            )

            # Break if quality threshold met (use reflection result if available)
            if is_complete:
                break

        # Phase 5: Synthesis
        logger.info(f"Starting synthesis phase with {len(state.all_findings)} findings...")
        yield _tool_progress(
            phase="synthesizing",
            status="Writing summary",
            state=state,
            total_findings=len(state.all_findings),
        )

        try:
            # Create AI-enhanced research outcome
            summary = await _synthesize_final_response(llm_service, state, query, include_citations)
            logger.info(f"Synthesis completed: {len(summary.split())} words generated")
        except (RuntimeError, ValueError, KeyError) as e:
            logger.warning(f"Synthesis failed: {e}")
            # Fallback synthesis
            summary = (
                f"Research on '{query}' completed with "
                f"{len(state.all_findings)} findings across "
                f"{state.iterations_completed} iterations. Quality score: "
                f"{state.current_quality_score:.1%}. Manual analysis "
                "required due to synthesis error."
            )

        # Ensure we have a summary
        if not summary or summary.strip() == "":
            summary = (
                f"Research completed for query: '{query}'. Found "
                f"{len(state.all_findings)} sources across "
                f"{state.iterations_completed} iterations with "
                f"{state.current_quality_score:.1%} confidence."
            )

        research_outcome = DeepResearchOutcome(
            summary=summary,
            detailed_findings=[
                f"[Query: {f.get('search_query', 'Unknown')}] {f.get('summary', str(f)[:SUMMARY_LIMIT])}"
                for f in state.all_findings
            ],
            sources=[
                {
                    "content": f.get("content", ""),
                    "query_used": f.get("search_query", ""),
                    "result_rank": f.get("result_rank", 0),
                    "iteration": f.get("iteration", 0),
                    "source_url": _first_source_url(f),
                    "source_urls": _source_urls_for_finding(f),
                    "source_title": _source_title_for_finding(f),
                }
                for f in state.all_findings
            ],
            citations=(
                []
                if not include_citations
                else [_format_finding_citation(i, f) for i, f in enumerate(state.all_findings)]
            ),
            confidence_score=state.current_quality_score,
            iterations_used=state.iterations_completed,
            search_queries_tried=state.search_queries_tried,
            knowledge_gaps_identified=state.knowledge_gaps,
            research_metadata={
                "total_findings": len(state.all_findings),
                "completion_reason": ("quality_threshold_met" if is_complete else "max_iterations_reached"),
                "cognitive_phases_used": {
                    "planning": use_planning and state.research_plan is not None,
                    "reflection": use_reflection,
                },
                "average_result_rank": (
                    sum(f.get("result_rank", 0) for f in state.all_findings) / len(state.all_findings)
                    if state.all_findings
                    else 0.0
                ),
            },
        )

        # Convert to JSON-serializable format and yield
        logger.info(
            f"Research completed: {len(research_outcome.summary)} character summary, {len(state.all_findings)} sources"
        )
        yield _tool_progress(
            phase="complete",
            status="Research complete",
            state=state,
            progress_percent=100,
            synthesis_chars=len(research_outcome.summary),
            total_findings=len(state.all_findings),
        )
        yield {"type": "deep_research_result", **research_outcome.model_dump(mode="json", exclude_none=True)}

    except Exception as e:
        logger.error(f"Deep research failed: {str(e)}", exc_info=True)

        # Don't mask research failures with partial results - this hides real API issues
        # Better to fail clearly so the user knows the research is incomplete
        raise ToolError(
            f"Deep research failed: {str(e)}",
            tool_name="deep_research",
            error_type="RESEARCH_EXECUTION_ERROR",
            is_retryable=True,
        ) from e


# Set custom timeout for deep research (30 minutes)
deep_research.get().timeout = 1800.0


# HELPER FUNCTIONS


async def _planning_phase(llm_service: Any, query: str) -> dict[str, Any]:
    """Execute strategic research planning phase."""
    planning_prompt = f"""You are a strategic research planner. Analyze this research \
question and create a comprehensive search strategy.

Research Question: {query}

Generate a strategic research plan that includes:
1. Multiple diverse search query variations that approach the topic from different angles
2. Key information areas to investigate
3. Potential sources and domains to prioritize
4. Research methodology considerations"""

    try:
        return await _llm_structured_json(
            llm_service, planning_prompt, DEFAULT_RESEARCH_PLANNING_LLM_CONFIG, _PLANNING_SCHEMA
        )
    except Exception as e:
        logger.error(f"Planning phase failed: {e}")
        raise RuntimeError(f"Research planning phase failed: {e}") from e


async def _generate_initial_queries(llm_service: Any, query: str) -> list[str]:
    """Generate diverse initial search queries for first iteration."""
    prompt = f"""Generate 3-5 diverse search queries for comprehensive research on: {query}

Create queries that:
1. Cover different aspects and perspectives
2. Use varied search strategies (specific terms, questions, broader concepts)
3. Target different information types (factual, analytical, recent developments)"""

    try:
        result = await _llm_structured_json(llm_service, prompt, DEFAULT_RESEARCH_PLANNING_LLM_CONFIG, _QUERIES_SCHEMA)
        return _normalize_search_queries(result.get("queries"), query)
    except (RuntimeError, ValueError, KeyError, json.JSONDecodeError) as e:
        # Match the graceful-degradation pattern used by every other phase
        # in this file — a transient LLM hiccup on the FIRST iteration
        # shouldn't fail the entire deep research run.
        logger.warning(f"Initial query generation failed, falling back to original query: {e}")
        return [query]


async def _generate_gap_targeted_queries(
    llm_service: Any,
    original_query: str,
    findings: list[dict[str, Any]],
    tried_queries: list[str],
    knowledge_gaps: list[str],
) -> list[str]:
    """Generate queries targeted at filling identified knowledge gaps."""
    findings_summary = "\n".join(
        [f"- {f.get('summary', str(f)[:BRIEF_LIMIT])}" for f in findings[-MAX_RECENT_QUERIES:]]
    )

    prompt = f"""Based on current research findings, generate 3 targeted search queries to fill knowledge gaps.

Original Query: {original_query}
Recent Findings:
{findings_summary}

Knowledge Gaps: {", ".join(knowledge_gaps) if knowledge_gaps else "None identified"}

Queries Already Tried: {", ".join(tried_queries[-MAX_RECENT_QUERIES:]) if tried_queries else "None"}

Generate specific, targeted queries that will fill the identified gaps. Avoid repeating previous queries."""

    try:
        result = await _llm_structured_json(llm_service, prompt, DEFAULT_RESEARCH_PLANNING_LLM_CONFIG, _QUERIES_SCHEMA)
        return _normalize_search_queries(result.get("queries"), f"{original_query} additional information")
    except (RuntimeError, ValueError, KeyError, json.JSONDecodeError) as e:
        logger.warning(f"Gap-targeted query generation failed: {e}")
        return [
            f"{original_query} missing details",
            f"{original_query} deeper analysis",
        ]


async def _gap_analysis_phase(llm_service: Any, state: ResearchState, query: str) -> dict[str, Any]:
    """AI-driven analysis to identify knowledge gaps and assess quality."""
    findings_summary = "\n".join(
        [f"- {f.get('summary', str(f)[:ANALYSIS_LIMIT])}" for f in state.all_findings[-MAX_RECENT_FINDINGS:]]
    )

    prompt = f"""Analyze research completeness and identify knowledge gaps.

Original Query: {query}
Current Findings ({len(state.all_findings)} total):
{findings_summary}

Queries Tried: {", ".join(state.search_queries_tried) if state.search_queries_tried else "None"}

Analyze what key information is missing to fully answer the query and rate \
current research quality (0.0-1.0)."""

    try:
        result = await _llm_structured_json(
            llm_service,
            prompt,
            DEFAULT_RESEARCH_REFLECTION_LLM_CONFIG,
            _GAP_ANALYSIS_SCHEMA,
            model_use_case="research_reflection",
        )
        result["quality_score"] = _require_score(result.get("quality_score"), field_name="quality_score")
        return result
    except (RuntimeError, ValueError, KeyError, json.JSONDecodeError) as e:
        logger.warning(f"Gap analysis failed: {e}")
        return {
            "knowledge_gaps": ["Additional research needed"],
            "quality_score": min(0.7, len(state.all_findings) * 0.1),  # More conservative
            "assessment_notes": f"Analysis failed: {e}",
        }


async def _quality_assessment_phase(
    llm_service: Any, state: ResearchState, query: str, quality_threshold: float
) -> dict[str, Any]:
    """AI-driven evaluation of research completeness and quality."""
    # Limit findings to avoid token limits while still providing representative sample
    max_findings_for_assessment = 15
    sampled_findings = (
        state.all_findings[-max_findings_for_assessment:]
        if len(state.all_findings) > max_findings_for_assessment
        else state.all_findings
    )
    findings_summary = "\n".join([f"- {f.get('summary', str(f)[:ANALYSIS_LIMIT])}" for f in sampled_findings])

    prompt = f"""Evaluate research quality and completeness for final assessment.

Original Query: {query}
Quality Threshold: {quality_threshold}
Total Findings: {len(state.all_findings)}
Iterations Completed: {state.iterations_completed}

Recent Findings (sample of {len(sampled_findings)} most recent):
{findings_summary}

Knowledge Gaps: {", ".join(state.knowledge_gaps) if state.knowledge_gaps else "None"}

Evaluate each dimension on a 0.0-1.0 scale:
1. Coverage: Does research address all aspects of the query?
2. Depth: Is information sufficiently detailed?
3. Reliability: Are findings consistent and credible?
4. Completeness: Can the query be confidently answered?

Set is_complete=true iff quality_score >= the threshold AND coverage_score is high."""

    try:
        result = await _llm_structured_json(
            llm_service,
            prompt,
            DEFAULT_RESEARCH_REFLECTION_LLM_CONFIG,
            _QUALITY_ASSESSMENT_SCHEMA,
            model_use_case="research_reflection",
        )
        for field in ("quality_score", "coverage_score", "depth_score", "reliability_score"):
            result[field] = _require_score(result.get(field), field_name=field)
        if not isinstance(result.get("is_complete"), bool):
            raise ValueError("is_complete must be a boolean")
        result["is_complete"] = result["is_complete"] and result["quality_score"] >= quality_threshold
        return result
    except (RuntimeError, ValueError, KeyError, json.JSONDecodeError) as e:
        logger.warning(f"Quality assessment failed: {e}")
        # More conservative fallback scoring
        fallback_score = min(state.current_quality_score, 0.6)  # Cap at 60% if assessment fails
        return {
            "quality_score": fallback_score,
            "coverage_score": fallback_score,
            "depth_score": fallback_score,
            "reliability_score": fallback_score,
            "is_complete": fallback_score >= quality_threshold,
            "assessment_reasoning": f"Assessment failed: {e}",
        }


async def _synthesize_final_response(
    llm_service: Any, state: ResearchState, query: str, include_citations: bool
) -> str:
    """AI-driven synthesis of all research findings into comprehensive response."""
    findings_summary = "\n".join(
        [f"Finding {i + 1}: {f.get('summary', str(f)[:SUMMARY_LIMIT])}" for i, f in enumerate(state.all_findings)]
    )

    prompt = f"""Synthesize comprehensive research findings into a well-structured response.

Original Research Query: {query}
Total Sources Analyzed: {len(state.all_findings)}
Research Iterations: {state.iterations_completed}
Final Quality Score: {state.current_quality_score:.2f}

Research Findings:
{findings_summary}

Knowledge Gaps Identified: {", ".join(state.knowledge_gaps) if state.knowledge_gaps else "None major"}

Create a comprehensive response that:
1. Directly answers the original research question
2. Synthesizes information from multiple sources
3. Highlights key insights and findings
4. Notes any limitations or remaining uncertainties
5. Provides clear, actionable conclusions

Structure: Start with executive summary, then key findings, then detailed analysis.
{"Include source citations where appropriate." if include_citations else ""}

Write in a professional, analytical tone suitable for business/research use."""

    try:
        logger.debug("Starting synthesis LLM call")

        # Use dedicated research synthesis config
        model = DEFAULT_RESEARCH_SYNTHESIS_LLM_CONFIG["model"]
        temperature = DEFAULT_RESEARCH_SYNTHESIS_LLM_CONFIG.get("temperature", 0.2)

        logger.debug(f"Using model: {model}, temperature: {temperature}")

        content_parts: list[str] = []
        async for chunk in await llm_service.create_chat_completion(
            messages=[{"role": "user", "content": prompt}],
            model=model,
            temperature=temperature,
            stream=True,
            tenant_id=get_tenant_id(),
            model_use_case="research_synthesis",
        ):
            if chunk and hasattr(chunk, "choices") and chunk.choices:
                delta = getattr(chunk.choices[0], "delta", None)
                if delta is not None:
                    text = getattr(delta, "content", None)
                    if isinstance(text, str):
                        content_parts.append(text)

        result = "".join(content_parts)
        logger.debug(f"Synthesis result length: {len(result) if result else 0}")

        if not result or result.strip() == "":
            logger.warning("Empty synthesis result, using fallback")
            return (
                f"Research on '{query}' completed with "
                f"{len(state.all_findings)} unique findings across "
                f"{state.iterations_completed} iterations. Quality score: "
                f"{state.current_quality_score:.1%}."
            )

        return result

    except (RuntimeError, ValueError, KeyError) as e:
        logger.error(f"Final synthesis failed: {e}", exc_info=True)
        return (
            f"Research on '{query}' completed with "
            f"{len(state.all_findings)} unique findings across "
            f"{state.iterations_completed} iterations. Quality score: "
            f"{state.current_quality_score:.1%}. Synthesis unavailable "
            "due to technical issue."
        )
