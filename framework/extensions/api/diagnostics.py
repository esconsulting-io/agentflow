"""Logging, redaction and read-only execution correlation for extension diagnostics."""

from framework.logging.enhanced_logger import agent_var, call_id_var, conversation_id_var, request_id_var
from framework.observability.enhanced_logger import get_logger
from framework.observability.metrics import safe_histogram, safe_increment
from framework.observability.tracing import start_span
from framework.security.redaction import redact_text, redact_value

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
