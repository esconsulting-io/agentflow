"""CRM field schema and object-to-field mappings, resolved at request time."""

from __future__ import annotations

from framework.prompts.block_registry import PromptBlockEmpty, prompt_block
from framework.utils.graphql_helper import execute_graphql

_MAPPINGS_QUERY = """\
query GetMappings {
  mappings { uuid fieldObject fieldName fieldLocator }
}"""


@prompt_block(
    name="crm_field_mappings",
    agents=["RecordsAgent"],
    ttl=3600,
)
async def render() -> str:
    data = await execute_graphql("GetMappings", _MAPPINGS_QUERY, tool_name="crm_field_mappings")
    items = (data or {}).get("mappings", [])
    if not items:
        raise PromptBlockEmpty()

    normalized: dict[str, dict[str, str]] = {}
    for item in items:
        obj = item.get("fieldObject")
        fname = item.get("fieldName")
        loc = item.get("fieldLocator")
        if not obj or not fname or loc is None:
            continue
        normalized.setdefault(obj, {})[fname] = str(loc)

    if not normalized:
        raise PromptBlockEmpty()

    lines: list[str] = ["<crm_field_mappings>"]
    for obj_name, field_map in normalized.items():
        if not field_map:
            continue
        lines.append(f"  {obj_name}:")
        for field_name, locator in field_map.items():
            if locator.strip():
                lines.append(f"    {field_name}: {locator.strip()}")
    lines.append("</crm_field_mappings>")
    return "\n".join(lines).strip()
