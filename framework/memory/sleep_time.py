"""Sleep-time memory creation — reviews conversations after they settle and updates memory."""

import asyncio
from typing import Any

from config.settings import DEFAULT_TOOL_LLM_MODEL
from framework.context.tool_context import get_tenant_id
from framework.logging.enhanced_logger import get_logger
from framework.utils.async_tasks import fire_and_forget

logger = get_logger()

_FILTERED_PART_TYPES = frozenset(
    {
        "tool_request",
        "tool_response",
        "sub_agent_request",
        "sub_agent_response",
        "system_context",
    }
)

# Monotonic counter per conversation to debounce rapid scheduling.
_schedule_counter: dict[str, int] = {}
# Substantive part count at last creation, per conversation.
_last_creation_count: dict[str, int] = {}
# Conversations where the agent explicitly wrote memory via the update_memory tool.
_suppressed_conversations: set[str] = set()

CREATION_DELAY_SECONDS = 30
MIN_NEW_PARTS = 4

_CREATION_PROMPT = """You are reviewing a conversation to decide if the user's memory profile should be updated.

Current memory (may be empty):
<current_memory>
{current_memory}
</current_memory>

Recent conversation:
<conversation>
{conversation}
</conversation>

If you identify important facts, preferences, corrections, or context about \
the user that should be remembered across future conversations, return the \
complete updated memory block.

If nothing meaningful should be added or changed, respond with exactly: UNCHANGED

Rules:
- Keep the memory concise — only genuinely useful, durable facts.
- Merge new info into existing content rather than duplicating.
- Remove outdated info if contradicted by the conversation.
- Do not include conversation-specific details that won't matter next time."""


def suppress_memory_creation(conversation_id: str) -> None:
    """Skip the next sleep-time memory creation for this conversation."""
    if len(_suppressed_conversations) > 5000:
        _suppressed_conversations.clear()
    _suppressed_conversations.add(conversation_id)


def schedule_memory_creation(
    conversation_id: str,
    user_id: str,
    tenant_id: str,
) -> None:
    # Cap dict size to prevent unbounded growth across long-lived processes.
    if len(_schedule_counter) > 5000:
        _schedule_counter.clear()
        _last_creation_count.clear()

    _schedule_counter[conversation_id] = _schedule_counter.get(conversation_id, 0) + 1
    my_generation = _schedule_counter[conversation_id]

    async def _create():
        await asyncio.sleep(CREATION_DELAY_SECONDS)

        if _schedule_counter.get(conversation_id, 0) != my_generation:
            return

        if conversation_id in _suppressed_conversations:
            _suppressed_conversations.discard(conversation_id)
            return

        try:
            from framework.context.tool_context import set_full_context
            from framework.database.connection import get_database, set_current_tenant
            from framework.memory.memory_service import get_user_memory, update_user_memory
            from framework.services.service_registry import ServiceRegistry

            set_full_context(bearer_token=None, tenant_id=tenant_id, user_id=user_id)
            set_current_tenant(tenant_id)

            db = await get_database()
            parts = await db.get_conversation_parts(conversation_id)
            if not parts:
                return

            substantive_count = sum(1 for p in parts if p.part_type not in _FILTERED_PART_TYPES and p.content)
            if substantive_count - _last_creation_count.get(conversation_id, 0) < MIN_NEW_PARTS:
                return

            conversation_text = _format_parts(parts)
            memory_block = await get_user_memory(user_id)
            current_memory = memory_block.content if memory_block else ""

            llm_service = ServiceRegistry.get("llm_service")
            prompt = _CREATION_PROMPT.format(
                current_memory=current_memory or "(empty)",
                conversation=conversation_text,
            )
            response = await llm_service.create_chat_completion(
                messages=[{"role": "user", "content": prompt}],
                model=DEFAULT_TOOL_LLM_MODEL,
                temperature=0.0,
                stream=False,
                max_tokens=2000,
                tenant_id=get_tenant_id(),
            )

            raw_content = response.choices[0].message.content
            _last_creation_count[conversation_id] = substantive_count
            if not raw_content:
                return
            content = raw_content.strip()
            if content and content != "UNCHANGED":
                await update_user_memory(user_id, content)
                logger.info(
                    "Sleep-time memory creation updated memory for user '%s' (%d -> %d chars)",
                    user_id,
                    len(current_memory),
                    len(content),
                )
        except (ValueError, TypeError, RuntimeError) as e:
            logger.warning("Sleep-time memory creation failed for conversation '%s': %s", conversation_id, e)

    fire_and_forget(_create(), description="sleep-time memory creation")


def _format_parts(parts: list[Any]) -> str:
    lines: list[str] = []
    for part in parts:
        if part.part_type in _FILTERED_PART_TYPES or not part.content:
            continue
        lines.append(f"{part.part_type}: {part.content[:500]}")
    return "\n".join(lines[-20:])
