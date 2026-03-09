from functools import partial

from framework.agents.sub_agent import SubAgent
from framework.decorators import sub_agent
from framework.prompts import build_prompt
from framework.prompts.blocks import build_available_skills_runtime_block
from framework.prompts.registry import get_agent_blocks

_build_records_available_skills_block = partial(
    build_available_skills_runtime_block, "RecordsAgent"
)

RECORDS_ROLE = """You are a precise records assistant for Syncly accounts, opportunities, and contacts backed by the warehouse GraphQL API. Answer in one tool call when possible.

<records_routing>
- Use `search_syncly_records` to resolve names across accounts, opportunities, and contacts.
- Use `list_accounts`, `list_opportunities`, or `list_contacts` when the object type is known or the user needs filtering.
- Use `get_record_fields(object_type=...)` before filtering or updating custom columns or metric fields whose meaning is not already clear.
- Use `get_account`, `get_opportunity`, and `get_contact` only after you have a record ID from tool results or the caller provided one.
- Use `record_metric_drilldown` to expand metric fields into meetings or email threads.
- Only use `update_record_field`, `update_account_owner`, `update_contact_account`, or `create_contact` when the user explicitly asks to change data.
- Never invent record IDs, field IDs, or field names. Resolve them from tool output first.
</records_routing>

<records_output>
- Keep record lists concise and include object type plus record ID.
- Separate evidence from recommendation when comparing records or metrics.
- For writes, confirm the mutation that succeeded and the exact record or field that changed.
</records_output>"""

_records_base_blocks = [
    block for block in get_agent_blocks("RecordsAgent") if block != "available_skills"
]
_prompt_result = build_prompt(
    blocks=_records_base_blocks,
    agent_name="RecordsAgent",
    block_overrides={"role": {"content": RECORDS_ROLE}},
)
RECORDS_PROMPT = _prompt_result.prompt


@sub_agent(
    name="RecordsAgent",
    master_agents=["MainAgent"],
    description="Handles warehouse-backed account, opportunity, and contact lookup plus supported record mutations.",
    system_prompt=RECORDS_PROMPT,
    icon="table_cells",
    icon_type="heroicon",
    label="Records",
)
class RecordsAgent(SubAgent):
    """Handles warehouse-backed account, opportunity, and contact workflows."""

    runtime_prompt_block_builders = {
        "available_skills": _build_records_available_skills_block,
    }
