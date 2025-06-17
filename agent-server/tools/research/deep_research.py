"""
Deep Research Tool

Comprehensive web research tool with iterative research and quality assessment.
Uses tool progress streaming for real-time user feedback.
"""

import json
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, AsyncGenerator
from dataclasses import dataclass

from framework import tool
from framework.models.agent_models import ResearchOutcome
from framework.models.tool_models import RetryConfig, RetryStrategy
from framework.models.enums import UniversalStatus as PhaseStatus, VisualTreatment
from framework.streaming.tool_streaming import ToolProgress
from framework.streaming.enhanced_logger import get_logger
from core.config import (
    DEFAULT_RESEARCH_MAX_ITERATIONS,
    DEFAULT_RESEARCH_QUALITY_THRESHOLD,
    DEFAULT_RESEARCH_SOURCES_PER_ITERATION,
    DEFAULT_RESEARCH_PLANNING_LLM_CONFIG,
    DEFAULT_RESEARCH_REASONING_LLM_CONFIG,
    DEFAULT_RESEARCH_REFLECTION_LLM_CONFIG,
    DEFAULT_RESEARCH_SYNTHESIS_LLM_CONFIG
)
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
async def _parse_llm_json_response(llm_service: Any, prompt: str, config: Dict[str, Any]) -> Dict[str, Any]:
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
        logger.debug(f"Making LLM call with model: {config.get('model', 'gpt-4')}, temperature: {config.get('temperature', 0.3)}")
        logger.debug(f"Prompt length: {len(prompt)} characters")
        
        response = await llm_service.create_completion(
            messages=[{"role": "user", "content": prompt}],
            model=config.get("model", "gpt-4"),
            temperature=config.get("temperature", 0.3)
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
        logger.warning(f"JSON parsing failed: {e}. Content was: {content[:500] if 'content' in locals() else 'No content'}")
        raise
    except Exception as e:
        logger.warning(f"LLM call failed: {e}")
        raise

@dataclass
class ResearchState:
    """Manages the state of an ongoing research session."""
    query: str
    iterations_completed: int = 0
    max_iterations: int = DEFAULT_RESEARCH_MAX_ITERATIONS
    quality_threshold: float = DEFAULT_RESEARCH_QUALITY_THRESHOLD
    
    # Research data
    all_findings: List[Dict[str, Any]] = None
    search_queries_tried: List[str] = None
    knowledge_gaps: List[str] = None
    current_quality_score: float = 0.0
    
    # Phase flags
    use_planning: bool = True
    use_reasoning: bool = True
    use_reflection: bool = True
    
    # Cognitive phase results
    research_plan: Optional[Dict[str, Any]] = None
    gap_analysis: Optional[Dict[str, Any]] = None
    completion_assessment: Optional[Dict[str, Any]] = None
    
    def __post_init__(self):
        if self.all_findings is None:
            self.all_findings = []
        if self.search_queries_tried is None:
            self.search_queries_tried = []
        if self.knowledge_gaps is None:
            self.knowledge_gaps = []

examples = [
        {
            "description": "Financial earnings analysis with comprehensive research",
            "input": {"query": "Tesla Q4 2024 earnings analysis", "max_iterations": 3, "use_planning": True},
            "output": {"summary": "Tesla reported strong Q4 2024 results with...", "confidence_score": 0.89}
        },
        {
            "description": "Technical research with comprehensive analysis",
            "input": {"query": "GraphQL vs REST API performance", "max_iterations": 2},
            "output": {"summary": "Technical comparison shows GraphQL advantages in...", "confidence_score": 0.82}
        },
        {
            "description": "Fast research with minimal cognitive phases",
            "input": {"query": "Apple stock price today", "use_planning": False, "use_reasoning": False, "max_iterations": 1},
            "output": {"summary": "Apple (AAPL) is currently trading at...", "confidence_score": 0.75}
        }
    ]

@tool(
    agent="MasterAgent",
    tags=["research", "web", "analysis"],
    group="Research & Analysis",
    icon="search",
    examples=examples,
    retry_config=RetryConfig(
        strategy=RetryStrategy.NONE,
        max_retries=0  # Disable retries for deep research to avoid timeout issues
    )
)
async def deep_research(
    query: str,
    max_iterations: int = DEFAULT_RESEARCH_MAX_ITERATIONS,
    quality_threshold: float = 0.6,  # Lowered from 0.8 for more iterations
    sources_per_iteration: int = DEFAULT_RESEARCH_SOURCES_PER_ITERATION,
    
    # Optional cognitive phases
    use_planning: bool = True,     # Strategic research planning
    use_reasoning: bool = True,     # Gap analysis and reasoning
    use_reflection: bool = True,   # Quality evaluation and completion assessment
    
    # Advanced options
    include_citations: bool = True,          # Include source citations
    
    # Framework-injected context (automatically injected by base_tool.py)
    **kwargs  # Contains: conversation_id, message_id, invoking_agent_call_id, llm_tool_call_id, invoking_agent_name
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
    conversation_id = kwargs.get('conversation_id')
    message_id = kwargs.get('message_id') 
    invoking_agent_call_id = kwargs.get('invoking_agent_call_id')
    llm_tool_call_id = kwargs.get('llm_tool_call_id')
    invoking_agent_name = kwargs.get('invoking_agent_name')
    
    logger.info(f"DEEP_RESEARCH FUNCTION START: query={query[:50]}, max_iterations={max_iterations}, conversation_id={conversation_id}")
    logger.info(f"DEEP_RESEARCH: Tool timeout should be {getattr(deep_research, 'timeout', 'NOT SET')}")
    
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
        use_reflection=use_reflection
    )
    
    # Initialize LLM service
    llm_service = ServiceRegistry.get('llm_service')
    if not llm_service:
        raise Exception("LLM service not available")
    
    logger.info(f"DEEP_RESEARCH: LLM service obtained successfully")
    
    try:
        logger.info(f"DEEP_RESEARCH: Starting main execution for query: {query[:50]}...")
        
        # Phase 1: Strategic Planning (Optional)
        if use_planning:
            logger.info(f"Starting planning phase...")
            yield ToolProgress.start("planning", "Analyzing research question and generating search strategies...", visual=VisualTreatment.ACTIVE)
            
            try:
                state.research_plan = await _planning_phase(llm_service, query)
                strategies_count = len(state.research_plan.get("search_strategies", []))
                yield ToolProgress.complete("planning", f"Research strategy developed ({strategies_count} search approaches)", metadata={"strategies_generated": strategies_count,
                                           "planning_approach": "ai_strategic",
                                           "ui_hint": "expandable_strategy_list"}, duration_ms=2100, visual=VisualTreatment.SUCCESS)
            except Exception as e:
                logger.warning(f"Planning phase failed: {e}. Using fallback strategy.")
                state.research_plan = None
                yield ToolProgress.fail("planning", f"Planning failed, using fallback strategy", error=str(e), visual=VisualTreatment.ERROR)
        
        # Phase 2: Iterative Research with Gap Analysis
        logger.info(f"Starting main research loop (max_iterations={max_iterations})")
        is_complete = False  # Initialize completion flag
        for iteration in range(max_iterations):
            state.iterations_completed = iteration + 1
            
            logger.info(f"DEEP_RESEARCH: Starting iteration {state.iterations_completed}/{max_iterations}")
            
            research_progress = ToolProgress.iteration("research", state.iterations_completed, max_iterations, 
                                       f"Research in progress", PhaseStatus.RUNNING, visual=VisualTreatment.ACTIVE)
            research_progress.phase_name = "Research in progress"  # Override auto-generated name
            yield research_progress
            
            # Generate intelligent search queries based on planning and previous findings
            logger.info(f"Generating search queries for iteration {state.iterations_completed}")
            if state.research_plan and state.research_plan.get("search_strategies"):
                # Use AI-generated search strategies from planning phase
                search_queries = state.research_plan["search_strategies"][:sources_per_iteration]
            elif iteration == 0:
                # First iteration: generate diverse initial queries
                search_queries = await _generate_initial_queries(llm_service, query)
            else:
                # Subsequent iterations: generate gap-targeted queries based on findings
                search_queries = await _generate_gap_targeted_queries(
                    llm_service, query, state.all_findings, state.search_queries_tried, state.knowledge_gaps
                )
            
            logger.info(f"Generated {len(search_queries)} search queries: {search_queries}")
            
            # Execute basic search for this iteration
            for i, search_query in enumerate(search_queries[:sources_per_iteration]):
                search_phase_id = f"search_{state.iterations_completed}_{i+1}"
                search_display_name = f"Search: {search_query[:50]}..."
                # Create custom progress chunk with overridden phase_name
                search_progress = ToolProgress.start(search_phase_id, search_display_name, visual=VisualTreatment.INFO)
                search_progress.phase_name = search_display_name  # Override the auto-generated phase_name
                yield search_progress
                
                # Use Perplexity-powered search_web (AI handles quality and relevance automatically)
                logger.info(f"Calling search_web for: {search_query}")
                search_results = await search_web(
                    query=search_query,
                    num_results=DEFAULT_RESEARCH_SOURCES_PER_ITERATION,
                    include_metadata=True
                )
                logger.info(f"search_web completed for: {search_query}")
                
                # Process results (Perplexity already handles quality and ranking)
                results_count = 0
                source_urls = []
                total_word_count = 0
                
                if search_results.get("results"):
                    for rank, result in enumerate(search_results["results"]):
                        # Handle both simple string results and metadata-enhanced results
                        if isinstance(result, dict):
                            content = result.get("content", str(result))
                            metadata = result.get("metadata", {})
                            result_rank = metadata.get("result_rank", rank + 1)
                            
                            # Extract URLs and other metadata
                            if "source_urls" in metadata:
                                source_urls.extend(metadata["source_urls"])
                            word_count = metadata.get("word_count", len(content.split()))
                            total_word_count += word_count
                        else:
                            content = str(result)
                            metadata = {}
                            result_rank = rank + 1
                            
                            # Extract URLs from text content using regex
                            url_pattern = r'https?://[^\s<>"{}|\\^`\[\]]+'
                            urls_in_content = re.findall(url_pattern, content)
                            source_urls.extend(urls_in_content)
                            total_word_count += len(content.split())
                        
                        finding = {
                            "content": content,
                            "summary": content[:SUMMARY_LIMIT] + "..." if len(content) > SUMMARY_LIMIT else content,
                            "search_query": search_query,
                            "iteration": state.iterations_completed,
                            "result_rank": result_rank,  # Use Perplexity's AI ranking
                            "metadata": metadata
                        }
                        state.all_findings.append(finding)
                        results_count += 1
                
                state.search_queries_tried.append(search_query)
                
                # Create rich completion message with source details
                completion_message = f"Found {results_count} relevant sources"
                if source_urls:
                    unique_urls = list(dict.fromkeys(source_urls))  # Remove duplicates while preserving order
                    if len(unique_urls) <= 2:
                        completion_message += f" from: {', '.join(unique_urls)}"
                    else:
                        completion_message += f" from {len(unique_urls)} websites"
                        # Add top domains for preview
                        domains = [url.split('/')[2] if '/' in url else url for url in unique_urls[:2]]
                        completion_message += f" including {', '.join(domains)}"
                
                # Enhanced metadata for frontend display
                progress_metadata = {
                    "results_count": results_count,
                    "query": search_query,
                    "source_urls": source_urls[:5],  # Limit to first 5 URLs for display
                    "unique_domains": list(set([url.split('/')[2] if '/' in url else url for url in source_urls[:10]])),
                    "total_word_count": total_word_count,
                    "search_iteration": state.iterations_completed,
                    "search_number": i + 1,
                    "total_searches_in_iteration": len(search_queries[:sources_per_iteration]),
                    "quality_indicator": "high" if results_count >= 2 else "medium" if results_count >= 1 else "low",
                    "ui_hint": "expandable_source_list",
                    # "icon_status": "success"
                }
                
                # Report search completion with rich details
                search_complete = ToolProgress.complete(search_phase_id, completion_message, metadata=progress_metadata, duration_ms=4200, visual=VisualTreatment.SUCCESS)
                search_complete.phase_name = search_display_name  # Keep consistent phase name
                yield search_complete
            
            # Phase 3: Gap Analysis - Analyze findings and identify gaps
            if use_reasoning:
                yield ToolProgress.start("gap_analysis", "Analyzing findings and identifying knowledge gaps...", visual=VisualTreatment.ACTIVE)
                
                try:
                    gap_analysis = await _gap_analysis_phase(llm_service, state, query)
                    
                    # Update state with gap analysis results
                    state.knowledge_gaps = gap_analysis.get("knowledge_gaps", [])
                    state.current_quality_score = gap_analysis.get("quality_score", state.current_quality_score)
                    
                    # Create detailed gap analysis message
                    if len(state.knowledge_gaps) == 0:
                        gap_message = "Analysis complete - comprehensive coverage achieved"
                        gap_status = "complete"
                    elif len(state.knowledge_gaps) <= 2:
                        gap_message = f"Found {len(state.knowledge_gaps)} knowledge gaps to explore"
                        if state.knowledge_gaps:
                            # Show first 2 gaps in the message for transparency
                            sample_gaps = state.knowledge_gaps[:2]
                            gap_message += f": {', '.join(sample_gaps)}"
                        gap_status = "search"
                    else:
                        gap_message = f"Found {len(state.knowledge_gaps)} knowledge gaps requiring further investigation"
                        sample_gaps = state.knowledge_gaps[:2]
                        gap_message += f" including: {', '.join(sample_gaps)}"
                        if len(state.knowledge_gaps) > 2:
                            gap_message += f" (+{len(state.knowledge_gaps) - 2} more)"
                        gap_status = "list"
                    
                    yield ToolProgress.complete("gap_analysis", gap_message, metadata=
                                              {"knowledge_gaps_count": len(state.knowledge_gaps),
                                               "knowledge_gaps": state.knowledge_gaps,
                                               "quality_score": state.current_quality_score,
                                               "iteration": state.iterations_completed,
                                               "total_findings_so_far": len(state.all_findings),
                                               "gap_severity": "low" if len(state.knowledge_gaps) <= 1 else "medium" if len(state.knowledge_gaps) <= 3 else "high",
                                               "ui_hint": "expandable_gap_list",
                                               "icon_status": gap_status,
                                               "analysis_type": "ai_cognitive"}, duration_ms=3800, visual=VisualTreatment.SUCCESS)
                except Exception as e:
                    logger.warning(f"Gap analysis failed: {e}")
                    yield ToolProgress.fail("gap_analysis", f"Gap analysis failed, using fallback assessment", error=str(e), visual=VisualTreatment.ERROR)
                    # Fallback quality calculation
                    state.current_quality_score = min(1.0, len(state.all_findings) / DEFAULT_RESEARCH_SOURCES_PER_ITERATION * 0.3)
            else:
                # Simple quality check fallback based on findings count
                state.current_quality_score = min(1.0, len(state.all_findings) / DEFAULT_RESEARCH_SOURCES_PER_ITERATION * 0.3)
            
            # Phase 4: Quality Assessment - Evaluate research completeness
            if use_reflection:
                yield ToolProgress.start("quality_assessment", "Evaluating research completeness and quality...", visual=VisualTreatment.ACTIVE)
                
                try:
                    completion_assessment = await _quality_assessment_phase(
                        llm_service, state, query, quality_threshold
                    )
                    
                    # Update state with quality assessment
                    state.current_quality_score = completion_assessment.get("quality_score", state.current_quality_score)
                    is_complete = completion_assessment.get("is_complete", state.current_quality_score >= quality_threshold)
                    
                    # Create detailed quality assessment message
                    quality_message = f"Quality assessment completed"
                    
                    if is_complete:
                        quality_message += " - Research complete!"
                        quality_status = "complete"
                    else:
                        remaining_quality = quality_threshold - state.current_quality_score
                        quality_message += f" (Target: {quality_threshold:.0%}, need {remaining_quality:.0%} more)"
                        quality_status = "continue"
                    
                    yield ToolProgress.complete("quality_assessment", quality_message, metadata=
                                              {"quality_score": state.current_quality_score,
                                               "is_complete": is_complete,
                                               "threshold_met": state.current_quality_score >= quality_threshold,
                                               "quality_threshold": quality_threshold,
                                               "iteration": state.iterations_completed,
                                               "total_findings": len(state.all_findings),
                                               "coverage_score": completion_assessment.get("coverage_score"),
                                               "depth_score": completion_assessment.get("depth_score"),
                                               "reliability_score": completion_assessment.get("reliability_score"),
                                               "quality_tier": "excellent" if state.current_quality_score >= 0.8 else "good" if state.current_quality_score >= 0.6 else "fair",
                                               "status_indicator": quality_status,
                                               "ui_hint": "quality_breakdown",
                                               "icon_status": "assessment"}, duration_ms=2400, visual=VisualTreatment.SUCCESS)
                except Exception as e:
                    logger.warning(f"Quality assessment failed: {e}")
                    yield ToolProgress.fail("quality_assessment", f"Quality assessment failed, using basic metrics", error=str(e), visual=VisualTreatment.ERROR)
                    # Fallback completion check
                    is_complete = state.current_quality_score >= quality_threshold
            else:
                # Simple completion check fallback
                is_complete = state.current_quality_score >= quality_threshold
            
            # Complete iteration
            iteration_status = PhaseStatus.COMPLETED if is_complete else PhaseStatus.RUNNING
            research_complete = ToolProgress.iteration("research", state.iterations_completed, max_iterations, 
                                       f"Research completed", 
                                       iteration_status, metadata={"quality_score": state.current_quality_score,
                                                        "is_threshold_met": is_complete,
                                                        "sources_found": len([f for f in state.all_findings if f.get("iteration") == state.iterations_completed]),
                                                        "total_sources": len(state.all_findings),
                                                        "iteration_status": iteration_status.value,
                                                        "next_action": "complete" if is_complete else "continue",
                                                        "ui_hint": "iteration_summary"}, visual=VisualTreatment.SUCCESS)
            research_complete.phase_name = "Research completed"  # Override auto-generated name
            yield research_complete
            
            # Break if quality threshold met (use reflection result if available)
            if is_complete:
                break
        
        # Phase 5: Synthesis
        logger.info(f"DEEP_RESEARCH: Starting synthesis phase with {len(state.all_findings)} findings...")
        yield ToolProgress.start("synthesis", 
                               f"Synthesizing {len(state.all_findings)} findings from {state.iterations_completed} iterations...", visual=VisualTreatment.ACTIVE)
        
        try:
            logger.info(f"DEEP_RESEARCH: About to call _synthesize_final_response...")
            # Create AI-enhanced research outcome
            summary = await _synthesize_final_response(llm_service, state, query, include_citations)
            
            # Create detailed synthesis completion message
            synthesis_message = "Comprehensive research report generated"
            if len(state.all_findings) > 0:
                synthesis_message += f" from {len(state.all_findings)} sources"
                if state.search_queries_tried:
                    synthesis_message += f" using {len(state.search_queries_tried)} search queries"
            
            # Determine report quality indicators
            report_quality = "comprehensive" if len(state.all_findings) >= 6 else "detailed" if len(state.all_findings) >= 3 else "focused"
            confidence_tier = "high" if state.current_quality_score >= 0.7 else "medium" if state.current_quality_score >= 0.5 else "basic"
            
            synthesis_metadata = {
                "total_findings": len(state.all_findings),
                "final_quality_score": state.current_quality_score,
                "iterations_completed": state.iterations_completed,
                "total_searches": len(state.search_queries_tried),
                "knowledge_gaps_identified": len(state.knowledge_gaps),
                "includes_citations": include_citations,
                "word_count_estimate": len(summary.split()) if summary else 0,
                "report_quality": report_quality,
                "confidence_tier": confidence_tier,
                "research_depth": "deep" if state.iterations_completed >= 2 else "focused",
                "ui_hint": "final_report_preview",
                "icon_status": "success",
                "completion_status": "success"
            }
            
            yield ToolProgress.complete("synthesis", synthesis_message, metadata=synthesis_metadata, duration_ms=3800, visual=VisualTreatment.SUCCESS)
        except Exception as e:
            logger.warning(f"Synthesis failed: {e}")
            yield ToolProgress.fail("synthesis", f"Synthesis failed, providing basic summary", error=str(e), visual=VisualTreatment.ERROR)
            # Fallback synthesis
            summary = f"Research on '{query}' completed with {len(state.all_findings)} findings across {state.iterations_completed} iterations. Quality score: {state.current_quality_score:.1%}. Manual analysis required due to synthesis error."
        
        # Ensure we have a summary
        if not summary or summary.strip() == "":
            summary = f"Research completed for query: '{query}'. Found {len(state.all_findings)} sources across {state.iterations_completed} iterations with {state.current_quality_score:.1%} confidence."
        
        research_outcome = ResearchOutcome(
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
                    "iteration": f.get("iteration", 0)
                }
                for f in state.all_findings
            ],
            citations=[] if not include_citations else [
                f"Source {i+1}: Search for '{f.get('search_query', 'query')}' (Rank: {f.get('result_rank', 0)+1})"
                for i, f in enumerate(state.all_findings)
            ],
            confidence_score=state.current_quality_score,
            iterations_used=state.iterations_completed,
            search_queries_tried=state.search_queries_tried,
            knowledge_gaps_identified=state.knowledge_gaps,
            research_metadata={
                "total_findings": len(state.all_findings),
                "completion_reason": "quality_threshold_met" if is_complete else "max_iterations_reached",
                "cognitive_phases_used": {
                    "planning": use_planning and state.research_plan is not None,
                    "reasoning": use_reasoning,
                    "reflection": use_reflection
                },
                "average_result_rank": sum(f.get("result_rank", 0) for f in state.all_findings) / len(state.all_findings) if state.all_findings else 0.0
            }
        )
        
        # Convert to JSON-serializable format and yield
        logger.info(f"DEEP_RESEARCH: About to yield final research outcome for query: {query}")
        logger.info(f"DEEP_RESEARCH: ResearchOutcome type: {type(research_outcome)}")
        logger.info(f"DEEP_RESEARCH: ResearchOutcome summary length: {len(research_outcome.summary) if research_outcome.summary else 0}")
        yield research_outcome.model_dump(mode='json', exclude_none=True)
        logger.info(f"DEEP_RESEARCH: Successfully yielded final research outcome")
        
        logger.info(f"DEEP_RESEARCH: Function completed successfully for query: {query}")
        
    except Exception as e:
        logger.error(f"Deep research failed: {str(e)}", exc_info=True)
        yield ToolProgress.fail("research_execution", f"Research failed: {str(e)}", error=str(e), visual=VisualTreatment.ERROR)
        
        # Even if there's an error, try to yield any results we found
        if 'state' in locals() and state.all_findings:
            logger.info("DEEP_RESEARCH: Attempting to yield partial results despite error")
            try:
                fallback_outcome = ResearchOutcome(
                    summary=f"Research partially completed for '{query}' before error: {str(e)}. Found {len(state.all_findings)} sources.",
                    detailed_findings=[f"[Partial] {f.get('summary', str(f)[:200])}" for f in state.all_findings],
                    sources=[{
                        "content": f.get("content", ""),
                        "query_used": f.get("search_query", ""),
                        "result_rank": f.get("result_rank", 0),
                        "iteration": f.get("iteration", 0)
                    } for f in state.all_findings],
                    citations=[],
                    confidence_score=0.3,  # Low confidence due to error
                    iterations_used=state.iterations_completed,
                    search_queries_tried=state.search_queries_tried,
                    knowledge_gaps_identified=[],
                    research_metadata={
                        "total_findings": len(state.all_findings),
                        "completion_reason": "error_occurred",
                        "error": str(e)
                    }
                )
                yield fallback_outcome.model_dump(mode='json', exclude_none=True)
                logger.info("DEEP_RESEARCH: Successfully yielded partial results")
            except Exception as fallback_error:
                logger.error(f"Failed to yield partial results: {fallback_error}")
        
        raise


