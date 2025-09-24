"""
Deep Research Tool

Comprehensive web research tool with iterative research and quality assessment.
Features parallel search execution, AI-driven gap analysis, and intelligent synthesis.
"""

import asyncio
import json
import re
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Any

from config.settings import (
    DEFAULT_AGENT_LLM_CONFIG,
    DEFAULT_ENABLE_PLANNING,
    DEFAULT_ENABLE_REASONING,
    DEFAULT_ENABLE_REFLECTION,
    MASTER_AGENT_NAME,
)
from framework import tool
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import DeepResearchOutcome
from framework.models.core_models import RetryConfig
from framework.models.enums import RetryStrategy
from framework.services import ServiceRegistry

from .search_web import search_web

logger = get_logger()

# Content processing constants
SUMMARY_LIMIT = 200
ANALYSIS_LIMIT = 150
BRIEF_LIMIT = 100
MAX_RECENT_FINDINGS = 10
MAX_RECENT_QUERIES = 5


# Utility functions to reduce code duplication
async def _parse_llm_json_response(
    llm_service: Any, prompt: str, config: dict[str, Any]
) -> dict[str, Any]:
    """
    Common function to handle LLM JSON responses with consistent error handling.

    Args:
        llm_service: The LLM service instance
        prompt: The prompt to send to the LLM
        config: LLM configuration dictionary (from config.py)

    Returns:
        Parsed JSON response as dictionary
    """
    try:
        logger.debug(
            f"Making LLM call with model: {config.get('model', 'gpt-4')}, temperature: {config.get('temperature', 0.3)}"
        )
        logger.debug(f"Prompt length: {len(prompt)} characters")

        response = await llm_service.create_completion(
            messages=[{"role": "user", "content": prompt}],
            model=config.get("model", "gpt-4"),
            temperature=config.get("temperature", 0.3),
        )

        content = response.choices[0].message.content
        logger.debug(f"LLM response length: {len(content) if content else 0}")

        if not content:
            logger.warning("Empty LLM response")
            raise ValueError("Empty LLM response")

        # Clean up the response to extract JSON
        json_content = content.strip()

        # Look for JSON block markers and extract content between them
        if "```json" in json_content.lower():
            start_marker = json_content.lower().find("```json") + 7
            end_marker = json_content.find("```", start_marker)
            if end_marker != -1:
                json_content = json_content[start_marker:end_marker].strip()
            else:
                json_content = json_content[start_marker:].strip()
        elif "```" in json_content:
            start_marker = json_content.find("```") + 3
            end_marker = json_content.find("```", start_marker)
            if end_marker != -1:
                json_content = json_content[start_marker:end_marker].strip()
            else:
                json_content = json_content[start_marker:].strip()

        # Remove any leading text before the JSON starts
        if "{" in json_content:
            json_start = json_content.find("{")
            json_content = json_content[json_start:]

        # Try to find complete JSON by looking for matching braces
        if json_content.startswith("{"):
            brace_count = 0
            json_end = 0
            for i, char in enumerate(json_content):
                if char == "{":
                    brace_count += 1
                elif char == "}":
                    brace_count -= 1
                    if brace_count == 0:
                        json_end = i + 1
                        break

            if json_end > 0:
                json_content = json_content[:json_end]

        json_content = json_content.strip()
        logger.debug(f"Extracted JSON content: {json_content[:200]}...")

        if not json_content:
            logger.warning("No JSON content found after extraction")
            raise ValueError("No JSON content found after extraction")

        return json.loads(json_content)

    except json.JSONDecodeError as e:
        logger.warning(
            f"JSON parsing failed: {e}. Content was: {content[:500] if 'content' in locals() else 'No content'}"
        )
        raise
    except Exception as e:
        logger.warning(f"LLM call failed: {e}")
        raise


