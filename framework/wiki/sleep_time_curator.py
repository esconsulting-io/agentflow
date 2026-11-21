"""Conservative sleep-time curation for the user Wiki."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import logging
import re
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import SQLAlchemyError

from framework.context.tool_context import get_tenant_id
from framework.database.base import WikiPageSummaryData
from framework.execution.runtime_partition import PersonalScopePartition
from framework.llm.litellm_service import ModelPricingMissingError
from framework.llm.reasoning import background_reasoning_for_model
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger
from framework.memory.maintenance_progress import OutcomeRecorder, WikiCurationOutcome, maintenance_usage_context
from framework.observability.usage_context import main_agent_usage_attribution
from framework.services.system_events import OpenWikiPageSystemEventAction, SystemEventKind, write_system_event
from framework.utils.text_edits import ExactTextAmbiguous, ExactTextNotFound, replace_exact_text
from framework.wiki.wiki_service import (
    MAX_WIKI_PAGE_CHARS,
    edit_wiki_page,
    get_wiki_page,
    list_relevant_wiki_page_summaries,
    select_wiki_curation_terms,
    upsert_wiki_page,
    validate_wiki_page_path,
)

logger = get_logger()

if TYPE_CHECKING:
    from framework.memory.maintenance_progress import MaintenanceClaim

MAX_WIKI_CURATOR_PATHS = 40
MAX_WIKI_CURATOR_EXCERPT_CHARS = 12_000
MAX_WIKI_CURATOR_PATCH_CHARS = 12_000
_MARKDOWN_HEADING_RE = re.compile(r"(?m)^#{1,6}[ \t]+.+$")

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

Return JSON with `action`, `path`, and `confidence`.
- action must be "none", "create", or "update".
- Choose "none" unless there is a high-confidence, durable wiki-worthy note.
- Choose at most one page. Prefer updating an existing page for the same topic.
- For an ongoing project discussed across sessions, keep one canonical overview page at
  "projects/<project-slug>.md". Update that page for later project decisions instead of creating a near-duplicate
  page for each conversation or document. The overview may link to existing, independently useful child pages.
- Create a separate child page only when the source contains substantial reference material that should stand on
  its own; keep the overview as the index of current status, key decisions, and links.
- Use stable relative markdown paths like "projects/acme.md" or "decisions/2026-05-memory-model.md".
- Do not request deletion; automatic Wiki deletion is intentionally disabled.
"""

WIKI_DECISION_SCHEMA = strict_json_schema(
    "wiki_curation_decision",
    properties={
        "action": {"type": "string", "enum": ["none", "create", "update"]},
        "path": {"type": "string"},
        "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
    },
    required=["action", "path", "confidence"],
)

_WIKI_CREATE_PROMPT = """\
You are creating one page in the user's agent Wiki.

Page path: {path}

Recent conversation:
<conversation>
{conversation}
</conversation>

Return JSON with `unchanged` and `content`.
- Set unchanged=true if the page should not change after all.
- Otherwise content must be the complete new markdown page content.
- Keep the page concise, synthesized, and useful as long-term reference.
- Include concrete dates for time-bound decisions or policies.
- For a project overview, distinguish current terms from history and link only to related pages that already exist.
- Prefer one canonical overview over repeated pages that summarize individual conversations about the same project.
- Do not store secrets, credentials, raw transcripts, tool dumps, rejected ideas,
  or small facts/preferences that belong in Core/Archival memory.
"""

WIKI_CREATE_SCHEMA = strict_json_schema(
    "wiki_curation_create",
    properties={
        "unchanged": {"type": "boolean"},
        "content": {"type": "string"},
    },
    required=["unchanged", "content"],
)

_WIKI_UPDATE_PROMPT = """\
You are maintaining one bounded section of an existing page in the user's agent Wiki.

Page path: {path}

Relevant current-page excerpt:
<current_page_excerpt>
{current_page_excerpt}
</current_page_excerpt>

Recent conversation:
<conversation>
{conversation}
</conversation>

Return JSON with `unchanged`, `old_text`, and `new_text`.
- Set unchanged=true when this excerpt should not change after all; then return empty strings for both text fields.
- Otherwise old_text must be the smallest useful non-empty exact substring copied from the excerpt, and new_text must
  be a non-empty complete replacement. The replacement is applied atomically only when old_text occurs exactly once.
- Preserve headings and useful existing knowledge. Merge the new information instead of adding duplicate facts.
- When a dated source explicitly changes or supersedes a fact, replace the old active value. Keep the prior value only
  as clearly labeled history with its source/date; never leave both values presented as current. Prefer the newest
  explicit source, and leave the page unchanged when the sources do not establish which value governs.
- Keep a project's current summary on its canonical overview page. Add a link to an existing child page when it has
  useful supporting detail; do not create another near-duplicate overview.
- Keep the replacement concise and include concrete dates for time-bound decisions or policies.
- Do not modify unrelated sections or store secrets, raw transcripts, tool dumps, rejected ideas, or small facts that
  belong in Core/Archival memory.
"""

