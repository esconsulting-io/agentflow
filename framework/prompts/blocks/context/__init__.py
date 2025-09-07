"""Context blocks for dynamic content injection."""

from .datetime import get_datetime_context
from .examples import get_examples_context  
from .custom import get_custom_context
from .salesforce import (
    get_salesforce_mappings_context,
    get_salesforce_user_summary_context,
    get_salesforce_fiscal_quarters_context,
    get_salesforce_rep_hierarchy_context,
)

__all__ = [
    "get_datetime_context",
    "get_examples_context",
    "get_custom_context",
    "get_salesforce_mappings_context",
    "get_salesforce_user_summary_context",
    "get_salesforce_fiscal_quarters_context",
    "get_salesforce_rep_hierarchy_context",
] 