@dataclass
class ResearchState:
    """Manages the state of an ongoing research session."""

    query: str
    iterations_completed: int = 0
    max_iterations: int = DEFAULT_AGENT_LLM_CONFIG.get("max_iterations", 3)
    quality_threshold: float = DEFAULT_AGENT_LLM_CONFIG.get("quality_threshold", 0.6)

    # Research data
    all_findings: list[dict[str, Any]] = field(default_factory=list)
    search_queries_tried: list[str] = field(default_factory=list)
    knowledge_gaps: list[str] = field(default_factory=list)
    current_quality_score: float = 0.0

    # Phase flags
    use_planning: bool = DEFAULT_ENABLE_PLANNING
    use_reasoning: bool = DEFAULT_ENABLE_REASONING
    use_reflection: bool = DEFAULT_ENABLE_REFLECTION

    # Cognitive phase results
    research_plan: dict[str, Any] | None = None
    gap_analysis: dict[str, Any] | None = None
    completion_assessment: dict[str, Any] | None = None


@tool(
    agent=MASTER_AGENT_NAME,
    tags=["research", "web", "analysis"],
    group="Research & Analysis",
    icon="document_magnifying_glass",
    retry_config=RetryConfig(strategy=RetryStrategy.NONE, max_retries=0),
)
async def deep_research(
    query: str,
    max_iterations: int = DEFAULT_AGENT_LLM_CONFIG.get("max_iterations", 3),
    quality_threshold: float = DEFAULT_AGENT_LLM_CONFIG.get(
        "quality_threshold", 0.6
    ),  # Lowered from 0.8 for more iterations
    sources_per_iteration: int = DEFAULT_AGENT_LLM_CONFIG.get(
        "sources_per_iteration", 3
    ),
    # Optional cognitive phases
    use_planning: bool = DEFAULT_ENABLE_PLANNING,  # Strategic research planning
    use_reasoning: bool = DEFAULT_ENABLE_REASONING,  # Gap analysis and reasoning
    use_reflection: bool = DEFAULT_ENABLE_REFLECTION,  # Quality evaluation and completion assessment
    # Advanced options
    include_citations: bool = True,  # Include source citations
    # Framework-injected context (automatically injected by base_tool.py)
    **kwargs,  # Contains: conversation_id, message_id, invoking_agent_call_id, llm_tool_call_id, invoking_agent_name
) -> AsyncGenerator[Any, None]:
    """
    Performs comprehensive iterative web research with AI-driven cognitive phases.

    Call this tool when you need to perform a deep research on a complex topic. This tool is good for providing a comprehensive survey and deep analysis of a topic or niche answers that are hard to find with single search. You can also use this tool to gain large amount of context information.

    This tool implements a sophisticated 5-phase research process:

    1. **Strategic Planning** (optional) - AI generates diverse search strategies tailored to the query
    2. **Web Research Execution** - Enhanced search with quality filtering and metadata extraction
    3. **Gap Analysis** (optional) - AI identifies missing information and contradictions
    4. **Quality Assessment** (optional) - AI evaluates research completeness and confidence
    5. **Synthesis & Citation** - AI combines findings into comprehensive, well-cited responses

    Args:
        query (str): The research question or topic to investigate thoroughly
        max_iterations (int, optional): Maximum research cycles (1-5). Defaults to 3.
        quality_threshold (float, optional): Minimum quality score for completion (0.0-1.0). Defaults to 0.8.
        sources_per_iteration (int, optional): Number of sources to gather per iteration. Defaults to 3.

        use_planning (bool, optional): Enable AI-driven strategic research planning. Defaults to True.
        use_reasoning (bool, optional): Enable AI-driven gap analysis and insight extraction. Defaults to True.
        use_reflection (bool, optional): Enable AI-driven quality assessment and completion evaluation. Defaults to True.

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
    # Extract framework-injected context from kwargs
    conversation_id = kwargs.get("conversation_id")

    logger.info(
        f"Starting deep research: query='{query[:50]}...', max_iterations={max_iterations}"
    )

    # Validate parameters
    if not query or not query.strip():
        raise ValueError("Query cannot be empty")
    if not 1 <= max_iterations <= 10:
        raise ValueError("max_iterations must be between 1 and 10")
    if not 0.0 <= quality_threshold <= 1.0:
        raise ValueError("quality_threshold must be between 0.0 and 1.0")
    if not 1 <= sources_per_iteration <= 10:
        raise ValueError("sources_per_iteration must be between 1 and 10")

    # Initialize research state
    state = ResearchState(
        query=query,
        max_iterations=max_iterations,
        quality_threshold=quality_threshold,
        use_planning=use_planning,
        use_reasoning=use_reasoning,
        use_reflection=use_reflection,
    )

    # Initialize LLM service
    llm_service = ServiceRegistry.get("llm_service")
    if not llm_service:
        raise Exception("LLM service not available")

    try:

        # Phase 1: Strategic Planning (Optional)
        if use_planning:
            logger.info("Starting planning phase...")
            try:
                state.research_plan = await _planning_phase(llm_service, query)
                strategies_count = len(state.research_plan.get("search_strategies", []))
                logger.info(
                    f"Research strategy developed with {strategies_count} search approaches"
                )
            except Exception as e:
                logger.warning(f"Planning phase failed: {e}. Using fallback strategy.")
                state.research_plan = None

        # Phase 2: Iterative Research with Gap Analysis
        logger.info(f"Starting main research loop (max_iterations={max_iterations})")
        is_complete = False  # Initialize completion flag
        for iteration in range(max_iterations):
            state.iterations_completed = iteration + 1
            logger.info(
                f"Starting iteration {state.iterations_completed}/{max_iterations}"
            )

            # Generate intelligent search queries based on planning and previous findings
            logger.info(
                f"Generating search queries for iteration {state.iterations_completed}"
            )
            if state.research_plan and state.research_plan.get("search_strategies"):
                # Use AI-generated search strategies from planning phase
                search_queries = state.research_plan["search_strategies"][
                    :sources_per_iteration
                ]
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

            logger.info(
                f"Generated {len(search_queries)} search queries: {search_queries}"
            )

            # Execute searches in parallel for this iteration
            # Prepare all search tasks
            search_tasks = []
            limited_queries = search_queries[:sources_per_iteration]

            for i, search_query in enumerate(limited_queries):
                logger.info(f"Preparing search task for: {search_query}")
                task = search_web(
                    query=search_query,
                    num_results=DEFAULT_AGENT_LLM_CONFIG.get(
                        "sources_per_iteration", 3
                    ),
                    include_metadata=True,
                )
                search_tasks.append((search_query, task))

            # Execute all searches in parallel
            logger.info(
                f"Starting {len(search_tasks)} parallel searches for iteration {state.iterations_completed}"
            )
            all_search_results = await asyncio.gather(
                *[task for _, task in search_tasks], return_exceptions=True
            )
            logger.info(
                f"Completed parallel searches for iteration {state.iterations_completed}"
            )

            # Track URLs across all results to avoid duplicates
            existing_urls = set()
            for existing_finding in state.all_findings:
                existing_metadata = existing_finding.get("metadata", {})
                if "source_urls" in existing_metadata:
                    existing_urls.update(existing_metadata["source_urls"])

            # Process all search results together
            iteration_results_count = 0
            iteration_source_urls = []
            iteration_total_word_count = 0

            for i, (search_query, search_results) in enumerate(
                zip(
                    [query for query, _ in search_tasks],
                    all_search_results,
                    strict=False,
                )
            ):
                state.search_queries_tried.append(search_query)

                # Handle search exceptions
                if isinstance(search_results, Exception):
                    logger.warning(
                        f"Search failed for query '{search_query}': {search_results}"
                    )
                    continue

                query_results_count = 0
                query_source_urls = []
                query_total_word_count = 0

                if search_results.get("results"):
                    for rank, result in enumerate(search_results["results"]):
                        # Handle both simple string results and metadata-enhanced results
                        if isinstance(result, dict):
                            content = result.get("content", str(result))
                            metadata = result.get("metadata", {})
                            result_rank = metadata.get("result_rank", rank + 1)

                            # Extract URLs and other metadata
                            current_urls = []
                            if "source_urls" in metadata:
                                current_urls = metadata["source_urls"]
                                query_source_urls.extend(current_urls)
                            word_count = metadata.get(
                                "word_count", len(content.split())
                            )
                            query_total_word_count += word_count
                        else:
                            content = str(result)
                            metadata = {}
                            result_rank = rank + 1

                            # Extract URLs from text content using regex
                            url_pattern = r'https?://[^\s<>"{}|\\^`\[\]]+'
                            current_urls = re.findall(url_pattern, content)
                            query_source_urls.extend(current_urls)
                            query_total_word_count += len(content.split())

                        # Check for duplicates based on URLs or content similarity
                        is_duplicate = False
                        if current_urls:
                            # Check if any URL already exists
                            for url in current_urls:
                                if url in existing_urls:
                                    is_duplicate = True
                                    logger.debug(f"Skipping duplicate URL: {url}")
                                    break
                        else:
                            # Check content similarity for results without URLs
                            content_snippet = content[:100].lower()
                            for existing_finding in state.all_findings:
                                existing_snippet = existing_finding.get("content", "")[
                                    :100
                                ].lower()
                                if (
                                    content_snippet
                                    and existing_snippet
                                    and content_snippet == existing_snippet
                                ):
                                    is_duplicate = True
                                    logger.debug("Skipping duplicate content")
                                    break

                        if not is_duplicate:
                            finding = {
                                "content": content,
                                "summary": (
                                    content[:SUMMARY_LIMIT] + "..."
                                    if len(content) > SUMMARY_LIMIT
                                    else content
                                ),
                                "search_query": search_query,
                                "iteration": state.iterations_completed,
                                "result_rank": result_rank,  # Use Perplexity's AI ranking
                                "metadata": metadata,
                            }
                            state.all_findings.append(finding)
                            query_results_count += 1

                            # Add URLs to existing set
                            existing_urls.update(current_urls)
                        else:
                            logger.debug(
                                f"Skipped duplicate result from query: {search_query}"
                            )

                # Accumulate iteration totals
                iteration_results_count += query_results_count
                iteration_source_urls.extend(query_source_urls)
                iteration_total_word_count += query_total_word_count

                logger.info(
                    f"Query '{search_query}' returned {query_results_count} unique results"
                )

            # Report overall iteration completion
            logger.info(
                f"Parallel search iteration {state.iterations_completed} completed: {iteration_results_count} total unique results from {len(limited_queries)} queries"
            )

            # Create rich completion message with overall iteration details
            completion_message = f"Found {iteration_results_count} unique sources across {len(limited_queries)} parallel searches"
            if iteration_source_urls:
                unique_urls = list(
                    dict.fromkeys(iteration_source_urls)
                )  # Remove duplicates while preserving order
                if len(unique_urls) <= 3:
                    completion_message += f" from: {', '.join(unique_urls)}"
                else:
                    completion_message += f" from {len(unique_urls)} websites"
                    # Add top domains for preview
                    domains = [
                        url.split("/")[2] if "/" in url else url
                        for url in unique_urls[:3]
                    ]
                    completion_message += f" including {', '.join(domains)}"

            # Enhanced metadata for frontend display
            progress_metadata = {
                "results_count": iteration_results_count,
                "parallel_queries": len(limited_queries),
                "source_urls": iteration_source_urls[
                    :8
                ],  # Limit to first 8 URLs for display
                "unique_domains": list(
                    set(
                        [
                            url.split("/")[2] if "/" in url else url
                            for url in iteration_source_urls[:15]
                        ]
                    )
                ),
                "total_word_count": iteration_total_word_count,
                "search_iteration": state.iterations_completed,
                "total_searches_in_iteration": len(limited_queries),
                "quality_indicator": (
                    "high"
                    if iteration_results_count >= 4
                    else "medium" if iteration_results_count >= 2 else "low"
                ),
                "ui_hint": "expandable_source_list",
                "search_mode": "parallel",
            }

            # Phase 3: Gap Analysis - Analyze findings and identify gaps
            if use_reasoning:

                try:
                    gap_analysis = await _gap_analysis_phase(llm_service, state, query)

                    # Update state with gap analysis results
                    state.knowledge_gaps = gap_analysis.get("knowledge_gaps", [])
                    state.current_quality_score = gap_analysis.get(
                        "quality_score", state.current_quality_score
                    )
                    logger.info(
                        f"Gap analysis completed: {len(state.knowledge_gaps)} gaps identified"
                    )
                except Exception as e:
                    logger.warning(f"Gap analysis failed: {e}")
                    # Fallback quality calculation - more conservative
                    # Base score on unique findings, iteration progress, and reasonable thresholds
                    unique_findings_score = min(
                        0.6, len(state.all_findings) / 10.0
                    )  # Max 60% from quantity alone
                    iteration_progress = (
                        state.iterations_completed / state.max_iterations * 0.4
                    )  # Max 40% from progress
                    state.current_quality_score = (
                        unique_findings_score + iteration_progress
                    )
            else:
                # Simple quality check fallback based on findings count - more conservative
                unique_findings_score = min(
                    0.6, len(state.all_findings) / 10.0
                )  # Max 60% from quantity
                iteration_progress = (
                    state.iterations_completed / state.max_iterations * 0.4
                )  # Max 40% from progress
                state.current_quality_score = unique_findings_score + iteration_progress

            # Phase 4: Quality Assessment - Evaluate research completeness
            if use_reflection:
                try:
                    completion_assessment = await _quality_assessment_phase(
                        llm_service, state, query, quality_threshold
                    )

                    # Update state with quality assessment
                    state.current_quality_score = completion_assessment.get(
                        "quality_score", state.current_quality_score
                    )
                    is_complete = completion_assessment.get(
                        "is_complete", state.current_quality_score >= quality_threshold
                    )
                    logger.info(
                        f"Quality assessment: {state.current_quality_score:.1%} quality, {'complete' if is_complete else 'continuing'}"
                    )
                except Exception as e:
                    logger.warning(f"Quality assessment failed: {e}")
                    # Fallback completion check
                    is_complete = state.current_quality_score >= quality_threshold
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
        logger.info(
            f"Starting synthesis phase with {len(state.all_findings)} findings..."
        )

        try:
            # Create AI-enhanced research outcome
            summary = await _synthesize_final_response(
                llm_service, state, query, include_citations
            )
            logger.info(f"Synthesis completed: {len(summary.split())} words generated")
        except Exception as e:
            logger.warning(f"Synthesis failed: {e}")
            # Fallback synthesis
            summary = f"Research on '{query}' completed with {len(state.all_findings)} findings across {state.iterations_completed} iterations. Quality score: {state.current_quality_score:.1%}. Manual analysis required due to synthesis error."

        # Ensure we have a summary
        if not summary or summary.strip() == "":
            summary = f"Research completed for query: '{query}'. Found {len(state.all_findings)} sources across {state.iterations_completed} iterations with {state.current_quality_score:.1%} confidence."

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
                }
                for f in state.all_findings
            ],
            citations=(
                []
                if not include_citations
                else [
                    f"Source {i+1}: Search for '{f.get('search_query', 'query')}' (Rank: {f.get('result_rank', 0)+1})"
                    for i, f in enumerate(state.all_findings)
                ]
            ),
            confidence_score=state.current_quality_score,
            iterations_used=state.iterations_completed,
            search_queries_tried=state.search_queries_tried,
            knowledge_gaps_identified=state.knowledge_gaps,
            research_metadata={
                "total_findings": len(state.all_findings),
                "completion_reason": (
                    "quality_threshold_met" if is_complete else "max_iterations_reached"
                ),
                "cognitive_phases_used": {
                    "planning": use_planning and state.research_plan is not None,
                    "reasoning": use_reasoning,
                    "reflection": use_reflection,
                },
                "average_result_rank": (
                    sum(f.get("result_rank", 0) for f in state.all_findings)
                    / len(state.all_findings)
                    if state.all_findings
                    else 0.0
                ),
            },
        )

        # Convert to JSON-serializable format and yield
        logger.info(
            f"Research completed: {len(research_outcome.summary)} character summary, {len(state.all_findings)} sources"
        )
        yield research_outcome.model_dump(mode="json", exclude_none=True)

    except Exception as e:
        logger.error(f"Deep research failed: {str(e)}", exc_info=True)

        # Even if there's an error, try to yield any results we found
        if "state" in locals() and state.all_findings:
            logger.info(
                f"Yielding partial results: {len(state.all_findings)} sources found before error"
            )
            try:
                fallback_outcome = DeepResearchOutcome(
                    summary=f"Research partially completed for '{query}' before error: {str(e)}. Found {len(state.all_findings)} sources.",
                    detailed_findings=[
                        f"[Partial] {f.get('summary', str(f)[:200])}"
                        for f in state.all_findings
                    ],
                    sources=[
                        {
                            "content": f.get("content", ""),
                            "query_used": f.get("search_query", ""),
                            "result_rank": f.get("result_rank", 0),
                            "iteration": f.get("iteration", 0),
                        }
                        for f in state.all_findings
                    ],
                    citations=[],
                    confidence_score=0.3,  # Low confidence due to error
                    iterations_used=state.iterations_completed,
                    search_queries_tried=state.search_queries_tried,
                    knowledge_gaps_identified=[],
                    research_metadata={
                        "total_findings": len(state.all_findings),
                        "completion_reason": "error_occurred",
                        "error": str(e),
                    },
                )
                yield fallback_outcome.model_dump(mode="json", exclude_none=True)
            except Exception as fallback_error:
                logger.error(f"Failed to yield partial results: {fallback_error}")

        raise


# Set custom timeout for deep research (30 minutes)
deep_research.timeout = 1800.0


# HELPER FUNCTIONS


async def _planning_phase(llm_service: Any, query: str) -> dict[str, Any]:
    """Execute strategic research planning phase."""
    planning_prompt = f"""You are a strategic research planner. Analyze this research question and create a comprehensive search strategy.

