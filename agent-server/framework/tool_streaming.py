"""
agent-server/framework/tool_streaming.py

This module provides a helper for tools to emit structured progress updates
during execution. It standardizes how tools communicate their status to the UI.

Key Features:
1. Progress Tracking:
   - Phase-based progress updates
   - Iterative progress tracking
   - Visual status indicators
   - Metadata support

2. Standardized Phases:
   - Start/Update/Complete/Fail states
   - Iteration tracking
   - Duration tracking
   - Error reporting

3. Visual Feedback:
   - Consistent visual treatments
   - Progress indicators
   - Status messages
   - Error visualization

4. Sub-Agent Support:
   - Sub-agents can emit progress updates just like standard tools
   - Progress chunks include agent_name for proper UI hierarchy
   - ToolExecutor handles both sub-agent and standard tool progress
   - Client can distinguish progress source via tool_call_id and agent_name

Usage:
    # Standard tool with progress updates
    async def my_tool():
        yield ToolProgress.start("search", "Starting web search...")
        # ... do work ...
        yield ToolProgress.update("search", "Found 5 results")
        # ... more work ...
        yield ToolProgress.complete("search", "Search complete", duration_ms=1500)

    # Sub-agent with progress updates
    @agent(name="research_agent")
    class ResearchAgent(BaseAgent):
        async def run(self, message: str):
            yield ToolProgress.start("research", "Starting research...")
            # ... do work ...
            yield ToolProgress.update("research", "Found relevant sources")
            # ... more work ...
            yield ToolProgress.complete("research", "Research complete")

    # For iterative work:
    for i in range(3):
        yield ToolProgress.iteration(
            "analysis",
            iteration=i+1,
            total_iterations=3,
            message=f"Analyzing result {i+1}"
        )

Important Notes:
- Progress chunks are automatically handled by ToolExecutor
- Visual treatments affect UI display
- Metadata is preserved for UI consumption
- Phases should be descriptive and consistent
- Sub-agents inherit stream handler from parent agent
- Client can distinguish progress source via tool_call_id and agent_name
"""

from typing import Dict, Any, Optional
from .models import ToolProgressChunk, ChunkType, PhaseStatus, VisualTreatment


