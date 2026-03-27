"""
CRM tools — GraphQL-backed, CRM-agnostic record operations.

Replaces tools/salesforce/core.py. All operations route through the
core API's GraphQL layer; agentflow never talks to a CRM directly.
"""

from tools.crm import core as _core  # noqa: F401