Research Question: {query}

Generate a strategic research plan that includes:
1. Multiple diverse search query variations that approach the topic from different angles
2. Key information areas to investigate
3. Potential sources and domains to prioritize
4. Research methodology considerations

Return your response as JSON with this structure:
{{
    "search_strategies": ["query1", "query2", "query3"],
    "information_areas": ["area1", "area2"],
    "priority_sources": ["source_type1", "source_type2"],
    "methodology_notes": "research approach description"
}}"""

    try:
        logger.debug("Starting planning phase LLM call")
        # Use basic config for planning
        planning_config = {
            "model": DEFAULT_AGENT_LLM_CONFIG.get("model", "gpt-4o"),
            "temperature": 0.3,
        }
        result = await _parse_llm_json_response(
            llm_service, planning_prompt, planning_config
        )
        logger.debug(f"Planning phase result: {result}")
        return result
    except Exception as e:
        logger.warning(f"Planning phase failed: {e}. Using fallback strategy.")
        return {
            "search_strategies": [query, f"best {query}", f"{query} 2025 guide"],
            "information_areas": ["basic_information", "examples", "applications"],
            "priority_sources": ["authoritative", "recent"],
            "methodology_notes": "Fallback strategy due to planning phase failure",
        }


async def _generate_initial_queries(llm_service: Any, query: str) -> list[str]:
    """Generate diverse initial search queries for first iteration."""
    prompt = f"""Generate 3-5 diverse search queries for comprehensive research on: {query}

