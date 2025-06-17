"""
Streaming Models

Universal streaming chunk system for real-time communication between backend and frontend.
All streaming events use the unified MessageChunk format as defined in chunk_definitions.md.
"""

import uuid
from datetime import datetime
from typing import Any, Dict, Optional, List
import json
from pydantic import BaseModel, Field

from .enums import ExecutionType, ChunkStage, ChunkStatus, VisualTreatment
from fastapi.responses import StreamingResponse as FastAPIStreamingResponse, JSONResponse

# Get logger for SSE error handling
from framework.streaming.enhanced_logger import get_logger
logger = get_logger()

class DateTimeEncoder(json.JSONEncoder):
    """Custom JSON encoder that handles datetime objects."""
    def default(self, obj):
        if isinstance(obj, datetime):
            return obj.isoformat()
        return super().default(obj)

# === EXECUTION CONTEXT ===

class ExecutionContext(BaseModel):
    """Standardized execution context for all operations."""
    conversation_id: str
    message_id: str
    call_id: str
    root_call_id: str
    parent_call_id: Optional[str] = None
    execution_type: ExecutionType
    execution_name: str
    execution_id: str
    metadata: Dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def create(
        cls,
        conversation_id: str,
        message_id: str,
        execution_type: ExecutionType,
        execution_name: str,
        call_id: Optional[str] = None,
        root_call_id: Optional[str] = None,
        parent_call_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None
    ) -> "ExecutionContext":
        """Create a new execution context with generated IDs if not provided."""
        call_id = call_id or f"call_{uuid.uuid4().hex[:8]}"
        root_call_id = root_call_id or call_id
        execution_id = f"{execution_name}_{call_id[:8]}"
        
        return cls(
            conversation_id=conversation_id,
            message_id=message_id,
            call_id=call_id,
            root_call_id=root_call_id,
            parent_call_id=parent_call_id,
            execution_type=execution_type,
            execution_name=execution_name,
            execution_id=execution_id,
            metadata=metadata or {}
        )

# === MESSAGE CHUNK MODELS ===

class ExecutionRef(BaseModel):
    """Reference to the executing entity."""
    type: ExecutionType
    name: str
    id: str


class DisplayConfig(BaseModel):
    """Display configuration for frontend rendering."""
    component_type: str  # e.g., "text", "json", "progress", "chart", "table", etc.
    title: Optional[str] = None
    description: Optional[str] = None
    icon: Optional[str] = None
    priority: Optional[str] = None
    accent_color: Optional[str] = None
    expandable: bool = False
    interactive: bool = False
    collapsible: bool = True
    treatment: VisualTreatment = VisualTreatment.NEUTRAL
    expandable_sections: Optional[Dict[str, Dict[str, bool]]] = None
    metadata: Dict[str, Any] = Field(default_factory=dict)
    show_in_timeline: Optional[bool] = True


class ToolProgress(BaseModel):
    """Tool progress model as defined in chunk_definitions.md."""
    icon: Optional[str] = None
    message: str
    assets: Optional[List[Dict[str, Any]]] = None
    duration_ms: Optional[int] = None  # time in milliseconds
    percent_complete: Optional[float] = None  # e.g., 0.33 for 33%


class MessageChunk(BaseModel):
    """
    Universal message chunk for the consolidated chunk system.
    Matches the specification in chunk_definitions.md exactly.
    """
    conversation_id: str
    message_id: str
    call_id: str
    parent_call_id: Optional[str] = None
    root_call_id: str
    execution: ExecutionRef
    stage: ChunkStage
    status: Optional[ChunkStatus] = None 
    content: Optional[Any] = None  # ToolRequest, ToolProgress, ToolResponse, etc.
    display_config: Optional[DisplayConfig] = None
    timestamp: datetime = Field(default_factory=datetime.utcnow)

    @classmethod
    def from_context(
        cls,
        context: ExecutionContext,
        stage: ChunkStage,
        content: Optional[Any] = None,
        display_config: Optional[Dict[str, Any]] = None,
        status: Optional[ChunkStatus] = None
    ) -> "MessageChunk":
        """Create a MessageChunk from an ExecutionContext."""
        execution_ref = ExecutionRef(
            type=context.execution_type,
            name=context.execution_name,
            id=context.execution_id
        )
        
        display = None
        if display_config:
            # Ensure display_config has required fields
            if "component_type" not in display_config:
                display_config["component_type"] = "text"  # Default to text component
            display = DisplayConfig(**display_config)
        
        return cls(
            conversation_id=context.conversation_id,
            message_id=context.message_id,
            call_id=context.call_id,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            execution=execution_ref,
            stage=stage,
            status=status,
            content=content,
            display_config=display
        )


# === MESSAGE CHUNK UTILITIES ===

def create_execution_context(
    conversation_id: str,
    message_id: str,
    agent_name: str,
    execution_type: ExecutionType,
    call_id: str,
    root_call_id: Optional[str] = None,
    parent_call_id: Optional[str] = None
) -> Dict[str, Any]:
    """
    Create a standardized execution context dictionary.
    
    Args:
        conversation_id: ID of the conversation
        message_id: ID of the message
        agent_name: Name of the executing agent
        execution_type: Type of execution (agent, sub_agent, tool)
        call_id: Unique call identifier
        root_call_id: Root call identifier (defaults to call_id if not provided)
        parent_call_id: Call ID of the entity that invoked this executor (null for master)
        
    Returns:
        Dictionary with standardized execution context fields
    """
    return {
        "conversation_id": conversation_id,
        "message_id": message_id,
        "agent_name": agent_name,
        "execution_type": execution_type,
        "call_id": call_id,
        "parent_call_id": parent_call_id,
        "root_call_id": root_call_id or call_id
    }


