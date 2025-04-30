import logging
import json
from datetime import datetime
from typing import Any, Dict, Optional, List, Set
import uuid
import os
from contextvars import ContextVar
import asyncio
from .models import ToolResponse  # Add this with the other imports

# Define log event types for filtering
class LogEventType:
    # Agent events
    AGENT_START = "agent_start"
    AGENT_END = "agent_end"
    AGENT_ERROR = "agent_error"
    
    # Tool events
    TOOL_START = "tool_start"
    TOOL_END = "tool_end"
    TOOL_ERROR = "tool_error"
    
    # LLM events
    LLM_REQUEST = "llm_request"
    LLM_RESPONSE = "llm_response"
    LLM_ERROR = "llm_error"
    
    # System events
    SYSTEM_INFO = "system_info"
    SYSTEM_WARNING = "system_warning"
    SYSTEM_ERROR = "system_error"
    
    # Request events
    REQUEST_START = "request_start"
    REQUEST_END = "request_end"
    REQUEST_ERROR = "request_error"
    
    AGENT_CALL_START = "agent_call_start"
    AGENT_CALL_END = "agent_call_end"

# Context variables for request tracking
request_id_var = ContextVar('request_id', default=None)
agent_var = ContextVar('agent', default=None)
tool_var = ContextVar('tool', default=None)
conversation_id_var = ContextVar('conversation_id', default=None)
message_id_var = ContextVar('message_id', default=None)
call_id_var = ContextVar('call_id', default=None)

def json_serialize(obj):
    """JSON serializer for objects not serializable by default json code"""
    if isinstance(obj, bytes):
        return obj.decode("utf-8")
    # For any other non-serializable objects, convert to string
    return str(obj)

def serialize_tool_response(obj):
    """Handles serialization of ToolResponse objects and falls back to json_serialize"""
    if isinstance(obj, ToolResponse):
        return obj.__dict__
    return json.dumps(obj, default=json_serialize)

class EnhancedJSONFormatter(logging.Formatter):
    """Formatter that outputs JSON strings after parsing the log record."""
    
    def format(self, record):
        # Prepare base log data
        log_data = {
            'timestamp': datetime.now().isoformat(),
            'level': record.levelname,
            'logger': record.name,
            'message': record.getMessage(),
        }

        # Get IDs primarily from context, falling back to record attributes
        # This allows explicit passing in _log to override context if needed (like in the fixed streaming log)
        conversation_id = getattr(record, 'conversation_id', conversation_id_var.get(None))
        message_id = getattr(record, 'message_id', message_id_var.get(None))
        call_id = getattr(record, 'call_id', call_id_var.get(None))
        agent = getattr(record, 'agent', agent_var.get(None))
        tool = getattr(record, 'tool', tool_var.get(None))

        # Add IDs to log_data only if they exist
        if conversation_id:
            log_data['conversation_id'] = conversation_id
        if message_id:
            log_data['message_id'] = message_id
        if call_id:
            log_data['call_id'] = call_id
        if agent:
            log_data['agent'] = agent
        if tool:
            log_data['tool'] = tool
        
        # Add event type if available
        if hasattr(record, 'event') and record.event:
            log_data['event'] = record.event
        
        # Add data if available, ensuring it's JSON serializable
        if hasattr(record, 'data') and record.data:
            data = record.data
            serializable_data = None
            if isinstance(data, dict):
                serializable_data = {}
                for k, v in data.items():
                    # Ensure call_id from data doesn't overwrite primary call_id unless primary is missing
                    if k == 'call_id' and not log_data.get('call_id'):
                         log_data['call_id'] = v
                    elif not hasattr(v, '__aiter__') and not callable(v):
                        serializable_data[k] = v
            elif not hasattr(data, '__aiter__') and not callable(data):
                serializable_data = data # Handle non-dict, serializable data
            
            if serializable_data: # Only add data field if there's something to log
                log_data['data'] = serializable_data
        
        # Add exception info if available
        if record.exc_info:
            log_data['exception'] = self.formatException(record.exc_info)
        
        return json.dumps(log_data, default=serialize_tool_response)