Create queries that:
1. Cover different aspects and perspectives
2. Use varied search strategies (specific terms, questions, broader concepts)
3. Target different information types (factual, analytical, recent developments)

Return JSON: {{"queries": ["query1", "query2", "query3"]}}"""

    try:
        logger.debug("Starting initial query generation LLM call")
        # Use basic config for query generation
        query_config = {
            "model": DEFAULT_AGENT_LLM_CONFIG.get("model", "gpt-4o"),
            "temperature": 0.3,
        }
        result = await _parse_llm_json_response(llm_service, prompt, query_config)
        return result.get("queries", [query])
    except Exception as e:
        logger.warning(f"Initial query generation failed: {e}")
        # Better diverse fallback queries
        base_terms = query.split()[:3]  # Take first 3 words
        if len(base_terms) >= 2:
            return [
                query,  # Original query
                f"{' '.join(base_terms)} best options",  # Different approach
                f"{' '.join(base_terms)} recommendations 2025",  # Year-specific
            ]
        else:
            return [query, f"best {query}", f"{query} recommendations"]


async def _generate_gap_targeted_queries(
    llm_service: Any,
    original_query: str,
    findings: list[dict[str, Any]],
    tried_queries: list[str],
    knowledge_gaps: list[str],
) -> list[str]:
    """Generate queries targeted at filling identified knowledge gaps."""
    findings_summary = "\n".join(
        [
            f"- {f.get('summary', str(f)[:BRIEF_LIMIT])}"
            for f in findings[-MAX_RECENT_QUERIES:]
        ]
    )

    prompt = f"""Based on current research findings, generate 3 targeted search queries to fill knowledge gaps.

