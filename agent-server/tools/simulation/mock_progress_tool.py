"""
Mock Tool for Testing Rich Progress Display

This module provides mock tools that showcase the new simplified ToolProgress API
with rich assets support. These tools demonstrate ChatGPT-style progress displays
with citations, URLs, documents, and other visual components.

Perfect for testing frontend flexible server-side rendering capabilities.
"""

import asyncio
from typing import AsyncGenerator, Any

from framework import tool
from framework.models.enums import VisualTreatment
from framework.streaming.tool_streaming import ToolProgress


@tool(
    name="mock_research_tool",
    description="Mock tool simulating research with citations and website links like ChatGPT",
    group="Testing",
    icon="search"
)
async def mock_research_tool(query: str = "AI trends 2024", **kwargs) -> AsyncGenerator[Any, None]:
    """
    Simulates a research tool with rich assets: URLs, citations, documents.
    Demonstrates ChatGPT-style progress with hover effects and visual polish.
    """
    execution_context = kwargs
    
    # Phase 1: Planning with strategy assets
    yield ToolProgress.update(
        "planning",
        "Analyzing research question and developing search strategy...",
        execution_context=execution_context,
        visual=VisualTreatment.ACTIVE,
        icon="lightbulb"
    )
    await asyncio.sleep(1.0)
    
    strategies = [
        "Academic papers and research journals",
        "Industry reports and analyst insights", 
        "News articles and recent developments",
        "Expert opinions and thought leadership"
    ]
    
    yield ToolProgress.complete(
        "planning",
        "Research strategy developed with 4 search approaches",
        execution_context=execution_context,
        visual=VisualTreatment.SUCCESS,
        assets=[
            {
                "type": "strategy_list",
                "title": "Search Strategies",
                "items": strategies,
                "icon": "list_bullet"
            }
        ],
        metadata={
            "strategy_count": len(strategies),
            "research_depth": "comprehensive"
        },
        duration_ms=1000
    )
    
    # Phase 2: Web Search with URL assets (ChatGPT style)
    search_queries = [
        "AI trends 2024 enterprise adoption",
        "artificial intelligence market research 2024",
        "machine learning breakthrough 2024"
    ]
    
    for i, search_query in enumerate(search_queries, 1):
        phase_id = f"search_{i}"
        
        yield ToolProgress.update(
            phase_id,
            f"Searching: {search_query}...",
            execution_context=execution_context,
            visual=VisualTreatment.ACTIVE,
            icon="magnifying_glass",
            percent_complete=(i-1) / len(search_queries)
        )
        await asyncio.sleep(1.5)
        
        # Mock search results with rich website assets
        websites = [
            {
                "type": "website",
                "url": "https://www.mckinsey.com/capabilities/quantumblack/our-insights/the-state-of-ai",
                "title": "The State of AI in 2024 | McKinsey",
                "description": "Comprehensive analysis of AI adoption trends across industries",
                "domain": "mckinsey.com",
                "favicon": "https://www.mckinsey.com/favicon.ico",
                "preview_image": "https://www.mckinsey.com/~/media/mckinsey/business%20functions/quantumblack/our%20insights/the%20state%20of%20ai%20in%202023/ai-report-2023.jpg"
            },
            {
                "type": "website", 
                "url": "https://research.aimultiple.com/ai-trends/",
                "title": "Top 15 AI Trends for 2024 | AIMultiple Research",
                "description": "Latest artificial intelligence trends and predictions for enterprise",
                "domain": "aimultiple.com",
                "favicon": "https://research.aimultiple.com/favicon.ico"
            },
            {
                "type": "website",
                "url": "https://www.gartner.com/en/newsroom/press-releases/2024-ai-trends",
                "title": "Gartner Top Strategic Technology Trends for 2024",
                "description": "Expert analysis on emerging AI technologies and business impact",
                "domain": "gartner.com", 
                "favicon": "https://www.gartner.com/favicon.ico"
            }
        ]
        
        yield ToolProgress.complete(
            phase_id,
            f"Found {len(websites)} authoritative sources",
            execution_context=execution_context,
            visual=VisualTreatment.SUCCESS,
            assets=websites,
            metadata={
                "query": search_query,
                "results_count": len(websites),
                "search_iteration": i,
                "quality_score": 0.9
            },
            duration_ms=1500
        )
    
    # Phase 3: Document Analysis with document assets
    yield ToolProgress.update(
        "analysis",
        "Analyzing retrieved documents and extracting key insights...",
        execution_context=execution_context,
        visual=VisualTreatment.ACTIVE,
        icon="document_text"
    )
    await asyncio.sleep(2.0)
    
    insights = [
        {
            "type": "insight",
            "title": "Enterprise AI Adoption Accelerating",
            "content": "75% of organizations plan to increase AI investments in 2024, with focus on automation and decision support.",
            "source": "McKinsey State of AI Report",
            "confidence": 0.92
        },
        {
            "type": "insight", 
            "title": "Generative AI Mainstream Adoption",
            "content": "ChatGPT-style tools seeing widespread business adoption across content creation, coding, and customer service.",
            "source": "Gartner Technology Trends",
            "confidence": 0.88
        },
        {
            "type": "insight",
            "title": "AI Governance and Ethics Focus",
            "content": "New regulations and frameworks emerging for responsible AI deployment and bias mitigation.",
            "source": "AIMultiple Research",
            "confidence": 0.85
        }
    ]
    
    yield ToolProgress.complete(
        "analysis",
        f"Extracted {len(insights)} key insights from research",
        execution_context=execution_context,
        visual=VisualTreatment.SUCCESS,
        assets=[
            {
                "type": "insights_summary",
                "title": "Key Research Insights",
                "insights": insights,
                "icon": "chart_bar"
            }
        ],
        metadata={
            "insights_count": len(insights),
            "average_confidence": sum(i["confidence"] for i in insights) / len(insights),
            "analysis_depth": "comprehensive"
        },
        duration_ms=2000
    )
    
    # Phase 4: Citation Generation
    yield ToolProgress.update(
        "citations",
        "Generating formatted citations and references...",
        execution_context=execution_context,
        visual=VisualTreatment.ACTIVE,
        icon="bookmark"
    )
    await asyncio.sleep(1.0)
    
    citations = [
        {
            "type": "citation",
            "id": 1,
            "title": "The State of AI in 2024",
            "authors": ["McKinsey & Company"],
            "publication": "McKinsey Global Institute",
            "year": 2024,
            "url": "https://www.mckinsey.com/capabilities/quantumblack/our-insights/the-state-of-ai",
            "format": "web"
        },
        {
            "type": "citation", 
            "id": 2,
            "title": "Top 15 AI Trends for 2024",
            "authors": ["Cem Dilmegani"],
            "publication": "AIMultiple Research",
            "year": 2024,
            "url": "https://research.aimultiple.com/ai-trends/",
            "format": "web"
        },
        {
            "type": "citation",
            "id": 3, 
            "title": "Gartner Top Strategic Technology Trends for 2024",
            "authors": ["Gartner Research"],
            "publication": "Gartner Inc.",
            "year": 2024,
            "url": "https://www.gartner.com/en/newsroom/press-releases/2024-ai-trends",
            "format": "web"
        }
    ]
    
    yield ToolProgress.complete(
        "citations",
        "Generated academic citations and references",
        execution_context=execution_context,
        visual=VisualTreatment.SUCCESS,
        assets=[
            {
                "type": "citations",
                "title": "Research Citations",
                "citations": citations,
                "format": "apa",
                "icon": "academic_cap"
            }
        ],
        metadata={
            "citation_count": len(citations),
            "format": "apa_style",
            "auto_generated": True
        },
        duration_ms=1000
    )
    
    # Final comprehensive result
    yield {
        "status": "success",
        "summary": f"Research completed on '{query}' with {len(websites)} sources analyzed and {len(insights)} key insights extracted.",
        "insights": insights,
        "sources": [w["url"] for w in websites],
        "citations": citations,
        "confidence_score": 0.88,
        "research_quality": "high"
    }


