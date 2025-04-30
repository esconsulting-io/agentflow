import time
import uuid
from typing import Dict, List, Any, Optional, Union
from datetime import datetime

from framework.enhanced_logger import get_logger, LogEventType

# Get the enhanced logger
logger = get_logger()

class CallTracker:
    """
    Tracks relationships between calls and manages timing information.
    This class helps maintain the hierarchy of agent and tool calls.
    """
    
    def __init__(self):
        self.call_counter = 0
        self.active_calls = {}
        self.conversation_id = f"conv_{uuid.uuid4().hex[:8]}"
        logger.info(f"Initialized CallTracker with conversation ID: {self.conversation_id}", 
                   event=LogEventType.SYSTEM_INFO,
                   data={"conversation_id": self.conversation_id})
    
    def get_conversation_id(self) -> str:
        """Get the current conversation ID."""
        return self.conversation_id
    
    def start_call(self, call_type: str, parent_id: Optional[str] = None, 
                  agent_name: Optional[str] = None, tool_name: Optional[str] = None,
                  message: Optional[str] = None) -> str:
        """
        Start tracking a new call.
        
        Args:
            call_type: Type of call ('agent' or 'tool')
            parent_id: ID of the parent call (if any)
            agent_name: Name of the agent making the call
            tool_name: Name of the tool being called
            message: Optional message associated with the call
            
        Returns:
            The ID of the new call
        """
        call_id = f"{call_type}_{uuid.uuid4().hex[:8]}"
        
        # Create call record
        self.active_calls[call_id] = {
            "type": call_type,
            "parent_id": parent_id,
            "agent_name": agent_name,
            "tool_name": tool_name,
            "message": message,
            "start_time": time.time(),
            "children": [],
            "status": "started",
            "conversation_id": self.conversation_id,
            "tool_results": [],
            "error": None
        }
        
        # Update parent's children list if parent exists
        if parent_id and parent_id in self.active_calls:
            self.active_calls[parent_id]["children"].append(call_id)
            
            # Calculate call depth based on parent
            parent_depth = self.active_calls[parent_id].get("depth", 0)
            self.active_calls[call_id]["depth"] = parent_depth + 1
        else:
            # Root call has depth 0
            self.active_calls[call_id]["depth"] = 0
        
        # Log the call start
        if call_type == "agent":
            logger.info(f"Started agent call: {call_id}", 
                       event=LogEventType.AGENT_START,
                       data={
                           "call_id": call_id,
                           "parent_id": parent_id,
                           "depth": self.active_calls[call_id]["depth"],
                           "conversation_id": self.conversation_id
                       },
                       agent=agent_name)
        elif call_type == "tool":
            logger.info(f"Started tool call: {call_id}", 
                       event=LogEventType.TOOL_START,
                       data={
                           "call_id": call_id,
                           "parent_id": parent_id,
                           "depth": self.active_calls[call_id]["depth"],
                           "conversation_id": self.conversation_id
                       },
                       agent=agent_name,
                       tool=tool_name)
        
        return call_id
    
    def end_call(self, call_id: str, result: Optional[Any] = None, 
                error: Optional[Exception] = None) -> Dict[str, Any]:
        """
        End tracking a call and record its result or error.
        
        Args:
            call_id: ID of the call to end
            result: Result of the call (if successful)
            error: Exception that occurred (if failed)
            
        Returns:
            The call record
        """
        if call_id not in self.active_calls:
            logger.warning(f"Attempted to end unknown call: {call_id}", 
                         event=LogEventType.SYSTEM_WARNING)
            return {}
        
        call_record = self.active_calls[call_id]
        call_record["end_time"] = time.time()
        call_record["duration"] = call_record["end_time"] - call_record["start_time"]
        
        if error:
            call_record["status"] = "error"
            call_record["error"] = str(error)
            
            # Log the error
            if call_record["type"] == "agent":
                logger.exception(f"Agent call failed: {call_id}", 
                               event=LogEventType.AGENT_ERROR,
                               data={
                                   "call_id": call_id,
                                   "error": str(error),
                                   "duration": call_record["duration"],
                                   "conversation_id": self.conversation_id
                               },
                               agent=call_record.get("agent_name"))
            elif call_record["type"] == "tool":
                logger.exception(f"Tool call failed: {call_id}", 
                               event=LogEventType.TOOL_ERROR,
                               data={
                                   "call_id": call_id,
                                   "error": str(error),
                                   "duration": call_record["duration"],
                                   "conversation_id": self.conversation_id
                               },
                               agent=call_record.get("agent_name"),
                               tool=call_record.get("tool_name"))
        else:
            call_record["status"] = "completed"
            call_record["result"] = result
            
            # Log the completion
            if call_record["type"] == "agent":
                logger.info(f"Completed agent call: {call_id}", 
                           event=LogEventType.AGENT_END,
                           data={
                               "call_id": call_id,
                               "duration": call_record["duration"],
                               "conversation_id": self.conversation_id
                           },
                           agent=call_record.get("agent_name"))
            elif call_record["type"] == "tool":
                logger.info(f"Completed tool call: {call_id}", 
                           event=LogEventType.TOOL_END,
                           data={
                               "call_id": call_id,
                               "duration": call_record["duration"],
                               "conversation_id": self.conversation_id
                           },
                           agent=call_record.get("agent_name"),
                           tool=call_record.get("tool_name"))
        
        return call_record
    
    def get_call_hierarchy(self) -> Dict[str, Any]:
        """
        Get the complete call hierarchy for the current conversation.
        
        Returns:
            A dictionary representing the call hierarchy
        """
        # Find root calls (those without parents)
        root_calls = [call_id for call_id, call in self.active_calls.items() 
                     if not call.get("parent_id")]
        
        # Build the hierarchy recursively
        def build_hierarchy(call_id):
            call = self.active_calls[call_id]
            hierarchy = {
                "id": call_id,
                "type": call["type"],
                "agent_name": call.get("agent_name"),
                "tool_name": call.get("tool_name"),
                "start_time": call["start_time"],
                "end_time": call.get("end_time"),
                "duration": call.get("duration"),
                "status": call["status"],
                "depth": call.get("depth", 0),
                "children": []
            }
            
            # Add children recursively
            for child_id in call.get("children", []):
                hierarchy["children"].append(build_hierarchy(child_id))
            
            return hierarchy
        
        # Build the complete hierarchy
        result = {
            "conversation_id": self.conversation_id,
            "root_calls": [build_hierarchy(root_id) for root_id in root_calls]
        }
        
        return result
    
    def get_active_calls(self) -> List[Dict[str, Any]]:
        """
        Get all active (incomplete) calls.
        
        Returns:
            A list of active call records
        """
        return [call for call_id, call in self.active_calls.items() 
                if call.get("status") == "started"]
    
    def get_call_by_id(self, call_id: str) -> Optional[Dict[str, Any]]:
        """
        Get a call record by ID.
        
        Args:
            call_id: ID of the call to retrieve
            
        Returns:
            The call record, or None if not found
        """
        return self.active_calls.get(call_id) 