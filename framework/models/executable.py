"""
Executable Protocol and Event System

This module provides the foundational `Executable` base class and `Event` system that serve as
the universal interface for tools, agents, and sub-agents.

This module focuses solely on execution lifecycle management and event streaming,
with other concerns handled by dedicated modules:
- LLM features: framework.llm.token_counter, framework.llm.cost_calculator
- Reliability patterns: framework.reliability.*
- Monitoring: framework.reliability.health_monitor
"""

import uuid
import time
import asyncio
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any, Dict, List, Optional, AsyncGenerator, AsyncIterator, Union
from enum import Enum

from .enums import ExecutionType

# Import cancellation utilities - we'll handle missing module later if needed
from ..cancellation import register_call, deregister_call, OperationCancelled

# Constants
DEFAULT_TIMEOUT_SECONDS = 300  # 5 minutes default timeout

class EventType(str, Enum):
    """Core event types for execution streaming."""
    START = "start"
    DELTA = "delta"
    END = "end"
    ERROR = "error"
    
    # Approval workflow events
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_PENDING = "approval_pending"
    APPROVAL_APPROVED = "approval_approved"
    APPROVAL_DENIED = "approval_denied"
    APPROVAL_MODIFIED = "approval_modified"
    APPROVAL_TIMEOUT = "approval_timeout"
    APPROVAL_BYPASSED = "approval_bypassed"
    APPROVAL_ESCALATED = "approval_escalated"

class EventMetadata:
    """Metadata for events."""
    
    def __init__(self, icon: Optional[str] = None, display_name: Optional[str] = None, 
                 description: Optional[str] = None, content_type: Optional[str] = None,
                 icon_color: Optional[str] = None, animation_type: Optional[str] = None):
        self.icon = icon
        self.display_name = display_name
        self.description = description
        self.content_type = content_type
        self.icon_color = icon_color
        self.animation_type = animation_type

class ExecutionContext:
    """Context object containing all execution-related information and metrics collection."""
    
    def __init__(self, call_id: str, parent_call_id: Optional[str] = None, 
                 root_call_id: Optional[str] = None, stream: bool = True, 
                 verbose: bool = False, metadata: Optional[EventMetadata] = None,
                 conversation_id: Optional[str] = None, message_id: Optional[str] = None,
                 conversation_history: Optional[List[Dict[str, Any]]] = None,
                 cancellation_token: Optional[asyncio.Event] = None):
        self.call_id = call_id
        self.parent_call_id = parent_call_id
        self.root_call_id = root_call_id or call_id
        self.stream = stream
        self.verbose = verbose
        self.metadata = metadata
        self.conversation_id = conversation_id
        self.message_id = message_id
        self.conversation_history = conversation_history or []
        self.cancellation_token = cancellation_token
        
        # Metrics collector for the entire execution tree
        self.metrics_collector = {
            "total_tokens": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_cost": 0.0,
            "llm_calls": 0,
            "models_used": set(),
            "context_window_size": None,
            "context_usage_percentage": None
        }
        
        # Custom metrics for storing additional execution information
        self.custom_metrics = {}
    
    def add_llm_metrics(self, input_tokens: int, output_tokens: int, cost: float, model: str,
                        context_window_size: Optional[int] = None, context_usage_percentage: Optional[float] = None):
        """Add LLM usage metrics to the execution context."""
        self.metrics_collector["input_tokens"] += input_tokens
        self.metrics_collector["output_tokens"] += output_tokens
        self.metrics_collector["total_tokens"] += input_tokens + output_tokens
        self.metrics_collector["total_cost"] += cost
        self.metrics_collector["llm_calls"] += 1
        self.metrics_collector["models_used"].add(model)
        
        # Update context window metrics (use latest values from most recent call)
        if context_window_size is not None:
            self.metrics_collector["context_window_size"] = context_window_size
        if context_usage_percentage is not None:
            self.metrics_collector["context_usage_percentage"] = context_usage_percentage
    
    def get_llm_metrics(self) -> Dict[str, Any]:
        """Get aggregated LLM metrics from the execution context."""
        return {
            "total_tokens": self.metrics_collector["total_tokens"],
            "input_tokens": self.metrics_collector["input_tokens"],
            "output_tokens": self.metrics_collector["output_tokens"],
            "total_cost": self.metrics_collector["total_cost"],
            "llm_calls": self.metrics_collector["llm_calls"],
            "models_used": list(self.metrics_collector["models_used"]),
            "context_window_size": self.metrics_collector["context_window_size"],
            "context_usage_percentage": self.metrics_collector["context_usage_percentage"]
        }
    
    def add_custom_metric(self, key: str, value: Any):
        """Add a custom metric to the execution context."""
        self.custom_metrics[key] = value
    
    def get_custom_metrics(self) -> Dict[str, Any]:
        """Get all custom metrics from the execution context."""
        return self.custom_metrics

