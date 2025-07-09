# import uuid
# from collections import deque
# from datetime import datetime, timezone
# from typing import Any, Optional

# from framework.streaming.enhanced_logger import LogEventType, get_logger

# # Get the enhanced logger
# logger = get_logger()

# # --- ADD Constant for Max History ---
# DEFAULT_MAX_HISTORY = 1000

# class CallTracker:
#     """
#     Tracks relationships between calls and manages timing information.
#     This class helps maintain the hierarchy of agent and tool calls within an execution context.
    
#     Simplified version that accepts context explicitly instead of using ContextVars.
#     """

#     def __init__(self, max_history: int = DEFAULT_MAX_HISTORY):
#         self.active_calls: dict[str, dict] = {}  # Store active calls
#         self.call_history: deque[dict] = deque(maxlen=max_history)
#         logger.info(
#             f"Initialized CallTracker with max_history={max_history}.",
#             event=LogEventType.SYSTEM_INFO
#         )

#     def start_call(
#         self,
#         call_type: str,
#         parent_call_id: Optional[str] = None,
#         agent_name: Optional[str] = None,
#         tool_name: Optional[str] = None,
#         # Enhanced metadata
#         batch_info: Optional[dict] = None,
#         retry_info: Optional[dict] = None,
#         start_time: Optional[datetime] = None,
#         # Explicit context values
#         conversation_id: Optional[str] = None,
#         message_id: Optional[str] = None,
#         run_id: Optional[str] = None,
#         **explicit_overrides
#     ) -> str:
#         """
#         Starts tracking a new call with explicit context parameters.
        
#         Args:
#             call_type: Type of call (agent_run, tool, planning_phase, etc.)
#             parent_call_id: Optional parent call ID
#             agent_name: Optional agent name
#             tool_name: Optional tool name
#             batch_info: Optional batch information for multi-tool calls
#             retry_info: Optional retry attempt information
#             start_time: Optional custom start time
#             conversation_id: Conversation ID
#             message_id: Message ID  
#             run_id: Run ID
#             **explicit_overrides: Additional context overrides
            
#         Returns:
#             The generated call ID
#         """
#         # Generate call_id with readable prefix
#         prefix = call_type[:4].lower().replace("_", "")
#         call_id = f"{prefix}_{uuid.uuid4().hex[:8]}"
        
#         # Use provided start_time or current time
#         timestamp = start_time or datetime.now(timezone.utc)
        
#         call_data = {
#             "call_id": call_id,
#             "call_type": call_type,
#             "parent_call_id": parent_call_id,
#             "start_time": timestamp.isoformat(),
            
#             # Execution context (may be None for legacy compatibility)
#             "conversation_id": conversation_id,
#             "message_id": message_id,
#             "run_id": run_id,
#             "agent_name": agent_name,
            
#             # Tool context
#             "tool_name": tool_name,
            
#             # Enhanced metadata
#             "batch_info": batch_info,
#             "retry_info": retry_info,
            
#             "status": "started",
#         }
        
#         # Add any additional overrides
#         call_data.update(explicit_overrides)
        
#         self.active_calls[call_id] = call_data
        
#         # Simplified logging for call starts
#         if 'agent' in call_type.lower():
#             logger.debug(f"Agent started: {agent_name or 'Unknown'}")
#         elif 'tool' in call_type.lower():
#             logger.debug(f"Tool started: {tool_name or 'Unknown'}")
#         else:
#             logger.debug(f"Call started: {call_type}")
        
#         return call_id

#     def end_call(
#         self, 
#         call_id: str, 
#         result: Any | None = None, 
#         error: Any | None = None,
#         end_time: Optional[datetime] = None
#     ):
#         """
#         Ends tracking for a call, moves it to history deque.
        
#         Args:
#             call_id: The call ID to end
#             result: Optional result data (can be CallResult object or legacy format)
#             error: Optional error information
#             end_time: Optional custom end time
#         """
#         # Import here to avoid circular import
#         from framework.models.core_models import CallResult
#         from framework.models.enums import UniversalStatus
        
#         if call_id in self.active_calls:
#             call_data = self.active_calls.pop(call_id)
#             end_timestamp = end_time or datetime.now(timezone.utc)
#             call_data["end_time"] = end_timestamp.isoformat()
            
