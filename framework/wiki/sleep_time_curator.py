"""Conservative sleep-time curation for the user Wiki."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import json
import logging

from config.settings import DEFAULT_TOOL_LLM_MODEL
from framework.context.tool_context import get_tenant_id
from framework.database.base import WikiPageSummaryData
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.observability.usage_context import main_agent_usage_attribution
from framework.prompts.system_context import system_event_block
from framework.wiki.wiki_service import (
    MAX_WIKI_PAGE_CHARS,
    get_wiki_page,
    list_wiki_page_summaries,
    upsert_wiki_page,
    validate_wiki_page_path,
)

logger = get_logger()

MAX_WIKI_CURATOR_PATHS = 40
MAX_WIKI_CURATOR_PAGE_CHARS = 6000

_WIKI_DECISION_PROMPT = """\
You are deciding whether this settled conversation should update the user's
agent Wiki. The Wiki is a Confluence-style notebook for durable, synthesized,
longer-form knowledge: project notes, decisions, procedures, policies, reference
guides, research summaries, and reusable context.

Do NOT use the Wiki for short-lived task state, small atomic facts/preferences
that belong in Core/Archival memory, or raw source material that belongs in
attachments/files.

Existing Wiki pages:
<wiki_pages>
{wiki_pages}
</wiki_pages>

Recent conversation:
<conversation>
{conversation}
</conversation>

Return JSON with `action`, `path`, `confidence`, and `reason`.
- action must be "none", "create", or "update".
- Choose "none" unless there is a high-confidence, durable wiki-worthy note.
- Choose at most one page. Prefer updating an existing page for the same topic.
- Use stable relative markdown paths like "projects/acme.md" or "decisions/2026-05-memory-model.md".
- Do not request deletion; automatic Wiki deletion is intentionally disabled.
"""

WIKI_DECISION_SCHEMA = strict_json_schema(
    "wiki_curation_decision",
    properties={
        "action": {"type": "string", "enum": ["none", "create", "update"]},
        "path": {"type": "string"},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
        "reason": {"type": "string"},
    },
    required=["action", "path", "confidence", "reason"],
)

_WIKI_CONTENT_PROMPT = """\
You are maintaining one page in the user's agent Wiki.

Page path: {path}
Action: {action}

Current page content:
<current_page>
{current_page}
</current_page>

Recent conversation:
<conversation>
{conversation}
</conversation>

Return JSON with `unchanged` and `content`.
- Set unchanged=true if the page should not change after all.
- Otherwise content must be the complete markdown page content.
- Keep the page concise, synthesized, and useful as long-term reference.
- Preserve useful existing content; merge instead of appending duplicates.
- Include concrete dates for time-bound decisions or policies.
- Do not store secrets, credentials, raw transcripts, tool dumps, rejected ideas,
  or small facts/preferences that belong in Core/Archival memory.