class ExecutionMetrics:
    """Comprehensive metrics for execution performance and LLM usage."""
    
    def __init__(
        self,
        duration: Optional[float] = None,
        success: bool = True,
        error_type: Optional[str] = None,
        error_message: Optional[str] = None,
        # LLM metrics
        total_tokens: Optional[int] = None,
        input_tokens: Optional[int] = None,
        output_tokens: Optional[int] = None,
        total_cost: Optional[float] = None,
        llm_calls: Optional[int] = None,
        models_used: Optional[List[str]] = None,
        # Context window metrics
        context_window_size: Optional[int] = None,
        context_usage_percentage: Optional[float] = None,
        # Custom metrics
        custom_metrics: Optional[Dict[str, Any]] = None
    ):
        self.duration = duration
        self.success = success
        self.error_type = error_type
        self.error_message = error_message
        
        # LLM metrics
        self.total_tokens = total_tokens or 0
        self.input_tokens = input_tokens or 0
        self.output_tokens = output_tokens or 0
        self.total_cost = total_cost or 0.0
        self.llm_calls = llm_calls or 0
        self.models_used = models_used or []
        
        # Context window metrics
        self.context_window_size = context_window_size
        self.context_usage_percentage = context_usage_percentage
        
        # Custom metrics
        self.custom_metrics = custom_metrics or {}
        self.timestamp = datetime.utcnow()
    
    def add_custom_metric(self, key: str, value: Any):
        """Add a custom metric."""
        self.custom_metrics[key] = value
    
    def to_dict(self) -> Dict[str, Any]:
        """Convert to dictionary for event content."""
        return {
            "duration": self.duration,
            "success": self.success,
            "error_type": self.error_type,
            "error_message": self.error_message,
            # LLM metrics
            "total_tokens": self.total_tokens,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_cost": self.total_cost,
            "llm_calls": self.llm_calls,
            "models_used": self.models_used,
            # Context window metrics
            "context_window_size": self.context_window_size,
            "context_usage_percentage": self.context_usage_percentage,
            # Custom metrics
            "custom_metrics": self.custom_metrics,
            "timestamp": self.timestamp.isoformat()
        }