Original Query: {original_query}
Recent Findings:
{findings_summary}

Knowledge Gaps: {', '.join(knowledge_gaps) if knowledge_gaps else 'None identified'}

Queries Already Tried: {', '.join(tried_queries[-MAX_RECENT_QUERIES:]) if tried_queries else 'None'}

Generate specific, targeted queries that will fill the identified gaps. Avoid repeating previous queries.

Return JSON: {{"queries": ["query1", "query2", "query3"]}}"""

    try:
        logger.debug("Starting gap-targeted query generation LLM call")
        # Use basic config for gap-targeted queries
        reasoning_config = {
            "model": DEFAULT_AGENT_LLM_CONFIG.get("model", "gpt-4o"),
            "temperature": 0.3,
        }
        result = await _parse_llm_json_response(llm_service, prompt, reasoning_config)
        return result.get("queries", [f"{original_query} additional information"])
    except Exception as e:
        logger.warning(f"Gap-targeted query generation failed: {e}")
        return [
            f"{original_query} missing details",
            f"{original_query} deeper analysis",
        ]


async def _gap_analysis_phase(
    llm_service: Any, state: ResearchState, query: str
) -> dict[str, Any]:
    """AI-driven analysis to identify knowledge gaps and assess quality."""
    findings_summary = "\n".join(
        [
            f"- {f.get('summary', str(f)[:ANALYSIS_LIMIT])}"
            for f in state.all_findings[-MAX_RECENT_FINDINGS:]
        ]
    )

    prompt = f"""Analyze research completeness and identify knowledge gaps.