def create_message_chunk(
    context: ExecutionContext,
    stage: str,
    status: str,
    content: str,
    display_config: Optional[Dict[str, Any]] = None,
    parent_call_id: Optional[str] = None,
    root_call_id: Optional[str] = None
) -> MessageChunk:
    """Create a message chunk from an execution context."""
    # Ensure display_config has required fields
    if display_config is None:
        display_config = {}
    if "component_type" not in display_config:
        display_config["component_type"] = "text"  # Default to text component
    
    # Create execution reference
    execution = ExecutionRef(
        type=context.execution_type,
        name=context.execution_name,
        id=context.execution_id
    )
    
    # Ensure root_call_id is set
    if root_call_id is None:
        root_call_id = context.root_call_id or context.call_id
    
    # Convert string status to enum
    try:
        status_enum = ChunkStatus(status)
    except ValueError:
        status_enum = ChunkStatus.FAILED  # Default to failed for invalid status
    
    # Convert string stage to enum
    try:
        stage_enum = ChunkStage(stage)
    except ValueError:
        stage_enum = ChunkStage.ERROR  # Default to error for invalid stage
    
    return MessageChunk(
        conversation_id=context.conversation_id,
        message_id=context.message_id,
        call_id=context.call_id,
        execution=execution,
        stage=stage_enum,
        status=status_enum,
        content=content,
        display_config=display_config,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id
    )


def create_error_chunk(
    context: ExecutionContext,
    error_message: str,
    error_type: str,
    details: Optional[Dict[str, Any]] = None
) -> MessageChunk:
    """Create an error chunk from an execution context."""
    logger.error(f"Error: {error_message}", extra={"error_type": error_type})
    
    return create_message_chunk(
        context=context,
        stage="error",
        status="error",
        content=error_message,
        display_config={
            "component_type": "error",
            "title": error_type,
            "metadata": details or {}
        }
    )


# === UTILITY FUNCTIONS ===

def is_message_chunk(obj: Any) -> bool:
    """Check if an object is a MessageChunk."""
    return isinstance(obj, MessageChunk)


def is_error_chunk(chunk: MessageChunk) -> bool:
    """Check if a chunk represents an error."""
    return chunk.stage == ChunkStage.ERROR


def is_tool_chunk(chunk: MessageChunk) -> bool:
    """Check if a chunk is from a tool execution."""
    return chunk.execution.type == ExecutionType.TOOL


def is_agent_chunk(chunk: MessageChunk) -> bool:
    """Check if a chunk is from an agent response."""
    return chunk.execution.type in [ExecutionType.AGENT, ExecutionType.SUB_AGENT]


def is_content_chunk(chunk: MessageChunk) -> bool:
    """Check if a chunk contains content/result data."""
    return chunk.stage in [ChunkStage.RESULT, ChunkStage.INPUT, ChunkStage.PROGRESS, ChunkStage.CONTENT]


# === SSE AND RESPONSE UTILITIES ===

def create_sse_response(generator) -> FastAPIStreamingResponse:
    """Create an SSE response from a generator of MessageChunk objects."""
    async def event_stream():
        try:
            async for chunk in generator:
                if isinstance(chunk, MessageChunk):
                    chunk_dict = chunk.model_dump()
                    sse_data = f"data: {json.dumps(chunk_dict, cls=DateTimeEncoder)}\n\n"
                    yield sse_data
                else:
                    logger.warning(f"Non-chunk object yielded: {type(chunk)}")
                    if hasattr(chunk, 'model_dump'):
                        chunk_dict = chunk.model_dump()
                    elif hasattr(chunk, 'to_dict'):
                        chunk_dict = chunk.to_dict()
                    elif isinstance(chunk, dict):
                        chunk_dict = chunk
                    else:
                        chunk_dict = {"data": str(chunk), "type": "unknown"}
                    
                    sse_data = f"data: {json.dumps(chunk_dict, cls=DateTimeEncoder)}\n\n"
                    yield sse_data
        except Exception as e:
            logger.error(f"Error in SSE stream: {e}", exc_info=True)
            error_context = ExecutionContext.create(
                conversation_id="system",
                message_id="system",
                execution_type=ExecutionType.AGENT,
                execution_name="system",
                call_id="system"
            )
            error_chunk = create_error_chunk(
                context=error_context,
                error_message=f"Streaming error: {str(e)}",
                error_type="StreamingError"
            )
            error_data = f"data: {json.dumps(error_chunk.model_dump(), cls=DateTimeEncoder)}\n\n"
            yield error_data

    return FastAPIStreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
        }
    )


def create_json_response(chunks: List[MessageChunk]) -> JSONResponse:
    """Create a JSON response from a list of MessageChunk objects."""
    return JSONResponse({
        "chunks": [chunk.model_dump() for chunk in chunks],
        "total": len(chunks)
    })