class Event:
    """Universal event object for streaming execution results."""
    
    def __init__(self, type: EventType, call_id: str, parent_call_id: Optional[str] = None,
                 root_call_id: Optional[str] = None, content: Optional[Any] = None,
                 metadata: Optional[EventMetadata] = None, timestamp: Optional[datetime] = None):
        self.type = type
        self.call_id = call_id
        self.parent_call_id = parent_call_id
        self.root_call_id = root_call_id
        self.content = content
        self.metadata = metadata
        self.timestamp = timestamp or datetime.utcnow()
    
    @classmethod
    def start(
        cls, 
        call_id: str,
        name: str,
        role: Union[ExecutionType, str],
        input: Any,
        parent_call_id: Optional[str] = None,
        root_call_id: Optional[str] = None,
        metadata: Optional[EventMetadata] = None
    ) -> "Event":
        """Create a start event with execution context."""
        role_value = role.value if hasattr(role, "value") else str(role)
        
        # Ensure START events always have content_type="json" since they always contain a dict
        if metadata is not None:
            # Create a copy to avoid modifying the original metadata
            start_metadata = EventMetadata(
                icon=metadata.icon,
                display_name=metadata.display_name,
                description=metadata.description,
                content_type="json",  # Always json for START events
                icon_color=metadata.icon_color,
                animation_type=metadata.animation_type
            )
        else:
            start_metadata = EventMetadata(content_type="json")
        
        return cls(
            type=EventType.START,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            content={
                "name": name,
                "role": role_value,
                "input": input
            },
            metadata=start_metadata
        )
    
    @classmethod
    def delta(
        cls, 
        call_id: str,
        content: Any,
        parent_call_id: Optional[str] = None,
        root_call_id: Optional[str] = None,
        metadata: Optional[EventMetadata] = None
    ) -> "Event":
        """Create a delta event with incremental content."""
        return cls(
            type=EventType.DELTA,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            content=content,
            metadata=metadata
        )
    
    @classmethod
    def end(
        cls, 
        call_id: str,
        result: Any = None,
        metrics: Optional[ExecutionMetrics] = None,
        parent_call_id: Optional[str] = None,
        root_call_id: Optional[str] = None,
        metadata: Optional[EventMetadata] = None
    ) -> "Event":
        """Create an end event with final result and metrics."""
        content = {"result": result}
        
        if metrics:
            content.update(metrics.to_dict())
        
        # Ensure END events always have content_type="json" since they always contain a dict
        if metadata is not None:
            # Create a copy to avoid modifying the original metadata
            end_metadata = EventMetadata(
                icon=metadata.icon,
                display_name=metadata.display_name,
                description=metadata.description,
                content_type="json",  # Always json for END events
                icon_color=metadata.icon_color,
                animation_type=metadata.animation_type
            )
        else:
            end_metadata = EventMetadata(content_type="json")
            
        return cls(
            type=EventType.END,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            content=content,
            metadata=end_metadata
        )
    
    @classmethod
    def error(
        cls, 
        call_id: str,
        error_message: str, 
        error_type: str = "ExecutionError",
        parent_call_id: Optional[str] = None,
        root_call_id: Optional[str] = None,
        metadata: Optional[EventMetadata] = None
    ) -> "Event":
        """Create an error event."""
        
        # Ensure ERROR events always have content_type="json" since they always contain a dict
        if metadata is not None:
            # Create a copy to avoid modifying the original metadata
            error_metadata = EventMetadata(
                icon=metadata.icon,
                display_name=metadata.display_name,
                description=metadata.description,
                content_type="json",  # Always json for ERROR events
                icon_color=metadata.icon_color,
                animation_type=metadata.animation_type
            )
        else:
            error_metadata = EventMetadata(content_type="json")
        
        return cls(
            type=EventType.ERROR,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            content={
                "error_message": error_message,
                "error_type": error_type
            },
            metadata=error_metadata
        )