@tool(
    name="mock_data_analysis_tool", 
    description="Mock tool simulating data analysis with charts, tables, and visualizations",
    group="Testing",
    icon="chart_bar"
)
async def mock_data_analysis_tool(dataset: str = "sales_data_2024", **kwargs) -> AsyncGenerator[Any, None]:
    """
    Simulates data analysis with rich visual assets: charts, tables, metrics.
    Demonstrates how to stream complex data visualizations.
    """
    execution_context = kwargs
    
    # Phase 1: Data Loading with dataset preview
    yield ToolProgress.update(
        "loading",
        f"Loading dataset: {dataset}...",
        execution_context=execution_context,
        visual=VisualTreatment.ACTIVE,
        icon="database"
    )
    await asyncio.sleep(1.0)
    
    yield ToolProgress.complete(
        "loading",
        "Dataset loaded successfully",
        execution_context=execution_context,
        visual=VisualTreatment.SUCCESS,
        assets=[
            {
                "type": "dataset_info",
                "title": "Dataset Overview",
                "rows": 15420,
                "columns": 12,
                "size": "2.3 MB",
                "last_updated": "2024-01-15",
                "preview": [
                    {"date": "2024-01-01", "revenue": 45600, "region": "North America"},
                    {"date": "2024-01-02", "revenue": 52100, "region": "Europe"},
                    {"date": "2024-01-03", "revenue": 38900, "region": "Asia Pacific"}
                ]
            }
        ],
        duration_ms=1000
    )
    
    # Phase 2: Statistical Analysis with metrics
    yield ToolProgress.update(
        "statistics",
        "Computing statistical metrics and correlations...",
        execution_context=execution_context,
        visual=VisualTreatment.ACTIVE,
        icon="calculator"
    )
    await asyncio.sleep(1.5)
    
    yield ToolProgress.complete(
        "statistics", 
        "Statistical analysis completed",
        execution_context=execution_context,
        visual=VisualTreatment.SUCCESS,
        assets=[
            {
                "type": "metrics_table",
                "title": "Key Performance Metrics",
                "metrics": [
                    {"name": "Total Revenue", "value": "$12.4M", "change": "+18.3%", "trend": "up"},
                    {"name": "Average Order Value", "value": "$324", "change": "+7.2%", "trend": "up"},
                    {"name": "Conversion Rate", "value": "3.8%", "change": "-0.4%", "trend": "down"},
                    {"name": "Customer Retention", "value": "84.2%", "change": "+2.1%", "trend": "up"}
                ]
            }
        ],
        duration_ms=1500
    )
    
    # Phase 3: Visualization Generation
    yield ToolProgress.update(
        "visualization",
        "Generating charts and visual representations...",
        execution_context=execution_context,
        visual=VisualTreatment.ACTIVE,
        icon="chart_line"
    )
    await asyncio.sleep(2.0)
    
    yield ToolProgress.complete(
        "visualization",
        "Generated 3 interactive visualizations",
        execution_context=execution_context,
        visual=VisualTreatment.SUCCESS,
        assets=[
            {
                "type": "chart",
                "chart_type": "line",
                "title": "Revenue Trend Over Time",
                "data": {
                    "labels": ["Jan", "Feb", "Mar", "Apr", "May", "Jun"],
                    "datasets": [{
                        "label": "Revenue ($M)",
                        "data": [1.8, 2.1, 2.4, 2.2, 2.7, 2.9],
                        "borderColor": "#3B82F6",
                        "backgroundColor": "#3B82F640"
                    }]
                }
            },
            {
                "type": "chart",
                "chart_type": "pie", 
                "title": "Revenue by Region",
                "data": {
                    "labels": ["North America", "Europe", "Asia Pacific", "Other"],
                    "datasets": [{
                        "data": [45, 28, 22, 5],
                        "backgroundColor": ["#3B82F6", "#10B981", "#F59E0B", "#EF4444"]
                    }]
                }
            }
        ],
        metadata={
            "charts_generated": 2,
            "interactive": True,
            "export_formats": ["PNG", "SVG", "PDF"]
        },
        duration_ms=2000
    )
    
    # Final result with comprehensive analysis
    yield {
        "status": "success",
        "summary": f"Data analysis completed for {dataset}",
        "key_findings": [
            "Revenue showing strong upward trend (+18.3% YoY)",
            "North America remains largest market (45% of revenue)",
            "Conversion rate declining slightly, needs attention"
        ],
        "total_revenue": 12400000,
        "growth_rate": 0.183,
        "recommendations": [
            "Focus on conversion rate optimization",
            "Expand Asia Pacific market presence",
            "Investigate Q2 revenue dip causes"
        ]
    }


