"""
Comprehensive Test Tools for State, Status, and Progress Testing

This module provides comprehensive mock tools for testing all combinations of:
- ChunkState (ACTIVE, COMPLETE, CANCELLED, TIMEOUT)  
- ChunkStatus (SUCCESS, ERROR, WARNING, PARTIAL)
- Tool progress scenarios with rich feedback
- Different failure modes and recovery patterns

Perfect for testing the frontend UI polish and container styling.
"""

import asyncio
import random
from typing import Any, AsyncGenerator
from datetime import datetime

from framework import tool, progress
from framework.models.enums import ChunkStatus


@tool(
    name="mock_success_tool",
    description="Mock tool that always succeeds - tests SUCCESS status and COMPLETE state",
    group="Testing",
    icon="check_circle"
)
async def mock_success_tool(duration: float = 2.0, progress_steps: int = 3) -> AsyncGenerator[Any, None]:
    """
    A tool that always succeeds, perfect for testing SUCCESS status styling.
    
    Args:
        duration: How long the tool should run (seconds)
        progress_steps: Number of progress updates to emit
    """
    step_duration = duration / (progress_steps + 2)  # +2 for setup and cleanup phases
    
    # Phase 1: Setup (using container grouping)
    for chunk in progress("Initializing system...", container="setup"):
        yield chunk
    await asyncio.sleep(step_duration)
    for chunk in progress("Loading configuration...", container="setup"):
        yield chunk
    await asyncio.sleep(step_duration / 2)
    
    # Phase 2: Main processing (using container grouping)
    for i in range(progress_steps):
        for chunk in progress(f"Processing step {i+1} of {progress_steps}...", container="processing"):
            yield chunk
        await asyncio.sleep(step_duration)
    
    # Phase 3: Cleanup (using container grouping)
    for chunk in progress("Finalizing results...", container="cleanup"):
        yield chunk
    await asyncio.sleep(step_duration / 2)
    for chunk in progress("Cleaning up resources...", container="cleanup"):
        yield chunk
    await asyncio.sleep(step_duration / 2)
    
    yield {
        "status": "success",
        "message": "Tool completed successfully with container grouping",
        "processed_steps": progress_steps,
        "total_duration": duration,
        "containers_used": ["setup", "processing", "cleanup"],
        "timestamp": datetime.now().isoformat()
    }


@tool(
    name="mock_failure_tool", 
    description="Mock tool that always fails - tests ERROR status styling",
    group="Testing",
    icon="x_circle"
)
async def mock_failure_tool(fail_after_seconds: float = 1.5, error_type: str = "processing") -> AsyncGenerator[Any, None]:
    """
    A tool that always fails, perfect for testing ERROR status styling.
    
    Args:
        fail_after_seconds: How long to run before failing
        error_type: Type of error to simulate (validation, processing, network)
    """
    yield progress("Starting operation...", icon="play")
    await asyncio.sleep(fail_after_seconds / 2)
    
    yield progress("Processing data...", icon="clock") 
    await asyncio.sleep(fail_after_seconds / 2)
    
    # Simulate different error types
    error_messages = {
        "validation": "Invalid input parameters detected",
        "processing": "Internal processing error occurred", 
        "network": "Network connection failed",
        "timeout": "Operation timed out after waiting too long",
        "permission": "Insufficient permissions to complete operation"
    }
    
    error_msg = error_messages.get(error_type, "Unknown error occurred")
    
    raise Exception(f"{error_type.upper()}_ERROR: {error_msg}")


@tool(
    name="mock_warning_tool",
    description="Mock tool that succeeds with warnings - tests WARNING status styling", 
    group="Testing",
    icon="exclamation_triangle"
)
async def mock_warning_tool(warning_count: int = 2) -> AsyncGenerator[Any, None]:
    """
    A tool that succeeds but with warnings, perfect for testing WARNING status styling.
    
    Args:
        warning_count: Number of warnings to generate
    """
    yield progress("Starting validation...", icon="magnifying_glass")
    await asyncio.sleep(1.0)
    
    warnings = []
    warning_types = [
        "Deprecated API version detected",
        "Performance may be impacted by large dataset", 
        "Some optional parameters were ignored",
        "Rate limit approaching threshold",
        "Cache miss - using slower fallback method"
    ]
    
    for i in range(warning_count):
        warning = random.choice(warning_types)
        warnings.append(warning)
        yield progress(f"Warning: {warning}", icon="exclamation_triangle")
        await asyncio.sleep(0.5)
    
    yield progress("Completing operation despite warnings...", icon="check_circle")
    await asyncio.sleep(0.5)
    
    yield {
        "status": "success_with_warnings",
        "warnings": warnings,
        "warning_count": len(warnings),
        "message": "Operation completed with warnings",
        "timestamp": datetime.now().isoformat()
    }


@tool(
    name="mock_long_running_tool",
    description="Mock tool that runs for a long time - tests active state styling and progress",
    group="Testing",
    icon="clock"
)
async def mock_long_running_tool(duration: float = 10.0, progress_frequency: float = 1.0) -> AsyncGenerator[Any, None]:
    """
    A long-running tool for testing active state styling and progress updates.
    
    Args:
        duration: Total duration in seconds
        progress_frequency: How often to emit progress updates (seconds)
    """
    start_time = datetime.now()
    total_steps = int(duration / progress_frequency)
    
    yield progress("Starting long-running operation...", icon="play")
    
    for step in range(total_steps):
        elapsed = step * progress_frequency
        progress_percent = (elapsed / duration) * 100
        
        yield progress(
            f"Processing... {progress_percent:.1f}% complete ({elapsed:.1f}s / {duration}s)",
            icon="clock"
        )
        await asyncio.sleep(progress_frequency)
    
    end_time = datetime.now()
    actual_duration = (end_time - start_time).total_seconds()
    
    yield {
        "status": "success",
        "message": "Long-running operation completed successfully",
        "planned_duration": duration,
        "actual_duration": actual_duration,
        "total_progress_steps": total_steps,
        "start_time": start_time.isoformat(),
        "end_time": end_time.isoformat()
    }


@tool(
    name="test_all_states",
    description="Meta-tool that tests multiple state combinations in sequence",
    group="Testing",
    icon="beaker"
)
async def test_all_states() -> AsyncGenerator[Any, None]:
    """
    A meta-tool that demonstrates various state and status combinations.
    Useful for comprehensive UI testing.
    """
    test_results = []
    
    # Test 1: Quick success
    yield progress("Testing SUCCESS state...", icon="check_circle")
    await asyncio.sleep(1.0)
    test_results.append({"test": "success", "status": "passed"})
    
    # Test 2: Warning scenario  
    yield progress("Testing WARNING state...", icon="exclamation_triangle")
    await asyncio.sleep(1.0)
    test_results.append({"test": "warning", "status": "passed_with_warnings"})
    
    # Test 3: Complex progress
    yield progress("Testing complex progress patterns...", icon="chart_bar")
    await asyncio.sleep(2.0)
    test_results.append({"test": "complex_progress", "status": "completed"})
    
    yield {
        "status": "success",
        "message": "Comprehensive state testing completed",
        "tests_run": len(test_results),
        "test_results": test_results,
        "summary": "All state and status combinations tested successfully",
        "timestamp": datetime.now().isoformat()
    } 