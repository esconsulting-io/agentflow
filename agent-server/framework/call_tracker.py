import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any

from framework.enhanced_logger import LogEventType, get_logger

# Get the enhanced logger
logger = get_logger()

# --- ADD Constant for Max History ---
DEFAULT_MAX_HISTORY = 1000

class CallTracker:
    """
    Tracks relationships between calls and manages timing information.
    This class helps maintain the hierarchy of agent and tool calls within an execution context.
    """

    def __init__(self, max_history: int = DEFAULT_MAX_HISTORY):
        self.active_calls: dict[str, dict] = {}  # Store active calls
        self.call_history: deque[dict] = deque(maxlen=max_history)
        logger.info(
            f"Initialized CallTracker with max_history={max_history}.",
            event=LogEventType.SYSTEM_INFO
        )

    def start_call(
        self,
        call_type: str,
        parent_execution_id: str | None = None,
        agent_name: str | None = None,
        tool_name: str | None = None,
        message: str | None = None,
        # Optional: Add conversation_id here if needed for tracking/filtering later
        # conversation_id: Optional[str] = None,
    ) -> str:
        """Starts tracking a new call, returning its unique execution ID."""
        # Generate execution_id (consider prefix based on type for readability)
        prefix = call_type[:4].lower().replace("_", "")
        execution_id = f"{prefix}_{uuid.uuid4().hex[:8]}"
        timestamp = datetime.now(timezone.utc)
        call_data = {
            "execution_id": execution_id,
            "call_type": call_type,
            "parent_execution_id": parent_execution_id,
            "start_time": timestamp,
            "agent_name": agent_name,
            "tool_name": tool_name,
            # Only store message summary if provided and not too long
            "message_summary": (
                (message[:100] + "..." if len(message) > 100 else message)
                if message
                else None
            ),
            # "conversation_id": conversation_id, # Add if needed
            "status": "started",
        }
        self.active_calls[execution_id] = call_data
        logger.info(
            f"Call started: {call_type} ({execution_id})",
            event=LogEventType.AGENT_START if call_type == 'agent' else LogEventType.TOOL_START,
            data=call_data
        )
        return execution_id

    def end_call(
        self, execution_id: str, result: Any | None = None, error: Any | None = None
    ):
        """Ends tracking for a call, moves it to history deque."""
        if execution_id in self.active_calls:
            call_data = self.active_calls.pop(execution_id)
            call_data["end_time"] = datetime.now(timezone.utc)
            call_data["duration_ms"] = (
                call_data["end_time"] - call_data["start_time"]
            ).total_seconds() * 1000
            call_data["status"] = "error" if error else "completed"
            call_data["result_summary"] = (
                str(result)[:200] if result is not None else None
            )
            call_data["error_summary"] = str(error) if error is not None else None

            log_event = LogEventType.AGENT_END if call_data["call_type"] == 'agent' else LogEventType.TOOL_END
            log_level = logger.error if error else logger.info
            log_message = f"Call {'failed' if error else 'ended'}: {call_data['call_type']} ({execution_id})"
            log_level(
                log_message,
                event=log_event,
                data=call_data
            )

            self.call_history.append(call_data)
        else:
            logger.warning(
                f"Attempted to end unknown call: {execution_id}",
                event=LogEventType.SYSTEM_WARNING,
            )

    def get_call_hierarchy(
        self, root_execution_id: str | None = None
    ) -> dict[str, Any]:  # Allow specifying root
        """
        Get the call hierarchy starting from specific roots or all roots if none specified.

        Args:
            root_execution_id: Optional ID to start the hierarchy from. If None, finds all roots.

        Returns:
            A dictionary representing the call hierarchy.
        """
        # Combine active and history for building hierarchy
        all_calls = {
            **{call["execution_id"]: call for call in self.call_history},
            **self.active_calls,
        }

        # Build children map for efficient lookup
        children_map: dict[str, list[str]] = {}
        root_candidates = set(all_calls.keys())
        for call_id, call in all_calls.items():
            parent_id = call.get("parent_execution_id")
            if parent_id:
                if parent_id not in children_map:
                    children_map[parent_id] = []
                children_map[parent_id].append(call_id)
                if call_id in root_candidates:
                    root_candidates.remove(call_id)  # Not a root if it has a parent

        def build_hierarchy_recursive(call_id):
            call = all_calls.get(call_id)
            if not call:
                return None  # Should not happen normally

            hierarchy = {  # Select key fields for the hierarchy view
                "id": call["execution_id"],
                "type": call["call_type"],
                "name": call.get("tool_name") or call.get("agent_name"),
                "status": call.get("status"),
                "duration_ms": call.get("duration_ms"),
                "error": call.get("error_summary"),
                "children": [],
            }
            # Add children recursively
            for child_id in children_map.get(call_id, []):
                child_hierarchy = build_hierarchy_recursive(child_id)
                if child_hierarchy:
                    hierarchy["children"].append(child_hierarchy)
            return hierarchy

        if root_execution_id:
            # Build hierarchy for a specific root
            hierarchy_data = build_hierarchy_recursive(root_execution_id)
            return {"root": hierarchy_data} if hierarchy_data else {}
        else:
            # Build hierarchy for all top-level roots
            root_hierarchies = [
                build_hierarchy_recursive(root_id)
                for root_id in sorted(root_candidates)
            ]
            return {"roots": [h for h in root_hierarchies if h is not None]}

    def get_active_calls(self) -> list[dict[str, Any]]:
        """
        Get all active (incomplete) calls.

        Returns:
            A list of active call records
        """
        return [
            call
            for call_id, call in self.active_calls.items()
            if call.get("status") == "started"
        ]

    def get_call_by_id(self, execution_id: str) -> dict[str, Any] | None:
        # Check both active and history deque
        call = self.active_calls.get(execution_id)
        if call:
            return call
        for call_data in reversed(self.call_history):
            if call_data.get("execution_id") == execution_id:
                return call_data
        return None

    def get_last_id_for_parent(self, parent_execution_id: str) -> str | None:
        """
        Finds the execution_id of the most recent call (active or historical)
        that has the specified parent_execution_id.

        Args:
            parent_execution_id: The ID of the parent call to search for.

        Returns:
            The execution_id of the most recent matching child call, or None if not found.
        """
        if not parent_execution_id:
            return None

        # Check active calls first (less likely but possible) - iterate recent first
        for execution_id, call_data in reversed(self.active_calls.items()):
            if call_data.get("parent_execution_id") == parent_execution_id:
                logger.debug(f"Found last active call ID {execution_id} for parent {parent_execution_id}")
                return execution_id

        # Check history (most recent first)
        for call_data in reversed(self.call_history):
            if call_data.get("parent_execution_id") == parent_execution_id:
                 logger.debug(f"Found last historical call ID {call_data.get('execution_id')} for parent {parent_execution_id}")
                 return call_data.get("execution_id")

        logger.debug(f"No call found with parent ID {parent_execution_id}")
        return None