#             # Calculate duration
#             start_time = datetime.fromisoformat(call_data["start_time"].replace('Z', '+00:00'))
#             call_data["duration_ms"] = (end_timestamp - start_time).total_seconds() * 1000
            
#             call_data["status"] = "error" if error else "completed"
            
#             # Handle structured CallResult vs legacy format
#             if isinstance(result, CallResult):
#                 # New structured format
#                 call_data["result_status"] = result.status.value
#                 call_data["result_message"] = result.message
#                 # Create backward-compatible summary
#                 if result.message:
#                     call_data["result_summary"] = result.message[:200]
#                 else:
#                     call_data["result_summary"] = result.status.value
#             else:
#                 # Legacy format
#                 call_data["result_summary"] = (
#                     str(result)[:200] if result is not None else None
#                 )
#                 # Try to infer status from legacy result
#                 if isinstance(result, str) and result in ["success", "error"]:
#                     call_data["result_status"] = result
#                 else:
#                     call_data["result_status"] = "success" if result and not error else "error"
            
#             call_data["error_summary"] = str(error) if error is not None else None

#             log_event = LogEventType.AGENT_END if 'agent' in call_data["call_type"] else LogEventType.TOOL_END
#             log_level = logger.error if error else logger.debug  # Changed to debug for success
            
#             if error:
#                 log_message = f"Call failed: {call_data['call_type']} - {str(error)[:50]}"
#                 logger.error(log_message)
#             else:
#                 # Only log duration for slow calls to avoid noise
#                 duration_ms = call_data.get('duration_ms', 0)
#                 if duration_ms > 1000:  # Only log if over 1 second
#                     logger.debug(f"Call completed: {call_data['call_type']} ({duration_ms:.0f}ms)")
#                 else:
#                     logger.debug(f"Call completed: {call_data['call_type']}")

#             self.call_history.append(call_data)
#         else:
#             logger.warning(
#                 f"Attempted to end unknown call: {call_id}",
#                 event=LogEventType.SYSTEM_WARNING,
#             )

#     def get_call_hierarchy(
#         self, root_call_id: str | None = None
#     ) -> dict[str, Any]:
#         """
#         Get the call hierarchy starting from specific roots or all roots if none specified.

#         Args:
#             root_call_id: Optional ID to start the hierarchy from. If None, finds all roots.

#         Returns:
#             A dictionary representing the call hierarchy with enhanced metadata.
#         """
#         # Combine active and history for building hierarchy
#         all_calls = {
#             **{call["call_id"]: call for call in self.call_history},
#             **self.active_calls,
#         }

#         # Build children map for efficient lookup
#         children_map: dict[str, list[str]] = {}
#         root_candidates = set(all_calls.keys())
#         for call_id, call in all_calls.items():
#             parent_id = call.get("parent_call_id")
#             if parent_id:
#                 if parent_id not in children_map:
#                     children_map[parent_id] = []
#                 children_map[parent_id].append(call_id)
#                 if call_id in root_candidates:
#                     root_candidates.remove(call_id)

#         def build_hierarchy_recursive(call_id):
#             call = all_calls.get(call_id)
#             if not call:
#                 return None

#             hierarchy = {
#                 "id": call["call_id"],
#                 "type": call["call_type"],
#                 "name": call.get("tool_name") or call.get("agent_name"),
#                 "status": call.get("status"),
#                 "start_time": call.get("start_time"),
#                 "end_time": call.get("end_time"),
#                 "duration_ms": call.get("duration_ms"),
#                 "conversation_id": call.get("conversation_id"),
#                 "message_id": call.get("message_id"),
#                 "run_id": call.get("run_id"),
#                 "agent_name": call.get("agent_name"),
#                 "agent_depth": call.get("agent_depth"),
#                 "execution_level": call.get("execution_level"),
#                 "message_type": call.get("message_type"),
#                 "llm_tool_call_id": call.get("llm_tool_call_id"),
#                 "batch_info": call.get("batch_info"),
#                 "retry_info": call.get("retry_info"),
#                 "error": call.get("error_summary"),
#                 "children": [],
#             }
#             # Add children recursively
#             for child_id in children_map.get(call_id, []):
#                 child_hierarchy = build_hierarchy_recursive(child_id)
#                 if child_hierarchy:
#                     hierarchy["children"].append(child_hierarchy)
#             return hierarchy

