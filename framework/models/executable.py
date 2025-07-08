"""
Executable Protocol and Event System

This module provides the foundational `Executable` base class and `Event` system that serve as
the universal interface for tools, agents, and sub-agents.
"""

import uuid
import time
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any, Dict, List, Optional, AsyncGenerator, AsyncIterator, Union
from enum import Enum

from .enums import ExecutionType


class EventType(str, Enum):
    """Core event types for execution streaming."""
    START = "start"
    DELTA = "delta"
    END = "end"
    ERROR = "error"


class EventMetadata:
    """Simplified metadata for events."""
    
    def __init__(self, icon: Optional[str] = None, display_name: Optional[str] = None, 
                 type: Optional[str] = None, description: Optional[str] = None):
        self.icon = icon
        self.display_name = display_name
        self.type = type
        self.description = description


class ExecutionContext:
    """Context object containing all execution-related information."""
    
    def __init__(self, call_id: str, parent_call_id: Optional[str] = None, 
                 root_call_id: Optional[str] = None, stream: bool = True, 
                 verbose: bool = False, metadata: Optional[EventMetadata] = None,
                 conversation_id: Optional[str] = None, message_id: Optional[str] = None,
                 conversation_history: Optional[List[Dict[str, Any]]] = None):
        self.call_id = call_id
        self.parent_call_id = parent_call_id
        self.root_call_id = root_call_id or call_id
        self.stream = stream
        self.verbose = verbose
        self.metadata = metadata
        self.conversation_id = conversation_id
        self.message_id = message_id
        self.conversation_history = conversation_history or []


class Event:
    """
    Universal event object for streaming execution results.
    
    Events are the fundamental unit of communication in the streaming system.
    They represent discrete updates during execution.
    """
    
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
        role: ExecutionType,
        input: Any,
        parent_call_id: Optional[str] = None,
        root_call_id: Optional[str] = None,
        metadata: Optional[EventMetadata] = None
    ) -> "Event":
        """Create a start event with execution context."""
        return cls(
            type=EventType.START,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            content={
                "name": name,
                "role": role.value,
                "input": input
            },
            metadata=metadata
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
        duration: Optional[float] = None,
        parent_call_id: Optional[str] = None,
        root_call_id: Optional[str] = None,
        metadata: Optional[EventMetadata] = None
    ) -> "Event":
        """Create an end event with final result and duration."""
        return cls(
            type=EventType.END,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            content={
                "result": result,
                "duration": duration
            },
            metadata=metadata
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
        return cls(
            type=EventType.ERROR,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            content={
                "error_message": error_message,
                "error_type": error_type
            },
            metadata=metadata
        )


class Executable(ABC):
    """
    Base class for executable components with built-in streaming lifecycle.
    
    This class provides ONLY the shared functionality that all executables need:
    - Basic metadata (name, description, icon)
    - Execution lifecycle management (run method)
    - Event streaming infrastructure
    - Verbose logging and timeout settings
    """
    
    def __init__(
        self,
        name: Optional[str] = None,
        description: Optional[str] = None,
        icon: Optional[str] = None,
        verbose: bool = False,
        timeout: Optional[float] = None,
        **kwargs
    ):
        """
        Initialize an Executable with shared functionality only.
        
        Args:
            name: Name of the executable
            description: Description of what it does
            icon: Icon for UI display
            verbose: Enable verbose logging
            timeout: Execution timeout
            **kwargs: Additional arguments (ignored)
        """
        self.name = name or getattr(self, 'name', self.__class__.__name__)
        self.description = description or getattr(self, 'description', f"Executable: {self.name}")
        
        # Icon precedence: constructor param > class default > None
        self.icon = icon or getattr(self.__class__, '_default_icon', None)
        
        self.verbose = verbose
        self.timeout = timeout or 300  # 5 minutes default
    
    @property
    def role(self) -> ExecutionType:
        """
        Return the execution type/role of this executable.
        
        This is a default implementation that subclasses should override.
        Each subclass (Agent, Tool, SubAgent) should define its own role.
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
        conversation_history: Optional[List[Dict[str, Any]]] = None
    ) -> AsyncGenerator[Event, None]:
        """
        Execute with full lifecycle management and streaming.
        
        This method provides the unified execution interface for all executable types.
        It handles START/END events automatically and delegates business logic to _do().
        
        Streaming Control:
        - stream=True: Emit DELTA events for real-time updates
        - stream=False: Skip DELTA events, only show final result
        - verbose=True: Emit START events for execution lifecycle  
        - verbose=False: Skip START events for minimal output
        - END events: Always emitted (required for completion)
        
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
            conversation_history: Thread-safe conversation history for agents
            
        Yields:
            Event: Stream of execution events based on stream/verbose settings
        """
        # Generate unique call ID if not provided
        if call_id is None:
            call_id = str(uuid.uuid4())
        
        # Use verbose setting (parameter overrides instance setting)
        verbose = verbose or self.verbose
        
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
                type=self.role.value,
                description=self.description
            ),
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history
        )
        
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
        
        try:
            # Execute business logic and collect all delta content
            full_result = []
            async_iter = self._do(input, context)
            async for event in async_iter:
                # Control event emission based on stream and verbose parameters
                if event.type == EventType.DELTA:
                    # Only emit delta events if streaming is enabled
                    if stream:
                        yield event
                elif event.type == EventType.START:
                    # Only emit start events if verbose is enabled
                    if verbose:
                        yield event
                elif event.type == EventType.END:
                    # Emit END events based on stream and verbose settings
                    if stream:
                        # When streaming, emit all END events
                        yield event
                    elif verbose:
                        # When verbose=True but not streaming, emit all END events
                        yield event
                    elif event.call_id == call_id:
                        # When not streaming and not verbose, only emit top-level END event
                        yield event
                elif event.type == EventType.ERROR:
                    # Always emit ERROR events
                    yield event
                
                # Only collect delta content from this execution (not nested calls)
                if (event.type == EventType.DELTA and 
                    event.content is not None and 
                    event.call_id == call_id):
                    full_result.append(event.content)
            
            # Concatenate all delta content into final result
            if full_result:
                # If all content is strings, join them
                if all(isinstance(content, str) for content in full_result):
                    final_result = "".join(full_result)
                # If mixed types, return as list
                elif len(full_result) == 1:
                    final_result = full_result[0]
                else:
                    final_result = full_result
            else:
                final_result = None
            
            # Always emit END event with full accumulated result
            duration = time.time() - start_time
            yield Event.end(
                call_id=call_id,
                result=final_result,
                duration=duration,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                metadata=context.metadata
            )
            
        except Exception as e:
            # Emit ERROR event
            yield Event.error(
                call_id=call_id,
                error_message=str(e),
                error_type=type(e).__name__,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                metadata=context.metadata
            )
            
            if verbose:
                print(f"Error in {self.name}: {e}")
            
            raise
    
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


def is_executable(obj: Any) -> bool:
    """Check if an object is an Executable."""
    return isinstance(obj, Executable)


def get_executable_role(obj: Any) -> ExecutionType:
    """Get the role of an executable object."""
    if is_executable(obj):
        return obj.role
    raise ValueError(f"Object {obj} is not an Executable")