# Set custom timeout for deep research (30 minutes)
deep_research.timeout = 1800.0

# DEBUG: Add logging to verify timeout is set
logger.info(f"DEEP_RESEARCH: Tool timeout configured as {deep_research.timeout} seconds")


# HELPER FUNCTIONS

async def _planning_phase(
    llm_service: Any,
    query: str
) -> Dict[str, Any]:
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
        result = await _parse_llm_json_response(llm_service, planning_prompt, DEFAULT_RESEARCH_PLANNING_LLM_CONFIG)
        logger.debug(f"Planning phase result: {result}")
        return result
    except Exception as e:
        logger.warning(f"Planning phase failed: {e}. Using fallback strategy.")
        return {
            "search_strategies": [query, f"{query} overview", f"{query} analysis"],
            "information_areas": ["basic_information", "examples", "applications"],
            "priority_sources": ["authoritative", "recent"],
            "methodology_notes": "Fallback strategy due to planning phase failure"
        }


async def _generate_initial_queries(
    llm_service: Any,
    query: str
) -> List[str]:
    """Generate diverse initial search queries for first iteration."""
    prompt = f"""Generate 3-5 diverse search queries for comprehensive research on: {query}

Create queries that:
1. Cover different aspects and perspectives
2. Use varied search strategies (specific terms, questions, broader concepts)
3. Target different information types (factual, analytical, recent developments)

Return JSON: {{"queries": ["query1", "query2", "query3"]}}"""

    try:
        logger.debug("Starting initial query generation LLM call")
        result = await _parse_llm_json_response(llm_service, prompt, DEFAULT_RESEARCH_PLANNING_LLM_CONFIG)
        return result.get("queries", [query])
    except Exception as e:
        logger.warning(f"Initial query generation failed: {e}")
        return [query, f"{query} overview", f"{query} analysis"]