"""

WIKI_CONTENT_SCHEMA = strict_json_schema(
    "wiki_curation_content",
    properties={
        "unchanged": {"type": "boolean"},
        "content": {"type": "string"},
    },
    required=["unchanged", "content"],
)


def _render_wiki_pages_for_curator(pages: list[WikiPageSummaryData]) -> str:
    if not pages:
        return "(none)"
    return "\n".join(f"- {page.path} ({page.size_chars} chars)" for page in pages[:MAX_WIKI_CURATOR_PATHS])


async def _call_json_llm(prompt: str, schema: dict, *, max_tokens: int) -> dict | None:
    from framework.services.service_registry import ServiceRegistry

    llm_service = ServiceRegistry.get("llm_service")
    with main_agent_usage_attribution():
        response = await llm_service.create_chat_completion(
            messages=[{"role": "user", "content": prompt}],
            model=DEFAULT_TOOL_LLM_MODEL,
            temperature=0.0,
            stream=False,
            max_tokens=max_tokens,
            response_format=schema,
            tenant_id=get_tenant_id(),
            model_use_case="tool",
        )
    raw_content = response.choices[0].message.content
    if not raw_content:
        return None
    payload = json.loads(raw_content)
    return payload if isinstance(payload, dict) else None


def _wiki_update_part_id(conversation_id: str, path: str) -> str:
    digest = hashlib.sha256(f"{conversation_id}:{path}".encode()).hexdigest()[:20]
    return f"wiki_update_{digest}"


async def _record_wiki_update_event(*, conversation_id: str, path: str, action: str) -> None:
    """Best-effort timeline signal for automatic Wiki writes."""
    from framework.services.conversation_service import ConversationService

    display_action = "Created" if action == "create" else "Updated"
    trigger_display = f"{display_action} Wiki page {path}"
    try:
        await ConversationService.add_system_event_part(
            conversation_id=conversation_id,
            content=system_event_block(
                "wiki_updated",
                trigger_display,
                {"path": path, "action": action},
            ),
            part_id=_wiki_update_part_id(conversation_id, path),
            extra_metadata={
                "trigger_type": "wiki_update",
                "trigger_display": trigger_display,
                "show_in_timeline": True,
                "wiki_path": path,
                "wiki_action": action,
            },
        )
    except (RuntimeError, ValueError, OSError) as e:
        logger.warning(
            f"Failed to record Wiki update event for {conversation_id}:{path}: {e}",
            event="wiki_update_event_write_failed",
            data={"conversation_id": conversation_id, "path": path, "action": action, "error": str(e)},
        )


async def run_sleep_time_wiki_curation(
    *,
    conversation_id: str,
    user_id: str,
    conversation_text: str,
    outcome: Callable[..., None],
) -> None:
    """Create or update at most one Wiki page after a settled conversation."""
    try:
        pages = await list_wiki_page_summaries(user_id, limit=MAX_WIKI_CURATOR_PATHS)
        decision = await _call_json_llm(
            _WIKI_DECISION_PROMPT.format(
                wiki_pages=_render_wiki_pages_for_curator(pages),
                conversation=conversation_text,
            ),
            WIKI_DECISION_SCHEMA,
            max_tokens=500,
        )
        if not decision:
            outcome("wiki_skipped_empty_response")
            return

        action = str(decision.get("action") or "none")
        if action == "none":
            outcome("wiki_unchanged")
            return
        if action not in {"create", "update"} or decision.get("confidence") != "high":
            outcome("wiki_skipped_low_confidence")
            return

        path = validate_wiki_page_path(str(decision.get("path") or ""))
        current = await get_wiki_page(user_id, path)
        if action == "create" and current is not None:
            outcome("wiki_skipped_exists")
            return
        if action == "update" and current is None:
            outcome("wiki_skipped_missing")
            return
        if current is not None and len(current.content) > MAX_WIKI_CURATOR_PAGE_CHARS:
            outcome("wiki_skipped_large_page", page_chars=len(current.content))
            return

        content_payload = await _call_json_llm(
            _WIKI_CONTENT_PROMPT.format(
                path=path,
                action=action,
                current_page=current.content if current else "(new page)",
                conversation=conversation_text,
            ),
            WIKI_CONTENT_SCHEMA,
            max_tokens=2500,
        )
        if not content_payload or content_payload.get("unchanged"):
            outcome("wiki_unchanged")
            return

        content = str(content_payload.get("content") or "").strip()
        if not content:
            outcome("wiki_skipped_empty_content")
            return
        if len(content) > min(MAX_WIKI_CURATOR_PAGE_CHARS, MAX_WIKI_PAGE_CHARS):
            outcome("wiki_skipped_oversize", page_chars=len(content))
            return

        await upsert_wiki_page(
            user_id,
            path,
            content,
            expected_updated_at=current.updated_at if current else None,
        )
        await _record_wiki_update_event(conversation_id=conversation_id, path=path, action=action)
        outcome("wiki_updated")
    except (ValueError, TypeError, RuntimeError, json.JSONDecodeError) as e:
        outcome("wiki_skipped_error", level=logging.WARNING, error=repr(str(e)))
