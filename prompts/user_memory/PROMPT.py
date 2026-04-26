"""User + agent memory context block — loads core memory (always injected into system prompt)."""

from __future__ import annotations

from framework.context.tool_context import get_agent_id, get_user_id
from framework.prompts.block_registry import prompt_block


def _scope_key() -> str:
    return f"{get_user_id() or '-'}:{get_agent_id() or '-'}"


@prompt_block(name="user_memory", agent=[], tier="session", ttl=600, scope_key=_scope_key)
async def render() -> str:
    from framework.memory.memory_service import get_memory_block

    user_id = get_user_id()
    if not user_id:
        return ""
    agent_id = get_agent_id()

    user_block = await get_memory_block(user_id, "core")
    user_content = user_block.content if user_block and user_block.content else ""

    agent_content = ""
    if agent_id:
        agent_block = await get_memory_block(user_id, "core", scope="agent", agent_id=agent_id)
        if agent_block and agent_block.content:
            agent_content = agent_block.content

    sections: list[str] = []
    if user_content:
        sections.append(f"<user_memory>\n{user_content}\n</user_memory>")
    if agent_content:
        sections.append(f"<agent_memory>\n{agent_content}\n</agent_memory>")
    return "\n".join(sections)
