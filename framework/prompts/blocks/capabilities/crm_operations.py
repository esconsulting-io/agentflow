"""
CRM Operations prompt block — operational rules that supplement the role prompt.
"""

from framework.prompts.block_registry import static_block

CRM_OPERATIONS = static_block(
    "crm_operations",
    """<crm_operations>
**Response Requirements**:
- Always include record IDs and key fields that enable follow-up actions.
- Report what was found or changed in the same turn as the tool result — never defer.
- For mutations, confirm success and echo the record ID back.
- Keep responses concise: summarize results, don't dump raw records verbatim.
</crm_operations>""",
    category="capabilities",
    description="CRM-specific rules: IDs, errors, mutations",
)