Original Query: {query}
Current Findings ({len(state.all_findings)} total):
{findings_summary}

Queries Tried: {', '.join(state.search_queries_tried) if state.search_queries_tried else 'None'}

Analyze what key information is missing to fully answer the query and rate current research quality.

Return JSON:
{{
    "knowledge_gaps": ["gap1", "gap2"],
    "quality_score": 0.75,
    "assessment_notes": "Brief explanation"
}}"""

    try:
        logger.debug("Starting gap analysis LLM call")
        # Use basic config for gap analysis
        reasoning_config = {
            "model": DEFAULT_AGENT_LLM_CONFIG.get("model", "gpt-4o"),
            "temperature": 0.3,
        }
        result = await _parse_llm_json_response(llm_service, prompt, reasoning_config)
        logger.debug(f"Gap analysis result: {result}")
        return result
    except Exception as e:
        logger.warning(f"Gap analysis failed: {e}")
        return {
            "knowledge_gaps": ["Additional research needed"],
            "quality_score": min(
                0.7, len(state.all_findings) * 0.1
            ),  # More conservative
            "assessment_notes": f"Analysis failed: {e}",
        }


async def _quality_assessment_phase(
    llm_service: Any, state: ResearchState, query: str, quality_threshold: float
) -> dict[str, Any]:
    """AI-driven evaluation of research completeness and quality."""
    findings_summary = "\n".join(
        [f"- {f.get('summary', str(f)[:ANALYSIS_LIMIT])}" for f in state.all_findings]
    )

    prompt = f"""Evaluate research quality and completeness for final assessment.

