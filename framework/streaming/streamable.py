# """
# Universal Streaming Interface

# This module provides the foundational Streamable class that all components inherit from.
# It creates true "Lego-block composability" where agents, sub-agents, tools, and capabilities
# all follow the same streaming pattern and can be composed seamlessly.

# Key Features:
# 1. **Universal Interface**: Everything streams MessageChunk objects
# 2. **Automatic Context**: Execution context is automatically managed and inherited
# 3. **Zero Configuration**: Components automatically integrate with the frontend
# 4. **Composable Execution**: Any component can call any other component seamlessly
# 5. **Built-in Progress**: Progress tracking is built into the base class

# Design Philosophy:
# - Everything is a Streamable component
# - All components yield MessageChunk objects  
# - Execution context flows automatically through the hierarchy
# - Frontend is completely backend-driven via MessageChunk metadata
# - Developers focus on business logic, framework handles streaming

# Usage:
#     class MyTool(Streamable):
#         async def execute(self, **kwargs):
#             yield self.progress("Starting work...")
#             result = await do_work()
#             yield self.result(result)
            
#     class MyAgent(Streamable):
#         async def run(self, message: str):
#             yield self.start()
#             async for chunk in self.call_tool("my_tool"):
#                 yield chunk
#             yield self.complete("Done!")
# """

# import uuid
# from abc import ABC, abstractmethod
# from datetime import datetime
# from typing import Any, Dict, Optional, AsyncGenerator, Union
# from contextvars import ContextVar

# from framework.models.stream_models import MessageChunk, DisplayConfig, ExecutionContext
# from framework.models.enums import ExecutionType, ChunkStage, ChunkState, ChunkStatus
# from framework.streaming.enhanced_logger import get_logger

# logger = get_logger()

# # Global execution context for automatic inheritance
# _current_context: ContextVar[Optional[ExecutionContext]] = ContextVar('current_context', default=None)


# class Streamable(ABC):
#     """
#     Universal base class for all streaming components.
    
#     Provides automatic context management, progress tracking, and seamless composition.
#     All agents, tools, sub-agents, and capabilities inherit from this class.
#     """
    
#     def __init__(self, name: str, execution_type: ExecutionType):
#         """
#         Initialize a streamable component.
        
#         Args:
#             name: Component name for identification
#             execution_type: Type of execution (AGENT, TOOL, SUB_AGENT, etc.)
#         """
#         self.name = name
#         self.execution_type = execution_type
#         self._context: Optional[ExecutionContext] = None
    
#     # === CONTEXT MANAGEMENT ===
    
#     def _get_or_create_context(
#         self, 
#         conversation_id: str = None,
#         message_id: str = None,
#         parent_call_id: str = None,
#         root_call_id: str = None
#     ) -> ExecutionContext:
#         """Get current execution context or create new one."""
#         # Try to inherit from parent context
#         parent_context = _current_context.get()
        
#         if parent_context:
#             # Inherit from parent, create child context
#             call_id = f"{self.name}_{uuid.uuid4().hex[:8]}"
#             return ExecutionContext.create(
#                 conversation_id=conversation_id or parent_context.conversation_id,
#                 message_id=message_id or parent_context.message_id,
#                 execution_type=self.execution_type,
#                 execution_name=self.name,
#                 call_id=call_id,
#                 root_call_id=root_call_id or parent_context.root_call_id,
#                 parent_call_id=parent_call_id or parent_context.call_id
#             )
#         else:
#             # Create root context
#             call_id = f"{self.name}_{uuid.uuid4().hex[:8]}"
#             return ExecutionContext.create(
#                 conversation_id=conversation_id or "temp",
#                 message_id=message_id or "temp",
#                 execution_type=self.execution_type,
#                 execution_name=self.name,
#                 call_id=call_id,
#                 root_call_id=root_call_id or call_id,
#                 parent_call_id=parent_call_id
#             )
    
#     async def __aenter__(self):
#         """Set context when entering async context manager."""
#         parent_context = _current_context.get()
#         self._context = self._get_or_create_context()
#         _current_context.set(self._context)
#         return self
    