class Executable(ABC):
    """
    Clean, focused base class for executable components.
    
    This class provides ONLY the core execution functionality:
    - Basic metadata (name, description, icon)
    - Execution lifecycle management (run method)
    - Event streaming infrastructure
    - Simple performance metrics
    
    Production features are handled by separate modules:
    - LLM token counting/cost: framework.llm.*
    - Rate limiting: framework.reliability.rate_limiter
    - Circuit breakers: framework.reliability.circuit_breaker
    - Health monitoring: framework.reliability.health_monitor
    """
    
    def __init__(
        self,
        name: Optional[str] = None,
        description: Optional[str] = None,
        icon: Optional[str] = None,
        verbose: bool = False,
        timeout: Optional[float] = None,
        enable_metrics: bool = True,
        **kwargs
    ):
        """
        Initialize an Executable with core functionality.
        
        Args:
            name: Name of the executable
            description: Description of what it does
            icon: Icon for UI display
            verbose: Enable verbose logging
            timeout: Execution timeout in seconds
            enable_metrics: Enable basic metrics collection
            **kwargs: Additional arguments (for backward compatibility)
        """
        self.name = name or getattr(self, 'name', self.__class__.__name__)
        self.description = description or getattr(self, 'description', f"Executable: {self.name}")
        
        # Icon precedence: constructor param > class default > None
        self.icon = icon or getattr(self.__class__, '_default_icon', None)
        
        self.verbose = verbose
        self.timeout = timeout or DEFAULT_TIMEOUT_SECONDS  # 5 minutes default
        self.enable_metrics = enable_metrics
        
        # Simple metrics tracking
        self.request_count = 0
        self.total_duration = 0.0
        self.success_count = 0
        self.error_count = 0
    
    @property
    def role(self) -> ExecutionType:
        """
        Return the execution type/role of this executable.
        
        Subclasses should override this to define their specific role.
        """
        # Try to get role from class attribute first
        class_role = getattr(self.__class__, '_role', None)
        if class_role is not None:
            return class_role
        
        # If no role is defined, this is an implementation error
        raise NotImplementedError(
            f"{self.__class__.__name__} must define a 'role' property or '_role' class attribute"
        )
    
    async def run(
        self,
        input: str,
        *,
        stream: bool = True,
        verbose: bool = False,
        call_id: Optional[str] = None,
        parent_call_id: Optional[str] = None,
        root_call_id: Optional[str] = None,
        metadata: Optional[EventMetadata] = None,
        conversation_id: Optional[str] = None,
        message_id: Optional[str] = None,
        conversation_history: Optional[List[Dict[str, Any]]] = None,
        **kwargs
    ) -> AsyncGenerator[Event, None]:
        """
        Execute with full lifecycle management and streaming.
        
        This method provides the unified execution interface for all executable types.
        It handles START/END events automatically and delegates business logic to _do().
        
        Args:
            input: Input to process
            stream: Whether to emit DELTA events (incremental updates)
            verbose: Whether to emit START events (lifecycle info)
            call_id: Unique identifier for this execution
            parent_call_id: Parent execution ID for nesting
            root_call_id: Root execution ID for the entire call chain
            metadata: Additional metadata
            conversation_id: Conversation context ID
            message_id: Message context ID
            conversation_history: Thread-safe conversation history
            
        Yields:
            Event: Stream of execution events
        """
        # Generate unique call ID if not provided
        if call_id is None:
            call_id = str(uuid.uuid4())
        
        # Use verbose setting (parameter overrides instance setting)
        verbose = verbose or self.verbose
        
        # Register call for cancellation tracking and get cancellation token
        cancellation_token = await register_call(call_id)
        
        # Create execution context
        context = ExecutionContext(
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id or call_id,
            stream=stream,
            verbose=verbose,
            metadata=metadata or EventMetadata(
                icon=self.icon,
                display_name=self.name,
                description=self.description
            ),
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history,
            cancellation_token=cancellation_token
        )

        # Set a sensible default content type for inputs if not provided
        try:
            if getattr(context.metadata, "content_type", None) is None:
                context.metadata.content_type = (
                    "json" if isinstance(input, (dict, list)) else "text"
                )
        except Exception:
            # Never let metadata issues break execution
            pass
        
        # Emit START event (controlled by verbose)
        if verbose:
            yield Event.start(
                call_id=call_id,
                name=self.name,
                role=self.role,
                input=input,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                metadata=context.metadata
            )
        
        start_time = time.time()
        success = True
        final_result = None  # Initialize final_result before try block to avoid UnboundLocalError
        
        try:
            # Execute business logic and collect all content
            full_result = []
            
            async for event in self._do(input, context, **kwargs):
                # Check for cancellation before processing each event
                # This provides responsive cancellation for all executable types
                if context.cancellation_token and context.cancellation_token.is_set():
                    raise OperationCancelled(context.call_id)
                
                # Control event emission based on stream and verbose parameters
                if event.type == EventType.DELTA:
                    if stream:
                        yield event
                elif event.type == EventType.START:
                    if verbose:
                        yield event
                elif event.type == EventType.END:
                    if stream or verbose or event.call_id == call_id:
                        yield event
                elif event.type == EventType.ERROR:
                    yield event
                else:
                    # Pass through other event types
                    yield event
                
                # Collect delta content from this execution (not nested calls)
                if (event.type == EventType.DELTA and 
                    event.content is not None and 
                    event.call_id == call_id):
                    full_result.append(event.content)
            
            # Process final result and standardize for consistent END event format
            if full_result:
                # Determine aggregation strategy based on content types
                if len(full_result) == 1:
                    # Single delta - use content directly
                    raw_result = full_result[0]
                elif all(isinstance(content, str) for content in full_result):
                    # All strings - concatenate and try to parse as JSON
                    concatenated = "".join(full_result)
                    from ..utils.serialization import safe_json_loads
                    raw_result = safe_json_loads(concatenated) or concatenated
                else:
                    # Mixed types or multiple non-strings - use last non-string or concatenate strings
                    # This handles streaming tools that yield strings + final dict
                    non_string_items = [item for item in full_result if not isinstance(item, str)]
                    if non_string_items:
                        # Use the last non-string item (typically the final parsed result)
                        raw_result = non_string_items[-1]
                    else:
                        # Fallback to list if no clear strategy applies
                        raw_result = full_result
                
                # Event.end() will wrap this in {"result": ...}, so pass raw result
                final_result = raw_result
            else:
                # No deltas - tool returned a direct value (rare case)
                final_result = None
            
            # Update metrics
            self.success_count += 1
            
        except OperationCancelled:
            success = False
            final_result = None
            self.error_count += 1
            
            # Emit cancellation event (treated as error type but with specific message)
            yield Event.error(
                call_id=call_id,
                error_message=f"Operation cancelled by user request",
                error_type="OperationCancelled",
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                metadata=context.metadata
            )
            
            # Don't re-raise cancellation exceptions - they are expected
            return
            
        except Exception as e:
            success = False
            final_result = None
            self.error_count += 1
            
            # Emit ERROR event
            yield Event.error(
                call_id=call_id,
                error_message=str(e),
                error_type=type(e).__name__,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                metadata=context.metadata
            )
            
            raise
        
        finally:
            # Clean up cancellation registration
            await deregister_call(call_id)
            
            # Always update basic metrics
            duration = time.time() - start_time
            self.request_count += 1
            self.total_duration += duration
            
            if success:
                # Check if final_result indicates an error (dict with "error" key)
                has_error = isinstance(final_result, dict) and "error" in final_result
                result = success and not has_error
                
                # Create comprehensive metrics from context
                if self.enable_metrics:
                    llm_metrics = context.get_llm_metrics()
                    error_message = None
                    if has_error and isinstance(final_result, dict):
                        error_message = str(final_result.get("error", ""))
                    
                    metrics = ExecutionMetrics(
                        duration=duration,
                        success=result,
                        error_type="ToolError" if has_error else None,
                        error_message=error_message,
                        # Include LLM metrics from context
                        total_tokens=llm_metrics["total_tokens"],
                        input_tokens=llm_metrics["input_tokens"],
                        output_tokens=llm_metrics["output_tokens"],
                        total_cost=llm_metrics["total_cost"],
                        llm_calls=llm_metrics["llm_calls"],
                        models_used=llm_metrics["models_used"],
                        # Include context window metrics
                        context_window_size=llm_metrics["context_window_size"],
                        context_usage_percentage=llm_metrics["context_usage_percentage"],
                        # Include any per-request custom metrics (e.g., primary_* fields)
                        custom_metrics=context.get_custom_metrics()
                    )
                else:
                    metrics = None
                
                # Always emit END event

                yield Event.end(
                    call_id=call_id,
                    result=final_result,
                    metrics=metrics,
                    parent_call_id=parent_call_id,
                    root_call_id=root_call_id,
                    metadata=context.metadata
                )
    
    def get_performance_stats(self) -> Dict[str, Any]:
        """Get basic performance statistics."""
        avg_duration = self.total_duration / self.request_count if self.request_count > 0 else 0.0
        success_rate = self.success_count / self.request_count if self.request_count > 0 else 0.0
        
        return {
            "name": self.name,
            "total_requests": self.request_count,
            "success_count": self.success_count,
            "error_count": self.error_count,
            "success_rate": success_rate,
            "total_duration": self.total_duration,
            "avg_duration": avg_duration
        }
    
    def reset_stats(self):
        """Reset performance statistics."""
        self.request_count = 0
        self.total_duration = 0.0
        self.success_count = 0
        self.error_count = 0
    
    def to_dict(self) -> Dict[str, Any]:
        """
        Convert to dictionary for API responses.
        
        Returns:
            Dictionary with basic executable information
        """
        return {
            "name": self.name,
            "description": self.description,
            "icon": self.icon,
            "role": self.role.value,
            "performance_stats": self.get_performance_stats()
        }
    

    @abstractmethod
    async def _do(
        self,
        input: str,
        context: ExecutionContext
    ) -> AsyncIterator[Event]:
        """
        Execute the core business logic.
        
        Subclasses implement this method to define their specific behavior.
        This method should yield Event.delta() for incremental results.
        
        Args:
            input: Input to process
            context: Execution context with metadata
            
        Yields:
            Event: Delta events with incremental results
        """
        raise NotImplementedError("Subclasses must implement _do method")
        yield  # This line will never be reached but satisfies the type checker
    
    def __repr__(self) -> str:
        return f"{self.__class__.__name__}(name={self.name})"

# Utility functions
def is_executable(obj: Any) -> bool:
    """Check if an object is an Executable."""
    return isinstance(obj, Executable)

def get_executable_role(obj: Any) -> ExecutionType:
    """Get the role of an executable object."""
    if is_executable(obj):
        return obj.role
    raise ValueError(f"Object {obj} is not an Executable")

# Export core classes
__all__ = [
    'EventType',
    'EventMetadata', 
    'ExecutionContext',
    'ExecutionMetrics',
    'Event',
    'Executable',
    'is_executable',
    'get_executable_role'
]


