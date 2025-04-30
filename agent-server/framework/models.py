from typing import Dict, List, Any, Optional, Union
from pydantic import BaseModel, Field
import uuid
from datetime import datetime

class HistoryMessage(BaseModel):
    """Enhanced history message with support for nested agent and tool calls."""
    role: str
    content: str
    message_id: str = Field(default_factory=lambda: f"msg_{uuid.uuid4().hex[:8]}")
    tool_results: Optional[List['ToolResponse']] = None
    tool_calls: Optional[List[Dict[str, Any]]] = None
    tool_call_id: Optional[str] = None
    parent_call_id: Optional[str] = None  # Track parent call for nesting
    call_depth: Optional[int] = 0  # Track nesting depth
    timestamp: Optional[datetime] = Field(default_factory=datetime.now)
    conversation_id: Optional[str] = None  # Track conversation across the system
    error: Optional[str] = None
    error_type: Optional[str] = None

class AgentRequest(BaseModel):
    """Request to an agent."""
    message: str
    message_id: Optional[str] = Field(default_factory=lambda: f"msg_{uuid.uuid4().hex[:8]}")
    enabled_tools: List[str] = []
    history: List[HistoryMessage] = []
    stream: bool = True
    context: Optional[Dict[str, Any]] = None
    conversation_id: Optional[str] = Field(default_factory=lambda: f"conv_{uuid.uuid4().hex[:8]}")
    error: Optional[str] = None
    error_type: Optional[str] = None

class AgentResponse(BaseModel):
    """Response from an agent."""
    content: str
    message_id: str = Field(default_factory=lambda: f"msg_{uuid.uuid4().hex[:8]}")
    tool_results: List['ToolResponse'] = []
    conversation_id: Optional[str] = None
    timestamp: Optional[datetime] = Field(default_factory=datetime.now)
    error: Optional[str] = None
    error_type: Optional[str] = None

class ToolRequest(BaseModel):
    """Request to a tool."""
    name: str
    arguments: Dict[str, Any]
    call_id: Optional[str] = Field(default_factory=lambda: f"call_{uuid.uuid4().hex[:8]}")
    parent_call_id: Optional[str] = None
    call_depth: Optional[int] = 0
    timestamp: Optional[datetime] = Field(default_factory=datetime.now)
    error: Optional[str] = None
    error_type: Optional[str] = None
    conversation_id: Optional[str] = None  # Link to the parent conversation

class ToolResponse(BaseModel):
    """Response from a tool."""
    name: str
    result: Any
    call_id: Optional[str] = None
    parent_call_id: Optional[str] = None
    call_depth: Optional[int] = 0
    timestamp: Optional[datetime] = Field(default_factory=datetime.now)
    error: Optional[str] = None
    error_type: Optional[str] = None
    conversation_id: Optional[str] = None  # Link to the parent conversation 