#     async def __aexit__(self, exc_type, exc_val, exc_tb):
#         """Restore parent context when exiting."""
#         # Restore previous context
#         parent_context = _current_context.get()
#         if parent_context and parent_context.parent_call_id:
#             # Find and restore parent context (simplified - in real implementation would maintain stack)
#             _current_context.set(None)  # For now, just clear
#         else:
#             _current_context.set(None)
    
#     # === CHUNK CREATION METHODS ===
    
#     def _create_chunk(
#         self,
#         stage: ChunkStage,
#         state: ChunkState,
#         content: Any = None,
#         status: Optional[ChunkStatus] = None,
#         display_config: Optional[Dict[str, Any]] = None
#     ) -> MessageChunk:
#         """Create a MessageChunk with current context."""
#         context = self._context or self._get_or_create_context()
        
#         return MessageChunk.from_context(
#             context=context,
#             stage=stage,
#             state=state,
#             content=content,
#             status=status,
#             display_config=display_config or {"component_type": "text"}
#         )
    
#     def start(self, message: str = None) -> MessageChunk:
#         """Create a START chunk."""
#         return self._create_chunk(
#             stage=ChunkStage.START,
#             state=ChunkState.ACTIVE,
#             content={"message": message} if message else None,
#             display_config={"component_type": "system"}
#         )
    
#     def progress(self, message: str, **kwargs) -> MessageChunk:
#         """Create a PROGRESS chunk with automatic context."""
#         return self._create_chunk(
#             stage=ChunkStage.PROGRESS,
#             state=ChunkState.ACTIVE,
#             content={"message": message, **kwargs},
#             display_config={
#                 "component_type": "tool_progress",
#                 "show_in_timeline": True
#             }
#         )
    
#     def content(self, content: Any, **display_config) -> MessageChunk:
#         """Create a CONTENT chunk."""
#         return self._create_chunk(
#             stage=ChunkStage.RESULT,
#             state=ChunkState.ACTIVE,
#             content=content,
#             display_config={
#                 "component_type": "text",
#                 "show_in_timeline": True,
#                 **display_config
#             }
#         )
    
#     def result(self, result: Any, **display_config) -> MessageChunk:
#         """Create a RESULT chunk."""
#         return self._create_chunk(
#             stage=ChunkStage.RESULT,
#             state=ChunkState.COMPLETE,
#             status=ChunkStatus.SUCCESS,
#             content=result,
#             display_config={
#                 "component_type": "json",
#                 "title": "Results",
#                 "expandable": True,
#                 **display_config
#             }
#         )
    
#     def error(self, message: str, error_type: str = "Error", **details) -> MessageChunk:
#         """Create an ERROR chunk."""
#         return self._create_chunk(
#             stage=ChunkStage.RESULT,
#             state=ChunkState.COMPLETE,
#             status=ChunkStatus.ERROR,
#             content={"error": message, "type": error_type, **details},
#             display_config={
#                 "component_type": "error",
#                 "title": error_type
#             }
#         )
    
#     def complete(self, message: str = None) -> MessageChunk:
#         """Create an END chunk."""
#         return self._create_chunk(
#             stage=ChunkStage.END,
#             state=ChunkState.COMPLETE,
#             status=ChunkStatus.SUCCESS,
#             content={"message": message} if message else None,
#             display_config={"component_type": "system"}
#         )
    
#     # === COMPOSITION METHODS ===
    
#     async def call(self, streamable: 'Streamable', **kwargs) -> AsyncGenerator[MessageChunk, None]:
#         """
#         Call another streamable component and yield all its chunks.
        
#         This is the key to composition - any component can call any other component.
#         """
#         # Set up context inheritance
#         async with streamable:
#             async for chunk in streamable.stream(**kwargs):
#                 yield chunk
    