async def _generate_gap_targeted_queries(
    llm_service: Any,
    original_query: str,
    findings: List[Dict[str, Any]],
    tried_queries: List[str],
    knowledge_gaps: List[str]
) -> List[str]:
    """Generate queries targeted at filling identified knowledge gaps."""
    findings_summary = "\n".join([f"- {f.get('summary', str(f)[:BRIEF_LIMIT])}" for f in findings[-MAX_RECENT_QUERIES:]])
    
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
        result = await _parse_llm_json_response(llm_service, prompt, DEFAULT_RESEARCH_REASONING_LLM_CONFIG)
        return result.get("queries", [f"{original_query} additional information"])
    except Exception as e:
        logger.warning(f"Gap-targeted query generation failed: {e}")
        return [f"{original_query} missing details", f"{original_query} deeper analysis"]


async def _gap_analysis_phase(
    llm_service: Any,
    state: ResearchState,
    query: str
) -> Dict[str, Any]:
    """AI-driven analysis to identify knowledge gaps and assess quality."""
    findings_summary = "\n".join([
        f"- {f.get('summary', str(f)[:ANALYSIS_LIMIT])}" for f in state.all_findings[-MAX_RECENT_FINDINGS:]
    ])
    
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
        result = await _parse_llm_json_response(llm_service, prompt, DEFAULT_RESEARCH_REASONING_LLM_CONFIG)
        logger.debug(f"Gap analysis result: {result}")
        return result
    except Exception as e:
        logger.warning(f"Gap analysis failed: {e}")
        return {
            "knowledge_gaps": ["Additional research needed"],
            "quality_score": min(1.0, len(state.all_findings) * 0.2),
            "assessment_notes": f"Analysis failed: {e}"
        }