class ToolProgress:
    """
    Helper class for tools to emit progress updates.
    
    Provides a simple API for tool authors to stream execution phase updates
    without needing to manually construct ToolProgressChunk objects.
    
    Example usage:
        yield ToolProgress.start("planning", "Analyzing research question...")
        # ... do work ...
        yield ToolProgress.complete("planning", "Strategy developed", duration_ms=2150)
    """
    
    @staticmethod
    def start(phase: str, message: str, visual: VisualTreatment = VisualTreatment.ACTIVE, metadata: Optional[Dict[str, Any]] = None) -> ToolProgressChunk:
        """
        Start a new phase.
        
        Args:
            phase: Unique phase identifier (e.g., "planning", "search_1", "analysis")
            message: Human-readable status message (e.g., "Analyzing research question...")
            visual: Visual treatment for frontend display (default: ACTIVE)
            metadata: Optional metadata (iteration counts, progress %, etc.)
            
        Returns:
            ToolProgressChunk configured for phase start
        """
        return ToolProgressChunk(
            type=ChunkType.TOOL_PROGRESS,
            tool_call_id="",  # Will be set by tool executor
            phase=phase,
            phase_name=_format_phase_name(phase),
            status=PhaseStatus.RUNNING,
            visual=visual,
            message=message,
            metadata=metadata or {}
        )
    
    @staticmethod
    def update(phase: str, message: str, visual: VisualTreatment = VisualTreatment.ACTIVE, metadata: Optional[Dict[str, Any]] = None) -> ToolProgressChunk:
        """
        Update an active phase with new information.
        
        Args:
            phase: Phase identifier (must match a previously started phase)
            message: Updated status message (e.g., "Found 8 relevant sources")
            visual: Visual treatment for frontend display (default: ACTIVE)
            metadata: Optional metadata updates
            
        Returns:
            ToolProgressChunk configured for phase update
        """
        return ToolProgressChunk(
            type=ChunkType.TOOL_PROGRESS,
            tool_call_id="",  # Will be set by tool executor
            phase=phase,
            phase_name=_format_phase_name(phase),
            status=PhaseStatus.RUNNING,
            visual=visual,
            message=message,
            metadata=metadata or {}
        )
    
    @staticmethod
    def complete(phase: str, message: str, visual: VisualTreatment = VisualTreatment.SUCCESS, duration_ms: Optional[int] = None, metadata: Optional[Dict[str, Any]] = None) -> ToolProgressChunk:
        """
        Mark a phase as completed.
        
        Args:
            phase: Phase identifier
            message: Completion message (e.g., "Research strategy developed")
            visual: Visual treatment for frontend display (default: SUCCESS)
            duration_ms: Optional phase duration in milliseconds
            metadata: Optional metadata
            
        Returns:
            ToolProgressChunk configured for phase completion
        """
        final_metadata = metadata or {}
        if duration_ms is not None:
            final_metadata['duration_ms'] = duration_ms
            
        return ToolProgressChunk(
            type=ChunkType.TOOL_PROGRESS,
            tool_call_id="",  # Will be set by tool executor
            phase=phase,
            phase_name=_format_phase_name(phase),
            status=PhaseStatus.COMPLETED,
            visual=visual,
            message=message,
            metadata=final_metadata
        )
    
    @staticmethod
    def fail(phase: str, message: str, visual: VisualTreatment = VisualTreatment.ERROR, error: Optional[str] = None, metadata: Optional[Dict[str, Any]] = None) -> ToolProgressChunk:
        """
        Mark a phase as failed.
        
        Args:
            phase: Phase identifier
            message: Failure message (e.g., "Search failed: API timeout")
            visual: Visual treatment for frontend display (default: ERROR)
            error: Optional detailed error information
            metadata: Optional metadata
            
        Returns:
            ToolProgressChunk configured for phase failure
        """
        final_metadata = metadata or {}
        if error is not None:
            final_metadata['error'] = error
            
        return ToolProgressChunk(
            type=ChunkType.TOOL_PROGRESS,
            tool_call_id="",  # Will be set by tool executor
            phase=phase,
            phase_name=_format_phase_name(phase),
            status=PhaseStatus.FAILED,
            visual=visual,
            message=message,
            metadata=final_metadata
        )
    
    @staticmethod
    def iteration(phase_base: str, iteration: int, total_iterations: int, message: str, status: PhaseStatus = PhaseStatus.RUNNING, visual: VisualTreatment = VisualTreatment.ACTIVE, metadata: Optional[Dict[str, Any]] = None) -> ToolProgressChunk:
        """
        Helper for iterative phases (e.g., search iterations, analysis cycles).
        
        Args:
            phase_base: Base phase name (e.g., "search", "analysis")
            iteration: Current iteration (1-based)
            total_iterations: Total expected iterations
            message: Status message
            status: Phase status (default: RUNNING)
            visual: Visual treatment for frontend display (default: ACTIVE)
            metadata: Optional additional metadata
            
        Returns:
            ToolProgressChunk configured for iterative phase
        """
        final_metadata = metadata or {}
        final_metadata.update({
            'iteration': iteration,
            'total_iterations': total_iterations
        })
        
        return ToolProgressChunk(
            type=ChunkType.TOOL_PROGRESS,
            tool_call_id="",  # Will be set by tool executor
            phase=f"{phase_base}_{iteration}",
            phase_name=f"{_format_phase_name(phase_base)} {iteration}/{total_iterations}",
            status=status,
            visual=visual,
            message=message,
            metadata=final_metadata
        )


def _format_phase_name(phase: str) -> str:
    """
    Convert phase identifier to human-readable name.
    
    Examples:
        "planning" -> "Planning"
        "search_1" -> "Search 1"
        "gap_analysis" -> "Gap Analysis"
    """
    # Replace underscores with spaces and title case each word
    return phase.replace('_', ' ').title()


