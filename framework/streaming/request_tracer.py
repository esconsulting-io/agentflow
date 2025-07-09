# import json
# import logging
# import uuid
# from datetime import datetime  # Need datetime back
# from typing import Any

# # Get the specific logger instance (configured in main.py)
# logger = logging.getLogger("request_tracer")


# # Define log event types for filtering
# class LogEventType:
#     # Agent events
#     AGENT_START = "agent_start"
#     AGENT_END = "agent_end"
#     AGENT_ERROR = "agent_error"

#     # Tool events
#     TOOL_START = "tool_start"
#     TOOL_END = "tool_end"
#     TOOL_ERROR = "tool_error"

#     # LLM events
#     LLM_REQUEST = "llm_request"
#     LLM_RESPONSE = "llm_response"
#     LLM_ERROR = "llm_error"

#     # System events
#     SYSTEM_INFO = "system_info"
#     SYSTEM_WARNING = "system_warning"
#     SYSTEM_ERROR = "system_error"

#     # Request events
#     REQUEST_START = "request_start"
#     REQUEST_END = "request_end"
#     REQUEST_ERROR = "request_error"


# # Define the custom formatter here again
# class RequestLogFormatter(logging.Formatter):
#     def format(self, record):
#         log_data = {
#             "timestamp": datetime.now().isoformat(),
#             "level": record.levelname,
#             # Use fields from 'extra' if they exist, otherwise use defaults
#             "event": getattr(record, "event", record.msg),
#             "data": getattr(record, "data", {}),
#             "request_id": getattr(record, "request_id", None),
#             "agent": getattr(record, "agent", None),
#             "tool": getattr(record, "tool", None),
#             "logger_name": record.name,
#         }
#         # Include the original message if it wasn't specifically the 'event' field
#         if record.msg != log_data["event"]:
#             log_data["message"] = record.getMessage()

#         # Ensure 'data' is always present
#         if "data" not in log_data:
#             log_data["data"] = {}

#         return json.dumps(log_data)


# class RequestTracer:
#     def __init__(self):
#         self.request_id = str(uuid.uuid4())
#         # Default to logging all event types
#         self.enabled_event_types = set()
#         # Default to INFO level
#         self.min_level = logging.INFO
#         # Default to logging all agents and tools
#         self.enabled_agents = set()
#         self.enabled_tools = set()

#     def set_verbosity(self, level: int):
#         """Set the minimum log level for the tracer."""
#         self.min_level = level
#         logger.setLevel(level)

#     def enable_event_types(self, event_types: list[str]):
#         """Enable specific event types for logging."""
#         self.enabled_event_types.update(event_types)

#     def disable_event_types(self, event_types: list[str]):
#         """Disable specific event types for logging."""
#         self.enabled_event_types.difference_update(event_types)

#     def enable_all_event_types(self):
#         """Enable all event types for logging."""
#         self.enabled_event_types = set()

#     def enable_agents(self, agent_names: list[str]):
#         """Enable logging for specific agents."""
#         self.enabled_agents.update(agent_names)

#     def disable_agents(self, agent_names: list[str]):
#         """Disable logging for specific agents."""
#         self.enabled_agents.difference_update(agent_names)

#     def enable_tools(self, tool_names: list[str]):
#         """Enable logging for specific tools."""
#         self.enabled_tools.update(tool_names)

#     def disable_tools(self, tool_names: list[str]):
#         """Disable logging for specific tools."""
#         self.enabled_tools.difference_update(tool_names)

#     def should_log(
#         self,
#         event: str,
#         agent: str | None = None,
#         tool: str | None = None,
#         level: str = "INFO",
#     ) -> bool:
#         """Determine if a log should be emitted based on current filters."""
#         # Check log level
#         numeric_level = getattr(logging, level.upper(), logging.INFO)
#         if numeric_level < self.min_level:
#             return False

#         # Check event type filter
#         if self.enabled_event_types and event not in self.enabled_event_types:
#             return False

#         # Check agent filter
#         if self.enabled_agents and agent and agent not in self.enabled_agents:
#             return False

#         # Check tool filter
#         return not (self.enabled_tools and tool and tool not in self.enabled_tools)

#     def log(
#         self,
#         event: str,
#         data: dict[str, Any],
#         level: str = "INFO",
#         agent: str | None = None,
#         tool: str | None = None,
#     ):
#         """Log a request tracing event using the JSON formatter."""

#         # Check if we should log this event
#         if not self.should_log(event, agent, tool, level):
#             return

#         try:
#             log_method = getattr(logger, level.lower(), logger.info)

#             # Prepare the extra dictionary for RequestLogFormatter
#             extra_data = {
#                 "event": event,  # Pass event name for the formatter
#                 "data": data,
#                 "request_id": self.request_id,
#                 "agent": agent,
#                 "tool": tool,
#             }

#             # Log a minimal primary message; formatter pulls details from 'extra'
#             log_method(
#                 f"Trace Event: {event}", extra=extra_data  # More descriptive message
#             )

#         except Exception as e:
#             # Fallback logging in case of error during tracer log itself
#             print(f"!!! ERROR DURING RequestTracer.log: {e}")
#             try:
#                 fallback_logger = logging.getLogger(
#                     "app.main"
#                 )  # Use the main app logger
#                 fallback_logger.error(
#                     f"!!! ERROR DURING RequestTracer.log: {e}", exc_info=True
#                 )
#             except Exception:
#                 print(
#                     f"!!! FAILED TO GET FALLBACK LOGGER DURING RequestTracer.log ERROR: {e}"
#                 )


# # Singleton instance for global access
# tracer = RequestTracer()


# def get_tracer() -> RequestTracer:
#     """Get the global request tracer instance."""
#     return tracer