async def _quality_assessment_phase(
    llm_service: Any,
    state: ResearchState,
    query: str,
    quality_threshold: float
) -> Dict[str, Any]:
    """AI-driven evaluation of research completeness and quality."""
    findings_summary = "\n".join([
        f"- {f.get('summary', str(f)[:ANALYSIS_LIMIT])}" for f in state.all_findings
    ])
    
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
        result = await _parse_llm_json_response(llm_service, prompt, DEFAULT_RESEARCH_REFLECTION_LLM_CONFIG)
        logger.debug(f"Quality assessment result: {result}")
        return result
    except Exception as e:
        logger.warning(f"Quality assessment failed: {e}")
        return {
            "quality_score": state.current_quality_score,
            "coverage_score": state.current_quality_score,
            "depth_score": state.current_quality_score,
            "reliability_score": state.current_quality_score,
            "is_complete": state.current_quality_score >= quality_threshold,
            "assessment_reasoning": f"Assessment failed: {e}"
        }


async def _synthesize_final_response(
    llm_service: Any,
    state: ResearchState,
    query: str,
    include_citations: bool
) -> str:
    """AI-driven synthesis of all research findings into comprehensive response."""
    findings_summary = "\n".join([
        f"Finding {i+1}: {f.get('summary', str(f)[:SUMMARY_LIMIT])}"
        for i, f in enumerate(state.all_findings)
    ])
    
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
        response = await llm_service.create_completion(
            messages=[{"role": "user", "content": prompt}],
            model=DEFAULT_RESEARCH_SYNTHESIS_LLM_CONFIG.get("model", "gpt-4"),
            temperature=DEFAULT_RESEARCH_SYNTHESIS_LLM_CONFIG.get("temperature", 0.2)
        )
        result = response.choices[0].message.content
        logger.debug(f"Synthesis result length: {len(result) if result else 0}")
        return result or f"Research on '{query}' completed with {len(state.all_findings)} findings across {state.iterations_completed} iterations. Quality score: {state.current_quality_score:.1%}."
    except Exception as e:
        logger.warning(f"Final synthesis failed: {e}")
        return f"Research on '{query}' completed with {len(state.all_findings)} findings across {state.iterations_completed} iterations. Quality score: {state.current_quality_score:.1%}. Manual analysis required due to synthesis error." 