#     async def call_tool(self, tool_name: str, **kwargs) -> AsyncGenerator[MessageChunk, None]:
#         """Call a tool by name (convenience method)."""
#         # In real implementation, this would resolve tool from registry
#         # For now, this is the interface
#         raise NotImplementedError("Tool resolution to be implemented")
    
#     # === ABSTRACT INTERFACE ===
    
#     @abstractmethod
#     async def stream(self, **kwargs) -> AsyncGenerator[MessageChunk, None]:
#         """
#         Main execution method that all components must implement.
        
#         Must yield MessageChunk objects for streaming to client.
#         """
#         pass
    
#     # === CONVENIENCE METHODS ===
    
#     async def run(self, **kwargs) -> Any:
#         """
#         Non-streaming execution that collects final result.
        
#         Useful when component is called synchronously.
#         """
#         final_result = None
        
#         async for chunk in self.stream(**kwargs):
#             # Capture final result from result chunks
#             if chunk.stage == ChunkStage.RESULT and chunk.status == ChunkStatus.SUCCESS:
#                 if hasattr(chunk.content, 'result'):
#                     final_result = chunk.content.result
#                 else:
#                     final_result = chunk.content
        
#         return final_result
    
#     def __repr__(self) -> str:
#         return f"{self.__class__.__name__}(name={self.name}, type={self.execution_type.value})"


# class StreamableTool(Streamable):
#     """Base class for all tools with built-in execution pattern."""
    
#     def __init__(self, name: str):
#         super().__init__(name, ExecutionType.TOOL)
    
#     async def stream(self, **kwargs) -> AsyncGenerator[MessageChunk, None]:
#         """Standard tool execution pattern."""
#         try:
#             yield self.start()
            
#             # Call the tool's implementation
#             async for chunk in self.execute(**kwargs):
#                 yield chunk
                
#             yield self.complete()
            
#         except Exception as e:
#             logger.error(f"Error in tool {self.name}: {e}", exc_info=True)
#             yield self.error(str(e), type(e).__name__)
    
#     @abstractmethod
#     async def execute(self, **kwargs) -> AsyncGenerator[MessageChunk, None]:
#         """Tool implementation - must yield progress, content, and results."""
#         pass


# class StreamableAgent(Streamable):
#     """Base class for all agents with built-in conversation pattern."""
    
#     def __init__(self, name: str, is_sub_agent: bool = False):
#         execution_type = ExecutionType.SUB_AGENT if is_sub_agent else ExecutionType.AGENT
#         super().__init__(name, execution_type)
    
#     async def stream(self, message: str, **kwargs) -> AsyncGenerator[MessageChunk, None]:
#         """Standard agent execution pattern."""
#         try:
#             yield self.start()
            
#             # Call the agent's implementation
#             async for chunk in self.run_conversation(message, **kwargs):
#                 yield chunk
                
#             yield self.complete()
            
#         except Exception as e:
#             logger.error(f"Error in agent {self.name}: {e}", exc_info=True)
#             yield self.error(str(e), type(e).__name__)
    
#     @abstractmethod
#     async def run_conversation(self, message: str, **kwargs) -> AsyncGenerator[MessageChunk, None]:
#         """Agent implementation - must handle conversation and yield responses."""
#         pass


# class StreamableCapability(Streamable):
#     """Base class for agent capabilities (planning, reasoning, reflection, etc.)."""
    
#     def __init__(self, name: str):
#         super().__init__(name, ExecutionType.SUB_TOOL)
    
#     async def stream(self, **kwargs) -> AsyncGenerator[MessageChunk, None]:
#         """Standard capability execution pattern."""
#         try:
#             yield self.start()
            
#             # Call the capability's implementation
#             async for chunk in self.execute(**kwargs):
#                 yield chunk
                
#             yield self.complete()
            
#         except Exception as e:
#             logger.error(f"Error in capability {self.name}: {e}", exc_info=True)
#             yield self.error(str(e), type(e).__name__)
    
#     @abstractmethod
#     async def execute(self, **kwargs) -> AsyncGenerator[MessageChunk, None]:
#         """Capability implementation - must yield progress and results."""
#         pass 