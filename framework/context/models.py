"""
Context data models for prompt variable resolution.

These dataclasses define the structure of context objects available
in agent prompts.
"""

from dataclasses import dataclass


@dataclass
class UserContext:
    """User-specific context for prompts."""

    name: str | None
    role: str
    email: str
    title: str | None = None
    department: str | None = None


@dataclass
class SalesforceContext:
    """Salesforce-specific context for prompts."""

    org_name: str
    account_count: int
    total_arr: float
    fiscal_quarter: str
    mappings_summary: str
    renewals_current_quarter: int | None = None
    health_breakdown: dict[str, int] | None = None