WIKI_UPDATE_SCHEMA = strict_json_schema(
    "wiki_curation_update",
    properties={
        "unchanged": {"type": "boolean"},
        "old_text": {"type": "string"},
        "new_text": {"type": "string"},
    },
    required=["unchanged", "old_text", "new_text"],
)


class _StrictCuratorOutput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _WikiDecision(_StrictCuratorOutput):
    action: Literal["none", "create", "update"]
    path: str
    confidence: Literal["low", "medium", "high"]


class _WikiCreate(_StrictCuratorOutput):
    unchanged: bool
    content: str


class _WikiUpdate(_StrictCuratorOutput):
    unchanged: bool
    old_text: str
    new_text: str


_CuratorOutputT = TypeVar("_CuratorOutputT", bound=_StrictCuratorOutput)


def _render_wiki_pages_for_curator(pages: list[WikiPageSummaryData]) -> str:
    if not pages:
        return "(none)"
    return "\n".join(f"- {page.path} ({page.size_chars} chars)" for page in pages)


def _select_relevant_page_excerpt(content: str, conversation_text: str) -> str:
    """Choose one conversation-relevant Markdown section without loading the whole page into the prompt."""
    if len(content) <= MAX_WIKI_CURATOR_EXCERPT_CHARS:
        return content

    headings = list(_MARKDOWN_HEADING_RE.finditer(content))
    sections: list[tuple[int, int]] = []
    if not headings:
        sections.append((0, len(content)))
    else:
        if headings[0].start() > 0:
            sections.append((0, headings[0].start()))
        sections.extend(
            (heading.start(), headings[index + 1].start() if index + 1 < len(headings) else len(content))
            for index, heading in enumerate(headings)
        )

    terms = select_wiki_curation_terms(conversation_text)

    def section_score(section: tuple[int, int]) -> tuple[int, int]:
        start, end = section
        section_text = content[start:end].lower()
        score = sum(min(section_text.count(term), 3) for term in terms)
        return score, -start

    selected_start, selected_end = max(sections, key=section_score)
    if selected_end - selected_start <= MAX_WIKI_CURATOR_EXCERPT_CHARS:
        return content[selected_start:selected_end]

    section_lower = content[selected_start:selected_end].lower()
    match_offsets = [section_lower.find(term) for term in terms if section_lower.find(term) >= 0]
    focus = min(match_offsets) if match_offsets else 0
    excerpt_start = max(selected_start, selected_start + focus - (MAX_WIKI_CURATOR_EXCERPT_CHARS // 3))
    excerpt_end = min(selected_end, excerpt_start + MAX_WIKI_CURATOR_EXCERPT_CHARS)
    excerpt_start = max(selected_start, excerpt_end - MAX_WIKI_CURATOR_EXCERPT_CHARS)
    return content[excerpt_start:excerpt_end]


async def _call_json_llm(
    prompt: str,
    schema: dict[str, Any],
    output_type: type[_CuratorOutputT],
    *,
    max_tokens: int,
    on_provider_dispatch: Callable[[], None] | None = None,
) -> _CuratorOutputT | None:
    from framework.services.service_registry import ServiceRegistry
    from framework.services.tenant_llm_service import resolve_task_model

    llm_service = ServiceRegistry.get("llm_service")
    dispatch_reported = False

    def report_provider_dispatch() -> None:
        nonlocal dispatch_reported
        if dispatch_reported:
            return
        dispatch_reported = True
        if on_provider_dispatch is not None:
            on_provider_dispatch()

    with main_agent_usage_attribution():
        resolved = await resolve_task_model("wiki curation", require_json_schema=True)
        response = await llm_service.create_chat_completion(
            messages=[{"role": "user", "content": prompt}],
            model=resolved.model,
            stream=False,
            # Pin background reasoning explicitly: this helper must never inherit a
            # chat-path reasoning default, whose change would silently move its
            # cost and latency budget.
            reasoning=background_reasoning_for_model(resolved.model),
            max_tokens=max_tokens,
            response_format=schema,
            tenant_id=get_tenant_id(),
            context=maintenance_usage_context(),
            _on_provider_dispatch=report_provider_dispatch,
            _resolved_model=resolved,
        )
        report_provider_dispatch()
    raw_content = response.choices[0].message.content
    if not raw_content:
        return None
    return output_type.model_validate_json(raw_content)


def _wiki_update_part_id(conversation_id: str, path: str) -> str:
    digest = hashlib.sha256(f"{conversation_id}:{path}".encode()).hexdigest()[:20]
    return f"wiki_update_{digest}"


async def _record_wiki_update_event(*, conversation_id: str, path: str, action: Literal["create", "update"]) -> None:
    """Best-effort timeline signal for automatic Wiki writes."""
    display_action = "Created" if action == "create" else "Updated"
    trigger_display = f"{display_action} Wiki page {path}"
    try:
        await write_system_event(
            conversation_id=conversation_id,
            part_id=_wiki_update_part_id(conversation_id, path),
            kind=SystemEventKind.WIKI_UPDATE,
            trigger_display=trigger_display,
            body=trigger_display,
            attrs={"path": path, "action": action},
            metadata={
                "wiki_path": path,
                "wiki_action": action,
            },
            internal_action=OpenWikiPageSystemEventAction(label="Open Wiki page", path=path),
        )
    except (RuntimeError, ValueError, OSError, SQLAlchemyError) as e:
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
    scope_partition_key: str | None,
    outcome: OutcomeRecorder[WikiCurationOutcome],
    on_provider_dispatch: Callable[[], None] | None = None,
    maintenance_claim: MaintenanceClaim | None = None,
) -> None:
    """Create or update at most one Wiki page after a settled conversation."""
    partition = PersonalScopePartition(scope_partition_key)
    provider_dispatch_started = False

    def mark_provider_dispatch_started() -> None:
        nonlocal provider_dispatch_started
        provider_dispatch_started = True
        if on_provider_dispatch is not None:
            on_provider_dispatch()

    try:
        pages = await list_relevant_wiki_page_summaries(
            user_id,
            conversation_text,
            limit=MAX_WIKI_CURATOR_PATHS,
            partition=partition,
        )
        decision = await _call_json_llm(
            _WIKI_DECISION_PROMPT.format(
                wiki_pages=_render_wiki_pages_for_curator(pages),
                conversation=conversation_text,
            ),
            WIKI_DECISION_SCHEMA,
            _WikiDecision,
            max_tokens=500,
            on_provider_dispatch=mark_provider_dispatch_started,
        )
        if decision is None:
            outcome("wiki_skipped_empty_response")
            return

        action = decision.action
        if action == "none":
            outcome("wiki_unchanged")
            return
        if decision.confidence != "high":
            outcome("wiki_skipped_low_confidence")
            return

        path = validate_wiki_page_path(decision.path)
        current = await get_wiki_page(user_id, path, partition=partition)
        if action == "create" and current is not None:
            outcome("wiki_skipped_exists")
            return
        if action == "update" and current is None:
            outcome("wiki_skipped_missing")
            return
        if action == "create":
            content_payload = await _call_json_llm(
                _WIKI_CREATE_PROMPT.format(path=path, conversation=conversation_text),
                WIKI_CREATE_SCHEMA,
                _WikiCreate,
                max_tokens=3500,
                on_provider_dispatch=mark_provider_dispatch_started,
            )
            if content_payload is None:
                outcome("wiki_skipped_empty_response")
                return
            if content_payload.unchanged:
                outcome("wiki_unchanged")
                return

            content = content_payload.content
            if not content.strip():
                outcome("wiki_skipped_empty_content")
                return
            if len(content) > MAX_WIKI_PAGE_CHARS:
                outcome("wiki_skipped_oversize", page_chars=len(content))
                return
            await upsert_wiki_page(
                user_id,
                path,
                content,
                expected_updated_at=None,
                maintenance_claim=maintenance_claim,
                partition=partition,
            )
        else:
            assert current is not None
            excerpt = _select_relevant_page_excerpt(current.content, conversation_text)
            content_payload = await _call_json_llm(
                _WIKI_UPDATE_PROMPT.format(
                    path=path,
                    current_page_excerpt=excerpt,
                    conversation=conversation_text,
                ),
                WIKI_UPDATE_SCHEMA,
                _WikiUpdate,
                max_tokens=3500,
                on_provider_dispatch=mark_provider_dispatch_started,
            )
            if content_payload is None:
                outcome("wiki_skipped_empty_response")
                return
            if content_payload.unchanged:
                outcome("wiki_unchanged")
                return

            old_text = content_payload.old_text
            new_text = content_payload.new_text
            if not old_text or not new_text:
                outcome("wiki_skipped_malformed_patch")
                return
            if old_text not in excerpt:
                outcome("wiki_skipped_patch_outside_excerpt")
                return
            try:
                patched_content, _ = replace_exact_text(current.content, old_text, new_text)
            except ExactTextNotFound:
                outcome("wiki_skipped_ambiguous_patch", occurrences=0)
                return
            except ExactTextAmbiguous as exc:
                outcome("wiki_skipped_ambiguous_patch", occurrences=exc.occurrences)
                return
            if old_text == new_text:
                outcome("wiki_unchanged")
                return
            if len(new_text) > MAX_WIKI_CURATOR_PATCH_CHARS:
                outcome("wiki_skipped_oversize_patch", patch_chars=len(new_text))
                return
            if len(patched_content) > MAX_WIKI_PAGE_CHARS:
                outcome("wiki_skipped_oversize_page", page_chars=len(patched_content))
                return
            await edit_wiki_page(
                user_id,
                path,
                old_text,
                new_text,
                expected_updated_at=current.updated_at,
                maintenance_claim=maintenance_claim,
                partition=partition,
            )
        await _record_wiki_update_event(conversation_id=conversation_id, path=path, action=action)
        outcome("wiki_updated")
    except ModelPricingMissingError:
        raise
    except (ValueError, TypeError, RuntimeError) as e:
        if not provider_dispatch_started:
            raise
        outcome("wiki_skipped_error", level=logging.WARNING, error=repr(str(e)))