#         if root_call_id:
#             # Build hierarchy for a specific root
#             hierarchy_data = build_hierarchy_recursive(root_call_id)
#             return {"root": hierarchy_data} if hierarchy_data else {}
#         else:
#             # Build hierarchy for all top-level roots
#             root_hierarchies = [
#                 build_hierarchy_recursive(root_id)
#                 for root_id in sorted(root_candidates)
#             ]
#             return {"roots": [h for h in root_hierarchies if h is not None]}

#     def get_calls_for_conversation(self, conversation_id: str) -> list[dict[str, Any]]:
#         """
#         Get all calls (active and historical) for a specific conversation.
        
#         Args:
#             conversation_id: The conversation ID to filter by
            
#         Returns:
#             List of call records for the conversation, sorted by start_time
#         """
#         matching_calls = []
        
#         # Check active calls
#         for call_data in self.active_calls.values():
#             if call_data.get("conversation_id") == conversation_id:
#                 matching_calls.append(call_data)
        
#         # Check history
#         for call_data in self.call_history:
#             if call_data.get("conversation_id") == conversation_id:
#                 matching_calls.append(call_data)
        
#         # Sort by start_time
#         matching_calls.sort(key=lambda x: x.get("start_time", ""))
#         return matching_calls

#     def get_calls_for_message(self, conversation_id: str, message_id: str) -> list[dict[str, Any]]:
#         """
#         Get all calls for a specific message within a conversation.
        
#         Args:
#             conversation_id: The conversation ID
#             message_id: The message ID
            
#         Returns:
#             List of call records for the message, sorted by start_time
#         """
#         matching_calls = []
        
#         # Check active calls
#         for call_data in self.active_calls.values():
#             if (call_data.get("conversation_id") == conversation_id and 
#                 call_data.get("message_id") == message_id):
#                 matching_calls.append(call_data)
        
#         # Check history
#         for call_data in self.call_history:
#             if (call_data.get("conversation_id") == conversation_id and 
#                 call_data.get("message_id") == message_id):
#                 matching_calls.append(call_data)
        
#         # Sort by start_time
#         matching_calls.sort(key=lambda x: x.get("start_time", ""))
#         return matching_calls

#     def get_active_calls(self) -> list[dict[str, Any]]:
#         """
#         Get all active (incomplete) calls.

#         Returns:
#             A list of active call records
#         """
#         return [
#             call
#             for call_id, call in self.active_calls.items()
#             if call.get("status") == "started"
#         ]

#     def get_call_by_id(self, call_id: str) -> dict[str, Any] | None:
#         """Get call data by ID from active calls or history."""
#         # Check both active and history deque
#         call = self.active_calls.get(call_id)
#         if call:
#             return call
#         for call_data in reversed(self.call_history):
#             if call_data.get("call_id") == call_id:
#                 return call_data
#         return None

#     def get_last_id_for_parent(self, parent_call_id: str) -> str | None:
#         """
#         Finds the call_id of the most recent call (active or historical)
#         that has the specified parent_call_id.

#         Args:
#             parent_call_id: The ID of the parent call to search for.

#         Returns:
#             The call_id of the most recent matching child call, or None if not found.
#         """
#         if not parent_call_id:
#             return None

#         # Check active calls first (less likely but possible) - iterate recent first
#         for call_id, call_data in reversed(self.active_calls.items()):
#             if call_data.get("parent_call_id") == parent_call_id:
#                 logger.debug(f"Found last active call ID {call_id} for parent {parent_call_id}")
#                 return call_id

#         # Check history (most recent first)
#         for call_data in reversed(self.call_history):
#             if call_data.get("parent_call_id") == parent_call_id:
#                  logger.debug(f"Found last historical call ID {call_data.get('call_id')} for parent {parent_call_id}")
#                  return call_data.get("call_id")

#         logger.debug(f"No call found with parent ID {parent_call_id}")
#         return None
