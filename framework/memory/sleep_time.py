"""Sleep-time memory creation — reviews conversations after they settle and updates memory."""

import asyncio
import re
from typing import Any

from config.settings import DEFAULT_TOOL_LLM_MODEL
from framework.context.tool_context import get_tenant_id
from framework.logging.enhanced_logger import get_logger
from framework.memory.memory_service import BLOCK_SIZE_LIMITS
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

_CREATION_PROMPT = """\
You are maintaining a persistent memory profile for a user of an AI assistant.
This memory carries across all conversations. Review the conversation below and
return the complete updated memory in TWO sections.

Current core memory (always visible to the assistant):
<core_memory>
{current_core}
</core_memory>

Current archival memory (searched per-request, not always visible):
<archival_memory>
{current_archival}
</archival_memory>

Recent conversation:
<conversation>
{conversation}
</conversation>

Return the complete updated memory using this exact format:

<core_memory>
(updated core memory here)
</core_memory>

<archival_memory>
(updated archival memory here)
</archival_memory>

CORE MEMORY contains durable facts the assistant should ALWAYS have in context:
- Communication preferences (format, tone, style)
- Identity (role, team, company, manager, timezone)
- Corrections the user has made (terminology, tools, processes)
- Behavioral patterns (what frustrates them, what they value)
Keep core memory under 15 entries. Every entry should matter on most turns.

ARCHIVAL MEMORY contains specific facts useful when relevant:
- Active projects, deals, accounts, deadlines
- Specific decisions and their rationale
- People mentioned and their relationships
- Time-bound context (current quarter focus, upcoming events)
One fact per line, each starting with "- ". Typically 20-50 entries.

Update rules for BOTH sections:
- ADD new facts from the conversation worth remembering long-term.
- MERGE overlapping or redundant entries into a single line.
- REMOVE facts contradicted by this conversation.
- REMOVE stale or time-bound facts that are clearly no longer relevant.
- REMOVE trivial details that won't matter in future conversations.
- MOVE entries between sections when appropriate (e.g. a finished project \
leaves archival; a new preference goes to core).
- Aim for the smallest set that captures everything durable and useful.

If nothing should change in either section, respond with exactly: UNCHANGED"""

_CORE_PATTERN = re.compile(r"<core_memory>\s*(.*?)\s*</core_memory>", re.DOTALL)
_ARCHIVAL_PATTERN = re.compile(r"<archival_memory>\s*(.*?)\s*</archival_memory>", re.DOTALL)


def _parse_memory_sections(response_text: str) -> tuple[str, str] | None:
    """Extract core and archival content from the LLM response.

    Returns (core, archival) if both tags are present, or None if the
    response is malformed. Callers should skip writes on None.
    """
    core_match = _CORE_PATTERN.search(response_text)
    archival_match = _ARCHIVAL_PATTERN.search(response_text)
    if not core_match or not archival_match:
        return None
    return core_match.group(1).strip(), archival_match.group(1).strip()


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
            from framework.memory.memory_service import get_memory_block, update_memory_block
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
            core_block = await get_memory_block(user_id, "core")
            archival_block = await get_memory_block(user_id, "archival")
            current_core = core_block.content if core_block else ""
            current_archival = archival_block.content if archival_block else ""

            llm_service = ServiceRegistry.get("llm_service")
            prompt = _CREATION_PROMPT.format(
                current_core=current_core or "(empty)",
                current_archival=current_archival or "(empty)",
                conversation=conversation_text,
            )
            response = await llm_service.create_chat_completion(
                messages=[{"role": "user", "content": prompt}],
                model=DEFAULT_TOOL_LLM_MODEL,
                temperature=0.0,
                stream=False,
                max_tokens=3000,
                tenant_id=get_tenant_id(),
            )

            raw_content = response.choices[0].message.content
            _last_creation_count[conversation_id] = substantive_count
            if not raw_content:
                return
            content = raw_content.strip()
            if content == "UNCHANGED":
                return

            sections = _parse_memory_sections(content)
            if sections is None:
                logger.warning(
                    "Sleep-time memory: LLM response missing required tags for user '%s' — skipping write",
                    user_id,
                )
                return

            new_core, new_archival = sections
            core_limit = BLOCK_SIZE_LIMITS["core"]
            archival_limit = BLOCK_SIZE_LIMITS["archival"]
            if len(new_core) > core_limit or len(new_archival) > archival_limit:
                logger.warning(
                    "Sleep-time memory: LLM produced oversized blocks for user '%s' "
                    "(core: %d/%d, archival: %d/%d) — skipping write",
                    user_id,
                    len(new_core),
                    core_limit,
                    len(new_archival),
                    archival_limit,
                )
                return
            await update_memory_block(user_id, new_core, "core")
            await update_memory_block(user_id, new_archival, "archival")
            logger.info(
                "Sleep-time memory updated for user '%s' (core: %d->%d chars, archival: %d->%d chars)",
                user_id,
                len(current_core),
                len(new_core),
                len(current_archival),
                len(new_archival),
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
