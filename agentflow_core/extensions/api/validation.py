"""Field contracts shared by extension tools, artifact definitions and event providers."""

from agentflow_core.database_endpoint import TENANT_NAME_RE
from agentflow_core.utils.validation import (
    EMAIL_RE,
    EmailAddress,
    ResearchDomain,
    require_domain,
    require_int_range,
    validate_exact_string,
    validate_integer_range,
    validate_iso_datetime_tz,
)

__all__ = [
    "EMAIL_RE",
    "EmailAddress",
    "ResearchDomain",
    "require_domain",
    "require_int_range",
    "require_tenant_name",
    "validate_exact_string",
    "validate_integer_range",
    "validate_iso_datetime_tz",
]


def require_tenant_name(name: str) -> str:
    """Return an exact tenant database name or raise ValueError without repairing it."""
    if not isinstance(name, str) or not TENANT_NAME_RE.fullmatch(name):
        raise ValueError("Invalid tenant name")
    return name
