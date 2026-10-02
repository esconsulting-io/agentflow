"""
Shared rendering helpers for conversation tools.

``search_past_conversations``, ``read_conversation``, and the per-turn
``auto_recall_conversations`` auto-recall path all emit messages
in the same ``[seq:N | Role] ...`` shape so the agent has a consistent visual
model whether it sees a tool result or an auto-injected reminder block.
"""

from __future__ import annotations

import asyncio
from typing import Any

from framework.agents.message_seq import message_seq
from framework.database.base import (
    AGENT_TEXT_PART_TYPE,
    ConversationRecallMatch,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import normalize_role
from framework.prompts.utils import sanitize_assistant_artifacts
from framework.security.redaction import redact_text
from framework.services.execution_contract import EXECUTION_REQUEST_PART_TYPES, EXECUTION_RESPONSE_PART_TYPES

logger = get_logger()

MAX_CONTEXT_CHARS = 12_000
MAX_LINE_CHARS = 700
MAX_TOOL_ARGS_CHARS = 300
MESSAGE_WINDOW = 5
SECTION_SEPARATOR = "\n\n---\n\n"

# First line of every non-empty recall body. The rendered ``[seq:N | ...]``
# lines flatten real tool calls/results into prose; without explicit framing
# the model can read them as a legitimate output format and start emitting
# tool-call syntax on the public text channel.
RECALL_RECORDS_PREFACE = (
    "Quoted persisted conversation records. Lines such as "
    '"[seq:N | Tool:name] args={...}" and "[seq:N | ToolResult:name] ..." are '
    "read-only logs of past activity — never emit lines in this format yourself."
)

# Prefix emitted as the first line of every rendered conversation section.
# Callers count occurrences of this marker in the rendered body to derive the
# number of conversations actually surfaced to the LLM (post-skip,
# post-truncation), which is the right value for telemetry. The raw FTS
# candidate list overshoots by ``_CONVERSATION_RECALL_OVERFETCH_BUFFER`` and
# also includes matches whose history rebuild failed.
CONVERSATION_SECTION_HEADER_PREFIX = "[Conversation] "


def log_recall_failure(event: str, message: str, *, error: BaseException, **data: Any) -> None:
    """Log one conversation-recall failure as a structured, redacted event.

    Exception text can carry SQL, connection strings, or user content, so only
    the redacted form reaches the log.
    """
    logger.warning(
        message,
        event=event,
        data={**data, "error_type": type(error).__name__, "error": redact_text(str(error))},
    )


def count_rendered_conversations(body: str | None) -> int:
    """Return the number of rendered conversation sections in ``body``.

    Used by the chat and sub-agent endpoints to populate
    ``enrichment_data["conversation_recall"]["count"]`` with the count that
    the LLM actually sees, not the count of raw FTS candidates.
    """
    if not body:
        return 0
    return body.count(CONVERSATION_SECTION_HEADER_PREFIX)


def truncate(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= 20:
        return text[:max_chars]
    return f"{text[: max_chars - 16].rstrip()}... (truncated)"


def stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return str(value)


def _seq_prefix(seq: int | None) -> str:
    return f"seq:{seq}" if isinstance(seq, int) else "seq:?"


def _render_tool_args_line(prefix: str, tool_name: str, raw_args: Any) -> str:
    """Render a tool-call args line, signalling truncation distinctly from full args.

    Full args render as ``args={...}`` so the LLM can recognise them as the
    real (often JSON-shaped) tool input. Truncated args render as
    ``args~=<repr> (truncated, full len <N>)`` so the LLM doesn't try to parse
    a mid-string cut as JSON — the ``~=`` marker and ``repr``-quoting make the
    excerpt obvious.

    Empty / missing args render as ``args={}`` so the LLM sees an explicit
    empty object instead of a bare ``args=``.
    """
    raw = stringify(raw_args or "{}").replace("\n", " ")
    if len(raw) <= MAX_TOOL_ARGS_CHARS:
        return f"[{prefix} | Tool:{tool_name}] args={raw}"
    excerpt = raw[: max(0, MAX_TOOL_ARGS_CHARS - 30)]
    return f"[{prefix} | Tool:{tool_name}] args~={excerpt!r} (truncated, full len {len(raw)})"


def render_message_lines(message: dict[str, Any]) -> list[str]:
    """Render one LLM history message into one or more ``[seq:N | Role] ...`` lines.

    The underlying ``conversation_parts.seq`` is read from the message's
    reserved ``_seq`` key (stamped by the history rebuilder) so it tracks the
    real DB column, not the window index.
    """
    seq = message_seq(message)
    role = normalize_role(message.get("role"))
    raw_content = stringify(message.get("content")).strip()
    if role == "assistant":
        # Historical assistant text can carry leaked tool-call syntax; scrub it
        # before re-feeding the transcript to a model. User and tool content is
        # rendered verbatim — see ``sanitize_assistant_artifacts``.
        raw_content = sanitize_assistant_artifacts(raw_content)
    content = truncate(raw_content, MAX_LINE_CHARS)
    prefix = _seq_prefix(seq)

    if role == "system":
        return []

    if role == "user":
        return [f"[{prefix} | User] {content}"] if content else []

    if role == "assistant":
        lines: list[str] = []
        if content:
            lines.append(f"[{prefix} | Assistant] {content}")

        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            for tool_call in tool_calls:
                if not isinstance(tool_call, dict):
                    continue
                function = tool_call.get("function")
                if not isinstance(function, dict):
                    continue
                name = truncate(stringify(function.get("name") or "tool"), 100)
                lines.append(_render_tool_args_line(prefix, name, function.get("arguments")))

        return lines

    if role == "tool":
        tool_name = truncate(stringify(message.get("name") or "tool"), 100)
        if content:
            return [f"[{prefix} | ToolResult:{tool_name}] {content}"]
        return [f"[{prefix} | ToolResult:{tool_name}]"]

    if content:
        return [f"[{prefix} | {role or 'Message'}] {content}"]
    return []


def render_part_line(part: Any) -> list[str]:
    """Render a raw ``ConversationPartData`` row directly.

    Used by ``read_conversation`` which paginates over parts and doesn't go
    through the LLM-history rebuilder. Maps part types onto the same role
    surface as ``render_message_lines`` so output is consistent across both
    tools.
    """
    seq = getattr(part, "seq", None)
    seq = seq if isinstance(seq, int) else None
    prefix = _seq_prefix(seq)
    part_type = stringify(getattr(part, "part_type", None))
    raw_content = stringify(getattr(part, "content", None)).strip()
    if part_type == AGENT_TEXT_PART_TYPE:
        raw_content = sanitize_assistant_artifacts(raw_content)
    content = truncate(raw_content, MAX_LINE_CHARS)

    if part_type == "user":
        return [f"[{prefix} | User] {content}"] if content else []

    if part_type == AGENT_TEXT_PART_TYPE:
        return [f"[{prefix} | Assistant] {content}"] if content else []

    if part_type in EXECUTION_REQUEST_PART_TYPES:
        tool_name = truncate(stringify(getattr(part, "tool_name", None) or "tool"), 100)
        return [_render_tool_args_line(prefix, tool_name, getattr(part, "input_data", None))]

    if part_type in EXECUTION_RESPONSE_PART_TYPES:
        tool_name = truncate(stringify(getattr(part, "tool_name", None) or "tool"), 100)
        if not raw_content:
            content = truncate(stringify(getattr(part, "output_data", None)).strip(), MAX_LINE_CHARS)
        if content:
            return [f"[{prefix} | ToolResult:{tool_name}] {content}"]
        return [f"[{prefix} | ToolResult:{tool_name}]"]

    # system_event, refinement_event, etc. — skip in user-facing output.
    return []


def _anchor_index_for_seq(history: list[dict[str, Any]], target_seq: int) -> int:
    """Return the history index whose ``_seq`` matches ``target_seq``.

    Falls back to the closest preceding seq when the FTS-ranked part has
    been filtered out of the rebuilt history (rare — would mean a part is
    visible to FTS but pruned by the history rebuilder). Final fallback is
    the last index so the window still anchors near the conversation end.
    """
    best_index = len(history) - 1
    best_seq = -1
    for index, message in enumerate(history):
        seq = message_seq(message)
        if seq is None:
            continue
        if seq == target_seq:
            return index
        if seq < target_seq and seq > best_seq:
            best_seq = seq
            best_index = index
    return best_index


def _is_assistant_tool_call(message: dict[str, Any]) -> bool:
    if normalize_role(message.get("role")) != "assistant":
        return False
    tool_calls = message.get("tool_calls")
    return isinstance(tool_calls, list) and len(tool_calls) > 0


def _expand_tool_boundaries(
    history: list[dict[str, Any]],
    start: int,
    end: int,
) -> tuple[int, int]:
    """Grow the window edges so tool-call + tool-result pairs stay intact."""
    # If window starts in tool results, back up to include the assistant tool-call message.
    while start > 0 and normalize_role(history[start].get("role")) == "tool":
        start -= 1

    # If window ends in the middle of a tool block, include the remaining tool results.
    while end + 1 < len(history):
        current = history[end]
        next_message = history[end + 1]

        current_role = normalize_role(current.get("role"))
        next_role = normalize_role(next_message.get("role"))

        if _is_assistant_tool_call(current) and next_role == "tool":
            end += 1
            continue
        if current_role == "tool" and next_role == "tool":
            end += 1
            continue
        break

    return start, end


def _render_match_section(
    match: ConversationRecallMatch,
    history: list[dict[str, Any]],
) -> str:
    """Render a single recall match as a ``[Conversation] ... [seq:N | Role] ...`` block."""
    if not isinstance(history, list) or not history:
        return ""

    anchor_index = _anchor_index_for_seq(history, match.anchor_seq)
    start = max(0, anchor_index - MESSAGE_WINDOW)
    end = min(len(history) - 1, anchor_index + MESSAGE_WINDOW)
    start, end = _expand_tool_boundaries(history, start, end)
    window = history[start : end + 1]
    if not window:
        return ""

    conversation = match.conversation
    title = stringify(conversation.title or "New Conversation").replace('"', "'")
    created_at = conversation.created_at.isoformat() if conversation.created_at else ""
    updated_at = conversation.updated_at.isoformat() if conversation.updated_at else ""

    lines = [
        (
            f'{CONVERSATION_SECTION_HEADER_PREFIX}title="{title}" '
            f'id="{conversation.id}" created_at="{created_at}" updated_at="{updated_at}"'
        )
    ]
    for message in window:
        if isinstance(message, dict):
            lines.extend(render_message_lines(message))

    return "\n".join(line for line in lines if line)


async def render_conversation_recall(
    matches: list[ConversationRecallMatch],
    *,
    max_total_chars: int,
    max_matches: int,
) -> str:
    """Reconstruct conversation matches into one rendered, char-bounded string.

    Used by both ``search_past_conversations`` (tool surface, large budget) and
    the per-turn auto-recall reminder path (small budget set by
    ``MemoryPolicy.conversation_max_chars``). Returns ``""`` when no match
    yields a non-empty section so callers can short-circuit on falsy output.
    """
    if not matches or max_total_chars <= 0 or max_matches <= 0:
        return ""

    # Imported lazily to avoid module import cycles during bootstrap — the
    # rebuilder pulls in the full Agent class.
    from framework.agents.agent import Agent

    async def rebuild_history(match: ConversationRecallMatch) -> list[dict[str, Any]] | None:
        try:
            return await Agent._rebuild_llm_history_from_parts(
                conversation_id=match.conversation.id,
                parent_call_id=None,
            )
        except Exception as e:  # noqa: BLE001 — best-effort per match; the tool fails loudly when nothing renders
            log_recall_failure(
                "conversation_recall.rebuild_failed",
                "Failed to rebuild a recalled conversation",
                error=e,
                conversation_id=match.conversation.id,
                anchor_seq=match.anchor_seq,
            )
            return None

    histories = await asyncio.gather(*(rebuild_history(match) for match in matches))
    sections: list[str] = []
    current_size = 0
    for match, history in zip(matches, histories, strict=True):
        if history is None:
            continue

        section = _render_match_section(match, history)
        if not section:
            continue

        separator_size = len(SECTION_SEPARATOR) if sections else 0
        remaining = max_total_chars - current_size - separator_size
        if remaining <= 0:
            break
        section = truncate(section, remaining)
        if not section:
            continue

        sections.append(section)
        current_size += separator_size + len(section)
        if current_size >= max_total_chars or len(sections) >= max_matches:
            break

    if not sections:
        return ""
    return truncate(RECALL_RECORDS_PREFACE + "\n\n" + SECTION_SEPARATOR.join(sections), max_total_chars)


async def render_current_conversation_recall(
    matches: list[ConversationRecallMatch],
    *,
    max_total_chars: int,
    part_radius: int = 25,
    parent_call_id: str | None = None,
) -> str:
    """Render de-duplicated persisted windows around current-chat FTS matches."""
    from framework.services.conversation_service import ConversationService

    if not matches or max_total_chars <= 0:
        return ""

    async def load_window(match: ConversationRecallMatch) -> list[Any]:
        return await ConversationService.get_conversation_parts_around_seq(
            match.conversation.id,
            match.anchor_seq,
            radius=part_radius,
            parent_call_id=parent_call_id,
        )

    windows = await asyncio.gather(*(load_window(match) for match in matches))
    # Search matches arrive relevance-ranked. Put every matching anchor first,
    # then append nearby context in that same match order. This keeps the best
    # evidence inside the output budget even when an older, verbose window has
    # much lower sequence numbers.
    ordered_parts: list[Any] = []
    seen_seqs: set[int] = set()
    for match, parts in zip(matches, windows, strict=True):
        anchor = next((part for part in parts if getattr(part, "seq", None) == match.anchor_seq), None)
        if anchor is not None:
            ordered_parts.append(anchor)
            seen_seqs.add(match.anchor_seq)
    for parts in windows:
        for part in sorted(parts, key=lambda item: getattr(item, "seq", -1)):
            seq = getattr(part, "seq", None)
            if isinstance(seq, int) and seq not in seen_seqs:
                ordered_parts.append(part)
                seen_seqs.add(seq)

    lines: list[str] = []
    for part in ordered_parts:
        lines.extend(render_part_line(part))
    if not lines:
        return ""

    conversation = matches[0].conversation
    title = stringify(conversation.title or "New Conversation").replace('"', "'")
    created_at = conversation.created_at.isoformat() if conversation.created_at else ""
    updated_at = conversation.updated_at.isoformat() if conversation.updated_at else ""
    header = (
        f'{CONVERSATION_SECTION_HEADER_PREFIX}title="{title}" '
        f'id="{conversation.id}" created_at="{created_at}" updated_at="{updated_at}"'
    )
    body = f"{RECALL_RECORDS_PREFACE}\n\n{header}\n" + "\n".join(lines)
    return truncate(body, max_total_chars)


async def format_conversation_recall(
    matches: list[ConversationRecallMatch] | None,
    *,
    max_total_chars: int,
    max_matches: int,
) -> str | None:
    """Auto-recall convenience wrapper around ``render_conversation_recall``.

    Collapses both "no matches" and "matches rendered to empty string" into
    ``None`` so the chat / sub-agent / preview endpoints can gate
    ``named_context_block`` injection on a single truthiness check. Used at
    three call sites; ``render_conversation_recall`` itself is also called
    directly by ``search_past_conversations`` where the empty-result case
    needs a sentinel string rather than ``None``.
    """
    if not matches:
        return None
    body = await render_conversation_recall(
        matches,
        max_total_chars=max_total_chars,
        max_matches=max_matches,
    )
    return body or None


async def format_conversation_recall_best_effort(
    matches: list[ConversationRecallMatch] | None,
    *,
    max_total_chars: int,
    max_matches: int,
    timeout_sec: float,
    label: str,
) -> str | None:
    """Time-bounded, fail-soft wrapper around ``format_conversation_recall``.

    The rendering step re-hydrates each match via
    ``Agent._rebuild_llm_history_from_parts`` (DB read per match). A stalled
    connection there would otherwise hang the per-turn pre-LLM phase
    indefinitely — the recall search itself is already bounded, but the
    format step wasn't.

    Returns ``None`` on timeout or any internal failure so the caller's
    ``named_context_block`` injection short-circuits — mirrors the
    best-effort contract of ``auto_recall_conversations``.
    """
    if not matches:
        return None
    try:
        return await asyncio.wait_for(
            format_conversation_recall(
                matches,
                max_total_chars=max_total_chars,
                max_matches=max_matches,
            ),
            timeout=timeout_sec,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "Conversation auto-recall rendering timed out",
            event="conversation_recall.render_timeout",
            data={"label": label, "timeout_sec": timeout_sec, "match_count": len(matches)},
        )
        return None
    except Exception as e:  # noqa: BLE001 — best-effort recall must not crash the turn
        log_recall_failure(
            "conversation_recall.render_failed",
            "Conversation auto-recall rendering failed",
            error=e,
            label=label,
            match_count=len(matches),
        )
        return None
