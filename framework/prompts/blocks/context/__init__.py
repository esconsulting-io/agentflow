"""Context blocks for dynamic content injection."""

from framework.prompts.blocks.context.custom import get_custom_context
from framework.prompts.blocks.context.datetime import get_datetime_context
from framework.prompts.blocks.context.examples import get_examples_context
from framework.prompts.blocks.context.salesforce import (
    SALESFORCE_AGENT_CONTEXT,
    get_salesforce_agent_context,
    get_salesforce_fiscal_quarters_context,
    get_salesforce_mappings_context,
    get_salesforce_rep_hierarchy_context,
    get_salesforce_user_summary_context,
)

__all__ = [
    "get_datetime_context",
    "get_examples_context",
    "get_custom_context",
    "get_salesforce_mappings_context",
    "get_salesforce_user_summary_context",
    "get_salesforce_fiscal_quarters_context",
    "get_salesforce_rep_hierarchy_context",
    "SALESFORCE_AGENT_CONTEXT",
    "get_salesforce_agent_context",
]
