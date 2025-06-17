"""
Tool Progress Streaming

Ttool progress system for real-time user feedback.
Perfect for long-running tools like deep_research that need to show:
- Live progress updates
- Rich assets (URLs, documents, charts)
- Phase-based organization
- Timeline review
"""

import uuid
from typing import Any, Dict, List, Optional
from framework.models.stream_models import MessageChunk, ChunkStage, ChunkStatus
from framework.models.enums import VisualTreatment


class ToolProgress:
    """
    Simplified tool progress API for real-time updates with rich assets.
    
    Example usage in deep_research:
    
    # Phase starts
    yield ToolProgress.update("planning", "Analyzing research question...", 
                             visual=VisualTreatment.ACTIVE)
    
    # Phase completes with assets
    yield ToolProgress.complete("planning", "Research strategy developed", 
                               assets=[
                                   {"type": "list", "items": strategies, "title": "Search Strategies"}
                               ])
    
    # Search phase with URL assets
    yield ToolProgress.update("search_1", "Searching: AI trends 2024...")
    yield ToolProgress.complete("search_1", "Found 5 relevant sources",
                               assets=[
                                   {"type": "url", "url": "https://example.com", "title": "AI Report 2024"},
                                   {"type": "url", "url": "https://tech.com/ai", "title": "Tech Trends"}
                               ])
    """
    
    @staticmethod
    def update(
        phase_id: str,
        message: str,
        execution_context: Optional[Dict[str, Any]] = None,
        visual: VisualTreatment = VisualTreatment.INFO,
        assets: Optional[List[Dict[str, Any]]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        percent_complete: Optional[float] = None,
        icon: Optional[str] = None
    ) -> MessageChunk:
        """
        Update a progress phase with new information and optional assets.
        
        Args:
            phase_id: Unique identifier for this progress phase
            message: Human-readable progress message
            assets: Rich assets to display (URLs, documents, lists, etc.)
            visual: Visual treatment for the progress update
            metadata: Additional metadata for frontend display
            percent_complete: Optional completion percentage (0.0-1.0)
            icon: Optional icon name for the phase
            
        Returns:
            MessageChunk for streaming to frontend
        """
        return ToolProgress._create_progress_chunk(
            phase_id=phase_id,
            message=message,
            status=ChunkStatus.RUNNING,
            execution_context=execution_context or {},
            visual=visual,
            assets=assets or [],
            metadata=metadata or {},
            percent_complete=percent_complete,
            icon=icon
        )
    
    @staticmethod
    def complete(
        phase_id: str,
        message: str,
        execution_context: Optional[Dict[str, Any]] = None,
        visual: VisualTreatment = VisualTreatment.SUCCESS,
        assets: Optional[List[Dict[str, Any]]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        duration_ms: Optional[int] = None,
        icon: Optional[str] = None
    ) -> MessageChunk:
        """
        Mark a progress phase as completed with final assets and results.
        
        Args:
            phase_id: Unique identifier for this progress phase
            message: Human-readable completion message
            assets: Rich assets to display (URLs, documents, results, etc.)
            visual: Visual treatment for completion
            metadata: Additional metadata for frontend display
            duration_ms: Phase duration in milliseconds
            icon: Optional icon name for the phase
            
        Returns:
            MessageChunk for streaming to frontend
        """
        # Add completion indicators to metadata
        final_metadata = {
            **(metadata or {}),
            "phase_completed": True,
            "completion_time": duration_ms
        }
        
        return ToolProgress._create_progress_chunk(
            phase_id=phase_id,
            message=message,
            status=ChunkStatus.COMPLETED,
            execution_context=execution_context or {},
            visual=visual,
            assets=assets or [],
            metadata=final_metadata,
            percent_complete=1.0,
            icon=icon
        )
    
    @staticmethod
    def fail(
        phase_id: str,
        message: str,
        execution_context: Optional[Dict[str, Any]] = None,
        error: Optional[str] = None,
        visual: VisualTreatment = VisualTreatment.ERROR,
        assets: Optional[List[Dict[str, Any]]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        icon: Optional[str] = None
    ) -> MessageChunk:
        """
        Mark a progress phase as failed with error information.
        
        Args:
            phase_id: Unique identifier for this progress phase
            message: Human-readable failure message
            error: Detailed error information
            visual: Visual treatment for failure
            assets: Optional assets (logs, partial results, etc.)
            metadata: Additional metadata for frontend display
            icon: Optional icon name for the phase
            
        Returns:
            MessageChunk for streaming to frontend
        """
        # Add error information to metadata
        final_metadata = {
            **(metadata or {}),
            "phase_failed": True,
            "error_details": error
        }
        
        return ToolProgress._create_progress_chunk(
            phase_id=phase_id,
            message=message,
            status=ChunkStatus.FAILED,
            execution_context=execution_context or {},
            visual=visual,
            assets=assets or [],
            metadata=final_metadata,
            icon=icon
        )
    
    @staticmethod
    def _create_progress_chunk(
        phase_id: str,
        message: str,
        status: ChunkStatus,
        execution_context: Dict[str, Any],
        visual: VisualTreatment,
        assets: List[Dict[str, Any]],
        metadata: Dict[str, Any],
        percent_complete: Optional[float] = None,
        icon: Optional[str] = None
    ) -> MessageChunk:
        """
        Internal method to create consistent progress chunks.
        """
        from framework.models.stream_models import ExecutionContext, ExecutionType
        
        # Extract tool context from kwargs dict
        tool_call_id = execution_context.get("llm_tool_call_id")
        tool_name = execution_context.get("execution_name") or execution_context.get("tool_name", "tool")
        conversation_id = execution_context.get("conversation_id", "unknown")
        message_id = execution_context.get("message_id", "unknown")
        agent_call_id = execution_context.get("invoking_agent_call_id") or execution_context.get("call_id")
        root_call_id = execution_context.get("root_call_id") or agent_call_id
        
        # Create proper ExecutionContext object for tool progress
        exec_context = ExecutionContext.create(
            conversation_id=conversation_id,
            message_id=message_id,
            execution_type=ExecutionType.TOOL,
            execution_name=tool_name,
            call_id=tool_call_id or f"progress_{phase_id}",
            root_call_id=root_call_id,
            parent_call_id=agent_call_id
        )
        
        # Create tool progress content
        progress_content = {
            "icon": icon,
            "message": message,
            "assets": assets,
            "percent_complete": percent_complete
        }
        
        # Create display config for progress
        display_config = {
            "component_type": "tool_progress",
            "treatment": visual.value,
            "show_in_timeline": True,
            "phase_id": phase_id,  # Frontend can group by this
            "assets": assets,      # Rich assets for display
            "metadata": metadata   # Additional display hints
        }
        
        return MessageChunk.from_context(
            context=exec_context,
            stage=ChunkStage.PROGRESS,
            status=status,
            content=progress_content,
            display_config=display_config
        )


# Legacy aliases for backward compatibility during transition
ToolProgress.start = ToolProgress.update  # For tools currently using start()