Original Query: {query}
Quality Threshold: {quality_threshold}
Total Findings: {len(state.all_findings)}
Iterations Completed: {state.iterations_completed}

All Findings:
{findings_summary}

Knowledge Gaps: {', '.join(state.knowledge_gaps) if state.knowledge_gaps else 'None'}

Evaluate on 0.0-1.0 scale:
1. Coverage: Does research address all aspects of the query?
2. Depth: Is information sufficiently detailed?
3. Reliability: Are findings consistent and credible?
4. Completeness: Can the query be confidently answered?

Return JSON:
{{
    "quality_score": 0.85,
    "coverage_score": 0.9,
    "depth_score": 0.8,
    "reliability_score": 0.9,
    "is_complete": true,
    "assessment_reasoning": "Detailed explanation"
}}"""

    try:
        logger.debug("Starting quality assessment LLM call")
        # Use basic config for quality assessment
        reflection_config = {
            "model": DEFAULT_AGENT_LLM_CONFIG.get("model", "gpt-4o"),
            "temperature": 0.2,
        }
        result = await _parse_llm_json_response(llm_service, prompt, reflection_config)
        logger.debug(f"Quality assessment result: {result}")
        return result
    except Exception as e:
        logger.warning(f"Quality assessment failed: {e}")
        # More conservative fallback scoring
        fallback_score = min(
            state.current_quality_score, 0.6
        )  # Cap at 60% if assessment fails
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
        [
            f"Finding {i+1}: {f.get('summary', str(f)[:SUMMARY_LIMIT])}"
            for i, f in enumerate(state.all_findings)
        ]
    )

    prompt = f"""Synthesize comprehensive research findings into a well-structured response.

