"""Canonical field names grouped by record object, resolved at request time."""

from __future__ import annotations

from framework.prompts.block_registry import PromptBlockEmpty, prompt_block
from framework.utils.graphql_helper import execute_graphql

_MAPPINGS_QUERY = """\
query GetMappings {
  mappings { fieldObject fieldName }
}"""


@prompt_block(
    name="crm_field_mappings",
    agents=["RecordsAgent"],
    ttl=3600,
)
async def render() -> str:
    data = await execute_graphql("GetMappings", _MAPPINGS_QUERY, tool_name="crm_field_mappings")
    items = data["mappings"]
    if not items:
        raise PromptBlockEmpty()

    field_names_by_object: dict[str, set[str]] = {}
    for item in items:
        field_names_by_object.setdefault(item["fieldObject"], set()).add(item["fieldName"])

    lines: list[str] = [
        "<crm_field_mappings>",
        "We centralize provider data in a standardized warehouse.",
        "Canonical field names:",
        "Use these fields for queries. Call get_record_fields for the complete catalog; for writes, use only entries "
        "with writable=true.",
        "Do not assume native Salesforce or HubSpot field names exist in the warehouse.",
    ]
    for obj_name in sorted(field_names_by_object):
        lines.append(f"  {obj_name}:")
        for field_name in sorted(field_names_by_object[obj_name]):
            lines.append(f"    - {field_name}")
    lines.append("</crm_field_mappings>")
    return "\n".join(lines).strip()
