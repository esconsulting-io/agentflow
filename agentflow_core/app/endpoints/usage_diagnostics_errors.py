"""Written client copy for an admission-diagnostics read whose budget authority is not enrolled or not ready."""

from __future__ import annotations

from agentflow_core.budget.funder_runtime import AuthorityNotEnrolled
from agentflow_core.observability.enhanced_logger import get_logger

logger = get_logger()

_NOT_ENROLLED = "No budget authority is enrolled for the current month. Activate the budget first."
_DIAGNOSTICS_UNAVAILABLE = "Enforcement diagnostics are unavailable until the budget authority is ready. Retry shortly."


def diagnostics_authority_failure(exc: Exception) -> tuple[str, dict[str, str]]:
    """Log the authority failure server-side; return the 503's written message and headers, never the exception text."""
    if isinstance(exc, AuthorityNotEnrolled):
        logger.warning("Diagnostics authority not enrolled", event="usage.diagnostics_not_enrolled", exc_info=exc)
        return _NOT_ENROLLED, {"X-Budget-Authority-Status": "not_enrolled"}
    logger.warning("Diagnostics budget authority unavailable", event="usage.diagnostics_unavailable", exc_info=exc)
    return _DIAGNOSTICS_UNAVAILABLE, {"Retry-After": "30"}
