"""
Mock Tool for Testing Progress Display

This module provides a set of mock tools designed specifically for testing
the frontend's tool progress display components. These tools simulate various
execution scenarios without performing real work or making API calls.
"""

import asyncio
from typing import AsyncGenerator, Any

from framework import tool
from framework.models import PhaseStatus, VisualTreatment
from framework.tool_streaming import ToolProgress

@tool(
    agent="MasterAgent",
    name="mock_successful_run",
    description="A mock tool that simulates a successful multi-phase run to test the progress UI.",
    group="Testing",
    icon="check_circle"
)
async def mock_successful_run(duration_per_phase: float = 0.5) -> AsyncGenerator[Any, None]:
    """
    Simulates a successful tool run with multiple sequential phases.
    
    Args:
        duration_per_phase: The time in seconds to wait for each phase.
    """
    yield ToolProgress.start(
        "initialization", 
        "Initializing mock environment and validating parameters.",
        visual=VisualTreatment.ACTIVE
    )
    await asyncio.sleep(duration_per_phase)
    yield ToolProgress.complete(
        "initialization",
        "Environment ready.",
        visual=VisualTreatment.SUCCESS
    )

    yield ToolProgress.start(
        "data_processing",
        "Simulating processing of input data.",
        visual=VisualTreatment.ACTIVE
    )
    await asyncio.sleep(duration_per_phase)
    yield ToolProgress.complete(
        "data_processing",
        "Data processing complete.",
        visual=VisualTreatment.SUCCESS
    )

    yield ToolProgress.start(
        "analysis",
        "Running simulated analysis.",
        visual=VisualTreatment.ACTIVE
    )
    await asyncio.sleep(duration_per_phase)
    yield ToolProgress.complete(
        "analysis",
        "Analysis finished.",
        visual=VisualTreatment.SUCCESS,
        metadata={"analysis_type": "mock_spectral", "confidence": 0.98}
    )
    
    yield "Mock run completed successfully."

@tool(
    agent="MasterAgent",
    name="mock_run_with_failure",
    description="A mock tool that simulates a run with a failure to test error states in the progress UI.",
    group="Testing",
    icon="x_circle"
)
async def mock_run_with_failure(duration_per_phase: float = 1.5) -> AsyncGenerator[Any, None]:
    """
    Simulates a tool run that fails during one of its phases.
    
    Args:
        duration_per_phase: The time in seconds to wait for each phase.
    """
    yield ToolProgress.start(
        "setup",
        "Setting up the simulation environment.",
        visual=VisualTreatment.ACTIVE
    )
    await asyncio.sleep(duration_per_phase)
    yield ToolProgress.complete(
        "setup",
        "Setup complete.",
        visual=VisualTreatment.SUCCESS
    )

    yield ToolProgress.start(
        "critical_step",
        "Executing a critical step that is designed to fail.",
        visual=VisualTreatment.ACTIVE
    )
    await asyncio.sleep(duration_per_phase)
    yield ToolProgress.fail(
        "critical_step",
        "Critical step failed due to a simulated 'permission denied' error.",
        visual=VisualTreatment.ERROR,
        error="SimulatedError: Permission denied on resource 'mock-db-1'.",
        metadata={"attempt": 1, "max_attempts": 3}
    )

    # This part of the tool will not be executed in a real scenario,
    # but we yield a final message for clarity in testing.
    yield "Mock run finished with a simulated failure."


@tool(
    agent="MasterAgent",
    name="mock_iterative_run",
    description="A mock tool that simulates an iterative process to test iterative displays.",
    group="Testing",
    icon="adjustments_horizontal"
)
async def mock_iterative_run(iterations: int = 4, duration_per_iteration: float = 0.5) -> AsyncGenerator[Any, None]:
    """
    Simulates a tool with an iterative process, showcasing different visual treatments.
    
    Args:
        iterations: The number of iterations to simulate.
        duration_per_iteration: The time in seconds to wait for each iteration.
    """
    yield ToolProgress.start(
        "planning",
        f"Planning to run {iterations} iterations.",
        visual=VisualTreatment.INFO
    )
    await asyncio.sleep(duration_per_iteration)
    yield ToolProgress.complete("planning", "Plan complete.", visual=VisualTreatment.SUCCESS)

    for i in range(1, iterations + 1):
        # Determine a different visual treatment for each iteration for testing
        visual = [VisualTreatment.ACTIVE, VisualTreatment.INFO, VisualTreatment.WARNING, VisualTreatment.ACTIVE][(i-1) % 4]
        
        yield ToolProgress.iteration(
            "processing_batch",
            i,
            iterations,
            f"Processing batch {i} with visual '{visual.value}'.",
            status=PhaseStatus.RUNNING,
            visual=visual
        )
        await asyncio.sleep(duration_per_iteration)
        yield ToolProgress.iteration(
            "processing_batch",
            i,
            iterations,
            f"Batch {i} completed.",
            status=PhaseStatus.COMPLETED,
            visual=VisualTreatment.SUCCESS
        )

    yield ToolProgress.start(
        "finalizing",
        "Finalizing and compiling results.",
        visual=VisualTreatment.ACTIVE
    )
    await asyncio.sleep(duration_per_iteration)
    yield ToolProgress.complete(
        "finalizing",
        "All iterations finalized.",
        visual=VisualTreatment.SUCCESS
    )

    yield f"Mock iterative run with {iterations} iterations completed." 