Original Research Query: {query}
Total Sources Analyzed: {len(state.all_findings)}
Research Iterations: {state.iterations_completed}
Final Quality Score: {state.current_quality_score:.2f}

Research Findings:
{findings_summary}

Knowledge Gaps Identified: {', '.join(state.knowledge_gaps) if state.knowledge_gaps else 'None major'}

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

        # Robust config handling
        synthesis_config = DEFAULT_AGENT_LLM_CONFIG.get("synthesis_llm_config", {})
        model = (
            synthesis_config.get("model")
            if isinstance(synthesis_config, dict)
            else DEFAULT_AGENT_LLM_CONFIG.get("model", "gpt-4o")
        )
        temperature = (
            synthesis_config.get("temperature")
            if isinstance(synthesis_config, dict)
            else 0.2
        )

        logger.debug(f"Using model: {model}, temperature: {temperature}")

        response = await llm_service.create_completion(
            messages=[{"role": "user", "content": prompt}],
            model=model,
            temperature=temperature,
        )

        result = response.choices[0].message.content
        logger.debug(f"Synthesis result length: {len(result) if result else 0}")

        if not result or result.strip() == "":
            logger.warning("Empty synthesis result, using fallback")
            return f"Research on '{query}' completed with {len(state.all_findings)} unique findings across {state.iterations_completed} iterations. Quality score: {state.current_quality_score:.1%}."

        return result

    except Exception as e:
        logger.error(f"Final synthesis failed: {e}", exc_info=True)
        return f"Research on '{query}' completed with {len(state.all_findings)} unique findings across {state.iterations_completed} iterations. Quality score: {state.current_quality_score:.1%}. Synthesis unavailable due to technical issue."