@tool(
    name="mock_failure_with_assets",
    description="Mock tool that demonstrates failure states with diagnostic assets",
    group="Testing", 
    icon="exclamation_triangle"
)
async def mock_failure_with_assets(fail_at_phase: str = "validation", **kwargs) -> AsyncGenerator[Any, None]:
    """
    Simulates a tool failure with diagnostic assets to test error display.
    Shows how to provide helpful debug information in failure cases.
    """
    execution_context = kwargs
    
    # Phase 1: Setup (always succeeds)
    yield ToolProgress.update(
        "setup",
        "Initializing system and checking prerequisites...",
        execution_context=execution_context,
        visual=VisualTreatment.ACTIVE
    )
    await asyncio.sleep(0.8)
    
    yield ToolProgress.complete(
        "setup",
        "System initialization completed",
        execution_context=execution_context,
        visual=VisualTreatment.SUCCESS,
        duration_ms=800
    )
    
    # Phase 2: Validation (fails if specified)
    yield ToolProgress.update(
        "validation",
        "Validating input parameters and system state...",
        execution_context=execution_context,
        visual=VisualTreatment.ACTIVE
    )
    await asyncio.sleep(1.0)
    
    if fail_at_phase == "validation":
        yield ToolProgress.fail(
            "validation",
            "Validation failed - invalid configuration detected",
            execution_context=execution_context,
            error="ConfigurationError: Missing required field 'api_key' in settings.json",
            visual=VisualTreatment.ERROR,
            assets=[
                {
                    "type": "error_details",
                    "title": "Validation Errors",
                    "errors": [
                        {"field": "api_key", "message": "Required field missing", "severity": "critical"},
                        {"field": "timeout", "message": "Value too low (min: 30s)", "severity": "warning"},
                        {"field": "retry_count", "message": "Should be positive integer", "severity": "error"}
                    ]
                },
                {
                    "type": "diagnostic_log",
                    "title": "System Diagnostic",
                    "entries": [
                        {"timestamp": "2024-01-15T10:30:21Z", "level": "ERROR", "message": "Failed to load configuration from settings.json"},
                        {"timestamp": "2024-01-15T10:30:21Z", "level": "WARN", "message": "Using default timeout value (30s)"},
                        {"timestamp": "2024-01-15T10:30:22Z", "level": "ERROR", "message": "API key validation failed"}
                    ]
                }
            ]
        )
        
        yield {
            "status": "error",
            "error": "Tool execution failed during validation phase",
            "error_code": "VALIDATION_FAILED",
            "diagnostic_info": {
                "phase": "validation",
                "timestamp": "2024-01-15T10:30:22Z",
                "error_count": 2,
                "warning_count": 1
            }
        }
        return
    
    yield ToolProgress.complete(
        "validation",
        "All validations passed",
        execution_context=execution_context,
        visual=VisualTreatment.SUCCESS,
        duration_ms=1000
    )
    
    # Phase 3: Processing (fails if specified)
    yield ToolProgress.update(
        "processing",
        "Processing data and executing core logic...",
        execution_context=execution_context,
        visual=VisualTreatment.ACTIVE
    )
    await asyncio.sleep(1.5)
    
    if fail_at_phase == "processing":
        yield ToolProgress.fail(
            "processing",
            "Processing failed due to external service error",
            execution_context=execution_context,
            error="ServiceUnavailableError: Unable to connect to external API (timeout after 30s)",
            visual=VisualTreatment.ERROR,
            assets=[
                {
                    "type": "network_diagnostic",
                    "title": "Network Connectivity Test",
                    "tests": [
                        {"service": "api.example.com", "status": "failed", "latency": "timeout", "error": "Connection refused"},
                        {"service": "backup-api.example.com", "status": "failed", "latency": "timeout", "error": "DNS resolution failed"},
                        {"service": "status.example.com", "status": "success", "latency": "45ms", "response": "All systems operational"}
                    ]
                }
            ]
        )
        
        yield {
            "status": "error", 
            "error": "External service unavailable",
            "error_code": "SERVICE_UNAVAILABLE",
            "retry_after": 300
        }
        return
    
    yield ToolProgress.complete(
        "processing",
        "Processing completed successfully",
        execution_context=execution_context,
        visual=VisualTreatment.SUCCESS,
        duration_ms=1500
    )
    
    # Success case
    yield {
        "status": "success",
        "message": "All phases completed successfully",
        "execution_time": 3.3
    } 