"""Logging, redaction and read-only execution correlation for extension diagnostics."""

from agentflow_core.logging.enhanced_logger import agent_var, call_id_var, conversation_id_var, request_id_var
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_histogram, safe_increment
from agentflow_core.observability.tracing import start_span
from agentflow_core.security.redaction import redact_text, redact_value

__all__ = [
    "current_log_context",
    "get_logger",
    "redact_text",
    "redact_value",
    "safe_histogram",
    "safe_increment",
    "start_span",
]


def current_log_context() -> dict[str, str]:
    """Return the active correlation fields, omitting any that have not been set."""
    return {
        key: value
        for key, value in (
            ("agent", agent_var.get()),
            ("conversation_id", conversation_id_var.get()),
            ("call_id", call_id_var.get()),
            ("request_id", request_id_var.get()),
        )
        if value
    }