class EnhancedLogger:
    """
    Enhanced logger that combines standard Python logging with structured logging
    and context tracking capabilities.
    """
    
    def __init__(self, name: str = 'enhanced_logger'):
        self.logger = logging.getLogger(name)
        self.name = name
        
        # Default to WARNING level for startup logs
        self.min_level = logging.WARNING
        self.logger.setLevel(self.min_level)
        
        # Filtering settings
        self.enabled_event_types: Set[str] = set()
        self.enabled_agents: Set[str] = set()
        self.enabled_tools: Set[str] = set()
        
        # Startup-specific settings
        self._startup_mode = True
        self._registered_tools = {}
        
        # Ensure we have at least one handler
        if not self.logger.handlers:
            # Add a default console handler with JSON formatter
            console_handler = logging.StreamHandler()
            console_handler.setFormatter(EnhancedJSONFormatter())
            self.logger.addHandler(console_handler)
    
    def set_verbosity(self, level: int):
        """Set the minimum log level for the logger."""
        self.min_level = level
        self.logger.setLevel(level)
    
    def register_tool(self, tool_name: str, agent_name: str):
        """Register a tool for summary logging."""
        self._registered_tools[tool_name] = {'agent': agent_name}
    
    def disable_startup_mode(self):
        """Disable startup mode and log registration summary."""
        if not self._startup_mode:
            return
            
        self._startup_mode = False
        
        # Group tools by agent
        agent_tools = {}
        for tool_name, tool_info in self._registered_tools.items():
            agent_name = tool_info.get('agent', 'unknown')
            if agent_name not in agent_tools:
                agent_tools[agent_name] = []
            agent_tools[agent_name].append(tool_name)
            
        # Log single summary
        summary = ["=== Registration Summary ==="]
        for agent_name in sorted(agent_tools.keys()):
            tools = agent_tools[agent_name]
            summary.append(f"{agent_name}: {len(tools)} tools")
        summary.append("=====================")
        
        self.info("\n".join(summary))
    
    def enable_event_types(self, event_types: List[str]):
        """Enable specific event types for logging."""
        self.enabled_event_types.update(event_types)
    
    def disable_event_types(self, event_types: List[str]):
        """Disable specific event types for logging."""
        self.enabled_event_types.difference_update(event_types)
    
    def enable_all_event_types(self):
        """Enable all event types for logging."""
        self.enabled_event_types = set()
    
    def enable_agents(self, agent_names: List[str]):
        """Enable logging for specific agents."""
        self.enabled_agents.update(agent_names)
    
    def disable_agents(self, agent_names: List[str]):
        """Disable logging for specific agents."""
        self.enabled_agents.difference_update(agent_names)
    
    def enable_tools(self, tool_names: List[str]):
        """Enable logging for specific tools."""
        self.enabled_tools.update(tool_names)
    
    def disable_tools(self, tool_names: List[str]):
        """Disable logging for specific tools."""
        self.enabled_tools.difference_update(tool_names)
    
    def should_log(self, level: str, event: Optional[str] = None) -> bool:
        """Determine if a message should be logged based on startup mode and event type."""
        if not self._startup_mode:
            # When not in startup mode, only filter out debug logs
            return level != "DEBUG"
            
        # During startup, only log critical events
        if level in ("ERROR", "CRITICAL"):
            return True
            
        # Only allow specific startup messages
        allowed_messages = {
            "Success Agents server starting up",
            "Starting server on port",
            "Lifespan startup complete"
        }
        
        return any(msg in str(event) for msg in allowed_messages)
    
    def _log(self, level: int, msg: str, event: Optional[str] = None, 
             data: Optional[Dict[str, Any]] = None, agent: Optional[str] = None, 
             tool: Optional[str] = None, exc_info: Optional[Any] = None,
             call_id: Optional[str] = None):
        """Internal logging method with context and filtering."""
        
        # Check if we should log this event
        if not self.should_log(level, event):
            return
            
        # Skip redundant logs
        if "Agent 'MasterAgent' finished run" in msg:
            return
            
        if "Agent 'MasterAgent' finished streaming run" in msg:
            return
        
        # Prepare extra data FOR THE LOG RECORD, not direct use here
        # The formatter will primarily use context variables
        extra = {
            'event': event,
            'data': data or {},
            'conversation_id': conversation_id_var.get(None),
            'message_id': message_id_var.get(None),
            'call_id': call_id or call_id_var.get(None),
            'agent': agent or agent_var.get(None),
            'tool': tool or tool_var.get(None),
        }
        
        # Adjust message for specific events if needed
        if event == LogEventType.AGENT_END:
            if data and "response_content" in data:
                # This case handles the completion log from _run_conversation_streaming
                msg = "Agent streaming response completed"
                # Actual content is in data['response_content'], handled by formatter
            elif data and "response" in data:
                response = data['response']
                if hasattr(response, '__aiter__'):
                    msg = "Agent streaming response started"
                elif response is not None:
                    msg = "Agent run completed (non-streaming)"
                    # Actual response in data['response'], handled by formatter
                # else: keep original msg if response is None
            # else: No response data, keep original message

        # Log the message
        self.logger.log(level, msg, extra=extra, exc_info=exc_info)
    
    def debug(self, msg: str, event: Optional[str] = None, 
              data: Optional[Dict[str, Any]] = None, agent: Optional[str] = None, 
              tool: Optional[str] = None, call_id: Optional[str] = None):
        """Log a debug message."""
        self._log(logging.DEBUG, msg, event, data, agent, tool, call_id=call_id)
    
    def info(self, msg: str, event: Optional[str] = None, 
             data: Optional[Dict[str, Any]] = None, agent: Optional[str] = None, 
             tool: Optional[str] = None, call_id: Optional[str] = None):
        """Log an info message."""
        self._log(logging.INFO, msg, event, data, agent, tool, call_id=call_id)
    
    def warning(self, msg: str, event: Optional[str] = None, 
                data: Optional[Dict[str, Any]] = None, agent: Optional[str] = None, 
                tool: Optional[str] = None, call_id: Optional[str] = None):
        """Log a warning message."""
        self._log(logging.WARNING, msg, event, data, agent, tool, call_id=call_id)
    
    def error(self, msg: str, event: Optional[str] = None, 
              data: Optional[Dict[str, Any]] = None, agent: Optional[str] = None, 
              tool: Optional[str] = None, exc_info: Optional[Any] = True, call_id: Optional[str] = None):
        """Log an error message."""
        self._log(logging.ERROR, msg, event, data, agent, tool, exc_info, call_id=call_id)
    
    def critical(self, msg: str, event: Optional[str] = None, 
                data: Optional[Dict[str, Any]] = None, agent: Optional[str] = None, 
                tool: Optional[str] = None, exc_info: Optional[Any] = True, call_id: Optional[str] = None):
        """Log a critical message."""
        self._log(logging.CRITICAL, msg, event, data, agent, tool, exc_info, call_id=call_id)
    
    def exception(self, msg: str, event: Optional[str] = None, 
                 data: Optional[Dict[str, Any]] = None, agent: Optional[str] = None, 
                 tool: Optional[str] = None, call_id: Optional[str] = None):
        """Log an exception message."""
        self._log(logging.ERROR, msg, event, data, agent, tool, exc_info=True, call_id=call_id)
    
    def log(self, level: int, msg: str, event: Optional[str] = None, 
            data: Optional[Dict[str, Any]] = None, agent: Optional[str] = None, 
            tool: Optional[str] = None, exc_info: Optional[Any] = None, call_id: Optional[str] = None):
        """Log a message at the specified level."""
        self._log(level, msg, event, data, agent, tool, exc_info, call_id=call_id)
    
    def with_context(self, conversation_id: Optional[str] = None,
                     message_id: Optional[str] = None,
                     call_id: Optional[str] = None,
                     agent: Optional[str] = None, tool: Optional[str] = None):
        """
        Create a context manager for setting log context variables.
        Usage:
            with logger.with_context(conversation_id="abc", message_id="xyz", call_id="123"):
                logger.info("Processing request")
        """
        class ContextManager:
            def __init__(self, logger, conversation_id, message_id, call_id, agent, tool):
                self.logger = logger
                self.conversation_id = conversation_id
                self.message_id = message_id
                self.call_id = call_id
                self.agent = agent
                self.tool = tool
                self.tokens = {}
            
            def __enter__(self):
                if self.conversation_id is not None:
                    self.tokens['conversation_id'] = conversation_id_var.set(self.conversation_id)
                if self.message_id is not None:
                    self.tokens['message_id'] = message_id_var.set(self.message_id)
                if self.call_id is not None:
                    self.tokens['call_id'] = call_id_var.set(self.call_id)
                if self.agent is not None:
                    self.tokens['agent'] = agent_var.set(self.agent)
                if self.tool is not None:
                    self.tokens['tool'] = tool_var.set(self.tool)
                return self.logger
            
            def __exit__(self, exc_type, exc_val, exc_tb):
                if 'conversation_id' in self.tokens:
                    conversation_id_var.reset(self.tokens['conversation_id'])
                if 'message_id' in self.tokens:
                    message_id_var.reset(self.tokens['message_id'])
                if 'call_id' in self.tokens:
                    call_id_var.reset(self.tokens['call_id'])
                if 'agent' in self.tokens:
                    agent_var.reset(self.tokens['agent'])
                if 'tool' in self.tokens:
                    tool_var.reset(self.tokens['tool'])
        
        return ContextManager(self, conversation_id, message_id, call_id, agent, tool)

# Create a singleton instance
logger = EnhancedLogger('app')

def get_logger() -> EnhancedLogger:
    """Get the global enhanced logger instance."""
    return logger 