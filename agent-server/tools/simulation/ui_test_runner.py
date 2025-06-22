"""
UI Test Runner - Easy Testing for Frontend States

Simple tools for quickly testing different UI states and combinations.
Perfect for rapid frontend development and visual testing.
"""

import asyncio
from typing import Any
from datetime import datetime

from framework import tool, progress


@tool(
    name="test_success_states",
    description="Quick test for success states - clean completion with no highlighting",
    group="UI Testing",
    icon="check_circle"
)
async def test_success_states() -> dict[str, Any]:
    """Test successful completion - should show clean styling with no border highlighting."""
    progress("Running success test...", icon="clock")
    await asyncio.sleep(1.5)
    
    progress("Success test completed", icon="check_circle")
    await asyncio.sleep(0.5)
    
    return {
        "status": "success", 
        "message": "✅ This container should have clean styling with no border highlighting",
        "ui_test": "success_states",
        "expected_styling": "Default gray border, no background highlighting"
    }


@tool(
    name="test_error_states",
    description="Quick test for error states - should show red highlighting",
    group="UI Testing", 
    icon="x_circle"
)
async def test_error_states() -> dict[str, Any]:
    """Test error states - should show red border and background highlighting."""
    progress("Running error test...", icon="clock")
    await asyncio.sleep(1.0)
    
    progress("Simulating error condition...", icon="exclamation_triangle")
    await asyncio.sleep(0.5)
    
    # Raise an error to test error styling
    raise Exception("TEST_ERROR: This is a simulated error for testing red highlighting")


@tool(
    name="test_warning_states", 
    description="Quick test for warning states - should show yellow highlighting",
    group="UI Testing",
    icon="exclamation_triangle"
)
async def test_warning_states() -> dict[str, Any]:
    """Test warning states - should show yellow border and background highlighting."""
    progress("Running warning test...", icon="clock")
    await asyncio.sleep(1.0)
    
    progress("Warning: This is a test warning", icon="exclamation_triangle")
    await asyncio.sleep(0.5)
    
    # Note: Warnings need to be implemented in the backend chunk status system
    # For now, this will complete successfully
    return {
        "status": "success_with_warnings",
        "message": "⚠️ This container should show yellow highlighting (if warning status is implemented)",
        "ui_test": "warning_states", 
        "warnings": ["Test warning for UI styling"],
        "expected_styling": "Yellow border and background highlighting"
    }


@tool(
    name="test_active_states",
    description="Quick test for active states - should show blue highlighting with pulse",
    group="UI Testing",
    icon="clock"
)
async def test_active_states() -> dict[str, Any]:
    """Test active states - should show blue border, background, and pulse animation."""
    progress("This tool tests active state styling...", icon="clock")
    await asyncio.sleep(2.0)
    
    progress("Look for blue border and pulse animation", icon="clock")
    await asyncio.sleep(2.0)
    
    progress("Active state test completing...", icon="check_circle")
    await asyncio.sleep(1.0)
    
    return {
        "status": "success",
        "message": "🔵 During execution, this container should have shown blue highlighting + pulse animation",
        "ui_test": "active_states",
        "expected_styling": "Blue border, blue background, subtle pulse animation while active"
    }


@tool(
    name="test_all_ui_states",
    description="Comprehensive test of all UI states in sequence",
    group="UI Testing",
    icon="beaker"
)
async def test_all_ui_states() -> dict[str, Any]:
    """
    Run through all UI states for comprehensive testing.
    Watch the container styling change throughout execution.
    """
    results = []
    
    # Phase 1: Test active styling
    progress("🔵 ACTIVE STATE: Look for blue border + pulse animation", icon="clock")
    await asyncio.sleep(3.0)
    results.append("Active state tested")
    
    # Phase 2: Test progress updates
    for i in range(3):
        progress(f"Progress update {i+1}/3 - Still in active state", icon="clock")
        await asyncio.sleep(1.5)
    results.append("Progress updates tested")
    
    # Phase 3: Test completion
    progress("✅ COMPLETION: Container should return to clean default styling", icon="check_circle")
    await asyncio.sleep(1.0)
    results.append("Completion state tested")
    
    return {
        "status": "success",
        "message": "🎯 UI state testing completed - container should now have clean default styling",
        "ui_test": "comprehensive",
        "phases_tested": results,
        "expected_final_styling": "Clean gray border, no highlighting",
        "test_summary": "Active (blue + pulse) → Complete (clean default)"
    } 