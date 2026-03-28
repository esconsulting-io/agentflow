"""
Stream middleware for processing LLM streams with XML tag buffering.

This middleware buffers streaming output, detects XML tags (both artifacts and UI components),
and ensures complete tags are emitted atomically to prevent partial rendering on the frontend.

Two categories of tags are handled:
1. Artifacts (draft_email, draft_meeting_invite):
   Creates DB records, emits
   [artifact:type:id:stream_status:has_renderable_payload:renderable_unit_count:renderable_unit_type]
   markers
2. Buffered UI Components (timeline, task_list, etc.): Buffers until complete, emits raw XML
   Unbuffered UI tags (table/charts/calendar/meetings/activity_timeline)
   pass through immediately.
"""

import asyncio
import json
import re
from typing import Any

from framework.artifacts import ARTIFACTS, derive_status
from framework.artifacts.context_writer import write_artifact_summary_part
from framework.attachments import search_attachment_files
from framework.logging.enhanced_logger import get_logger
from framework.services.artifact_service import ArtifactService
from framework.streaming.artifact_parsers import (
    ALL_BUFFERED_TAGS,
    ARTIFACT_TYPES,
    SELF_CLOSING_TAGS,
    STREAMING_ARTIFACT_TYPES,
    UNBUFFERED_UI_COMPONENT_TAGS,
    parse_artifact_xml,
)
from framework.streaming.plan_payload import (
    compute_plan_render_meta,
    parse_partial_draft_plan_xml,
)

logger = get_logger()

ENRICHABLE_ARTIFACT_TYPES = frozenset(
    t for t, s in ARTIFACTS.items() if s.enrichable
)


async def _enrich_artifact_summary(
    artifact_id: str,
    artifact_type: str,
    content: dict[str, Any],
    conversation_id: str,
) -> None:
    """Fetch a micro-summary from the Core API and upsert the context part.

    Runs as a fire-and-forget task after enrichable artifacts are created.
    Failures are logged and silently ignored (the fallback summary remains).
    """
    try:
        from framework.utils.serialization import safe_json_loads
        from tools.internal.field_writer import read_account_field
        from tools.internal.graphql_helper import execute_graphql

        account_id = content.get("account_id")
        if not account_id:
            return

        gql_data = await execute_graphql(
            "AccountSummaryPrompt",
            "query AccountSummaryPrompt($accountId: ID!) { accountSummaryPrompt(accountId: $accountId) }",
            {"accountId": account_id},
            tool_name="artifact_enrichment",
        )
        prompt_data = (gql_data or {}).get("accountSummaryPrompt")
        if isinstance(prompt_data, str):
            prompt_data = safe_json_loads(prompt_data, fallback=None)
        if not isinstance(prompt_data, dict):
            return

        account_uuid = prompt_data.get("accountUuid")
        account_name = prompt_data.get("accountName", "")
        runtime_summary: str | None = None

        if account_uuid:
            cached_raw = await read_account_field(
                account_uuid, "account_summary", tool_name="artifact_enrichment",
            )
            if cached_raw:
                cached = safe_json_loads(cached_raw, fallback=None)
                if isinstance(cached, dict) and cached.get("summary"):
                    summary_text = str(cached["summary"])
                    runtime_summary = (
                        summary_text[:200] if len(summary_text) > 200 else summary_text
                    )

        if not runtime_summary and account_name:
            runtime_summary = f"Account: {account_name}"

        if not runtime_summary:
            return

        await ArtifactService.update_artifact_state(
            artifact_id=artifact_id,
            state={"runtime_summary": runtime_summary},
        )

        spec = ARTIFACTS.get(artifact_type)
        if spec:
            updated_state = {"runtime_summary": runtime_summary}
            await write_artifact_summary_part(
                conversation_id=conversation_id,
                artifact_id=artifact_id,
                artifact_type=artifact_type,
                status=derive_status(spec, updated_state),
                summary=runtime_summary,
            )
    except Exception as e:
        logger.warning("Artifact enrichment failed for %s:%s: %s", artifact_type, artifact_id, e)


_EXPIRED_CACHE_MSG = (
    "\n\n*The cached data ({cache_id}) is no longer available. "
    "Please re-run the original query to get fresh results.*\n\n"
)

# Explicitly define buffered tags in middleware (unbuffered tags pass through).
BUFFERED_TAGS = ALL_BUFFERED_TAGS - UNBUFFERED_UI_COMPONENT_TAGS

# Pattern to detect opening tags for all buffered tag types
# Matches: <draft_email id="...">, <timeline ...>, <task_list ...>, etc.
TAG_OPEN_PATTERN = re.compile(r"<(" + "|".join(sorted(BUFFERED_TAGS)) + r")(?:\s+[^>]*)?>")

# Pattern to detect self-closing tags: <sparkline ... />, <badge ... />
SELF_CLOSING_PATTERN = re.compile(r"<(" + "|".join(SELF_CLOSING_TAGS) + r")(?:\s+[^>]*)?\s*/>")

# Pattern to detect potential partial opening tags at end of buffer.
# Keeps incomplete starts like "<cite", "<cite type=\"web\"", and "<cal"
# buffered until they can be parsed as complete opening/self-closing tags.
PARTIAL_TAG_PATTERN = re.compile(r"<[a-z_][a-z0-9_]*(?:\s+[^<>]*)?$|<$")

# Buffer size safeguards to prevent memory issues with malformed XML
MAX_BUFFER_SIZE = 512 * 1024  # 512KB - generous limit for large tables/data
BUFFER_WARNING_SIZE = 256 * 1024  # 256KB - log warning when exceeded
ID_ATTR_PATTERN = re.compile(r'id=["\']([^"\']+)["\']')

# Pattern to detect self-closing tags with a cache ref attribute.
# Matches only self-closing syntax (the prompt instructs the LLM to emit these):
#   <meetings ref="cr_abc123def456" />
#   <table ref="cr_abc123def456" />
#   <calendar view="week" ref="cr_abc123def456" />
CACHE_REF_TAG_PATTERN = re.compile(
    r"<(\w+)"  # group 1: tag name
    r"((?:\s+[^>]*?)?)"  # group 2: all attributes (optional)
    r'\s+ref=["\']'
    r"(cr_[a-f0-9]+)"  # group 3: cache_id
    r'["\']'
    r"((?:\s+[^>]*?)?)"  # group 4: trailing attributes (optional)
    r"\s*/>"
)
VALID_STREAM_STATUSES = {"in_progress", "executing", "complete", "error"}
ALLOWED_STREAM_STATUS_TRANSITIONS: dict[str | None, set[str]] = {
    None: {"in_progress"},
    "in_progress": {"in_progress", "executing", "complete", "error"},
    "executing": {"executing", "complete", "error"},
    "complete": {"complete"},
    "error": {"error"},
}


class ArtifactMiddleware:
    """
    Processes LLM stream, buffers XML tags until complete, and emits them atomically.

    Handles two categories:
    1. Artifacts (draft_email, draft_meeting_invite): Creates DB records, emits structured artifact markers
    2. Buffered UI Components (timeline, task_list, etc.): Emits complete XML for frontend parsing

    Buffered tags are hidden until complete; unbuffered tags stream through.

    Usage:
        middleware = ArtifactMiddleware(conversation_id, message_id)
        for chunk in llm_stream:
            processed = await middleware.process_chunk(chunk)
            yield processed
        # Handle any remaining buffered content
        final = await middleware.flush()
        if final:
            yield final
    """

    def __init__(
        self,
        conversation_id: str,
        message_id: str,
        *,
        expand_cache_refs: bool = True,
    ):
        """Initialize the middleware.

        Args:
            conversation_id: The conversation ID for artifact creation
            message_id: The assistant message ID that is creating artifacts
            expand_cache_refs: Whether to expand ref="cr_..." tags inline.
                Set to False for sub-agent streams so cache refs pass through
                intact to the parent agent and are only expanded in the
                client-facing stream.
        """
        self.conversation_id = conversation_id
        self.message_id = message_id
        self.expand_cache_refs = expand_cache_refs
        self.buffer = ""
        self.in_tag = False  # True when buffering inside a tag
        self.tag_type: str | None = None  # The current tag type being buffered
        self.tag_start: str | None = None  # The opening tag string
        self.active_artifact_id: str | None = None  # Existing/new artifact id for streaming artifacts
        self.artifact_execution_marked = False  # Whether "executing" state has been persisted
        self.last_emitted_artifact_marker: str | None = None
        self.last_partial_renderable_unit_count = 0
        self.last_partial_content_signature: str | None = None
        self.current_artifact_stream_status: str | None = None
        # Track markdown code context so literal tag references (e.g. `<company_news>`)
        # are not interpreted as executable XML tags.
        self.in_fenced_code_block = False
        self.in_inline_code_span = False

    async def process_chunk(self, chunk: str) -> str:
        """Process a streaming chunk from the LLM.

        Returns:
            Processed chunk to emit to frontend. May return empty string
            while buffering tag content.
        """
        self.buffer += chunk

        if self.in_tag:
            return await self._process_tag_buffer()
        else:
            return await self._process_normal_buffer()

    async def _expand_cache_refs(self) -> None:
        """Expand self-closing tags with ref="cr_..." into inline data.

        Looks up the cache_id in ResultCache (backed by PostgreSQL) and
        replaces the tag with data inlined so the frontend receives a
        normal artifact/UI component.

        ``<table ref="cr_abc" />``       → ``<table data='[...]' />``
        ``<meetings ref="cr_abc" />``    → ``<meetings>[...]</meetings>``
        ``<calendar ref="cr_abc" />``    → ``<calendar>[...]</calendar>``
        """
        from framework.tools.result_cache import get_result_cache

        cache = get_result_cache()

        matches = list(CACHE_REF_TAG_PATTERN.finditer(self.buffer))
        if not matches:
            return

        # Collect cache lookups to run in parallel
        fetch_tasks: list[tuple[int, str, str, re.Match, asyncio.Task]] = []
        for i, match in enumerate(matches):
            if self._is_position_inside_markdown_code(match.start()):
                continue
            tag_name = match.group(1)
            cache_id = match.group(3)
            if tag_name == "table":
                task = asyncio.create_task(cache.get_items(self.conversation_id, cache_id))
            else:
                task = asyncio.create_task(cache.get(self.conversation_id, cache_id))
            fetch_tasks.append((i, tag_name, cache_id, match, task))

        # Await all DB lookups concurrently
        if fetch_tasks:
            await asyncio.gather(*(t[-1] for t in fetch_tasks), return_exceptions=True)

        fetched: dict[int, Any] = {}
        for i, _tag_name, cache_id, _match, task in fetch_tasks:
            exc = task.exception() if task.done() else None
            if exc is not None:
                logger.warning("Cache lookup failed for %s: %s", cache_id, exc)
                fetched[i] = None  # treat as expired
            else:
                fetched[i] = task.result()

        # Build output
        parts: list[str] = []
        last_end = 0

        for i, match in enumerate(matches):
            parts.append(self.buffer[last_end : match.start()])

            if i not in fetched:
                parts.append(match.group(0))
            else:
                tag_name = match.group(1)
                cache_id = match.group(3)
                data = fetched[i]

                other_attrs = f"{match.group(2)} {match.group(4)}".strip()
                attr_str = f" {other_attrs}" if other_attrs else ""

                if data is None:
                    logger.warning(
                        "Cache ref %s expired or missing for conversation %s",
                        cache_id,
                        self.conversation_id,
                    )
                    parts.append(_EXPIRED_CACHE_MSG.format(cache_id=cache_id))
                elif tag_name == "table":
                    data_json = json.dumps(data, default=str)
                    parts.append(f"<table{attr_str} data='{data_json.replace(chr(39), '&#39;')}' />")
                else:
                    data_json = json.dumps(data, default=str)
                    parts.append(f"<{tag_name}{attr_str}>{data_json}</{tag_name}>")

            last_end = match.end()

        parts.append(self.buffer[last_end:])
        self.buffer = "".join(parts)

    async def _process_normal_buffer(self) -> str:
        """Process buffer when not inside a tag.

        Handles:
        1. Cache ref expansion (resolve ref="cr_..." to inline data)
        2. Self-closing tags (emit complete tag immediately)
        3. Opening tags (start buffering until closing tag)
        4. Partial tags at buffer end (keep buffering)
        """
        if self.expand_cache_refs:
            await self._expand_cache_refs()

        # First, check for complete self-closing tags and emit them
        # Process all self-closing tags in sequence
        while True:
            self_close_match = self._find_first_match_outside_markdown_code(SELF_CLOSING_PATTERN)
            if not self_close_match:
                break

            # Emit everything before the self-closing tag, then the tag itself
            before = self.buffer[: self_close_match.start()]
            tag = self_close_match.group(0)
            after = self.buffer[self_close_match.end() :]

            # Update buffer to remaining content and continue processing
            self.buffer = after
            self._advance_markdown_code_context(before + tag)

            # Emit: content before + complete tag + recursively process remaining
            remaining = await self._process_normal_buffer()
            return before + tag + remaining

        # Check if we have an opening tag for content-bearing tags
        match = self._find_first_match_outside_markdown_code(TAG_OPEN_PATTERN)

        if match:
            tag_type = match.group(1)

            # Skip if this is a self-closing tag type but not self-closed
            # (we already handled self-closing above, so this is <table ...> not <table .../>)
            # These need to wait for </table> closing tag

            # Found an opening tag - start buffering
            self.tag_type = tag_type
            self.tag_start = match.group(0)
            self.in_tag = True

            # Emit everything before the tag
            output = self.buffer[: match.start()]
            self.buffer = self.buffer[match.start() :]
            self._advance_markdown_code_context(output)

            # Streaming artifact tags become visible immediately with an in-progress marker.
            if self.tag_type in ARTIFACT_TYPES:
                output += await self._emit_streaming_artifact_marker_if_needed(self.tag_start)

            # Continue processing to check if closing tag is already in buffer
            # This handles the case where entire tag is in one chunk
            tag_output = await self._process_tag_buffer()
            return output + tag_output

        # Check for partial tag at end (could be start of a buffered tag)
        partial_match = PARTIAL_TAG_PATTERN.search(self.buffer)
        if partial_match:
            partial_tag = partial_match.group(0)
            if self._should_buffer_partial_tag(partial_tag) and not self._is_position_inside_markdown_code(
                partial_match.start()
            ):
                # Keep possible buffered-tag prefix in buffer, emit the rest.
                output = self.buffer[: partial_match.start()]
                self.buffer = self.buffer[partial_match.start() :]
                self._advance_markdown_code_context(output)
                return output

        # No tag-related content, emit everything
        output = self.buffer
        self.buffer = ""
        self._advance_markdown_code_context(output)
        return output

    def _advance_markdown_code_context(self, text: str) -> None:
        """Advance markdown code-span state for emitted text."""
        if not text:
            return

        idx = 0
        text_len = len(text)
        while idx < text_len:
            if text[idx] != "`":
                idx += 1
                continue

            run_len = 1
            while idx + run_len < text_len and text[idx + run_len] == "`":
                run_len += 1

            if run_len >= 3 and not self.in_inline_code_span:
                self.in_fenced_code_block = not self.in_fenced_code_block
            elif not self.in_fenced_code_block:
                # Covers single and multi-backtick inline code spans.
                self.in_inline_code_span = not self.in_inline_code_span

            idx += run_len

    def _is_position_inside_markdown_code(self, position: int) -> bool:
        """
        Return True when the given buffer position is inside markdown code context.

        Uses current stream-level markdown state plus a prefix scan for this buffer.
        """
        if position <= 0:
            return self.in_fenced_code_block or self.in_inline_code_span

        fenced = self.in_fenced_code_block
        inline = self.in_inline_code_span
        prefix = self.buffer[:position]

        idx = 0
        prefix_len = len(prefix)
        while idx < prefix_len:
            if prefix[idx] != "`":
                idx += 1
                continue

            run_len = 1
            while idx + run_len < prefix_len and prefix[idx + run_len] == "`":
                run_len += 1

            if run_len >= 3 and not inline:
                fenced = not fenced
            elif not fenced:
                inline = not inline

            idx += run_len

        return fenced or inline

    def _find_first_match_outside_markdown_code(self, pattern: re.Pattern) -> re.Match | None:
        """Find first regex match that is not inside markdown inline/fenced code."""
        for match in pattern.finditer(self.buffer):
            if not self._is_position_inside_markdown_code(match.start()):
                return match
        return None

    def _should_buffer_partial_tag(self, partial_tag: str) -> bool:
        if partial_tag == "<":
            # A bare "<" could still be the start of any buffered tag.
            return True
        if not partial_tag.startswith("<"):
            return False
        partial_body = partial_tag[1:].lstrip()
        if not partial_body or partial_body.startswith("/"):
            return False
        name_match = re.match(r"[a-z_][a-z0-9_]*", partial_body)
        if not name_match:
            return False
        partial_name = name_match.group(0)
        return any(tag.startswith(partial_name) for tag in BUFFERED_TAGS)

    async def _process_tag_buffer(self) -> str:
        """Process buffer when inside a tag, waiting for closing tag.

        Includes safeguards for malformed XML that never closes.
        """
        buffer_size = len(self.buffer)

        # Safeguard: Warn if buffer is getting large
        if buffer_size > BUFFER_WARNING_SIZE:
            logger.warning(
                f"Tag buffer for <{self.tag_type}> is large: {buffer_size} bytes. "
                f"Possible unclosed tag or very large content."
            )

        # Safeguard: Flush if buffer exceeds max size (malformed XML protection)
        if buffer_size > MAX_BUFFER_SIZE:
            logger.error(
                f"Tag buffer for <{self.tag_type}> exceeded max size ({MAX_BUFFER_SIZE} bytes). "
                f"Flushing incomplete tag as raw content."
            )
            await self._mark_incomplete_streaming_artifact_as_error("buffer_overflow")
            output = self.buffer
            self.buffer = ""
            self._advance_markdown_code_context(output)
            self._reset_current_tag_state()
            return output

        # Look for closing tag
        closing_tag = f"</{self.tag_type}>"
        closing_idx = self.buffer.find(closing_tag)
        if closing_idx == -1:
            progress_marker = await self._emit_streaming_progress_marker_if_needed()
            if progress_marker:
                return progress_marker

        if closing_idx != -1:
            # Found closing tag - extract complete tag content
            tag_end = closing_idx + len(closing_tag)
            tag_xml = self.buffer[:tag_end]
            remaining = self.buffer[tag_end:]

            # Determine how to handle based on tag type
            if self.tag_type in ARTIFACT_TYPES:
                # Artifact: finalize streaming artifact, or create/update on close.
                try:
                    if self._is_streaming_artifact() and self.active_artifact_id:
                        artifact_ref = await self._finalize_streaming_artifact(tag_xml)
                        output = artifact_ref
                    else:
                        output = await self._create_or_update_artifact(tag_xml)
                except Exception as e:
                    logger.error(f"Failed to create artifact: {e}")
                    # On error, emit the raw XML
                    output = tag_xml
            else:
                # UI Component: Emit complete XML directly (no DB storage)
                # Frontend will parse and render the component
                output = tag_xml

            # Reset state
            self.buffer = remaining
            self._advance_markdown_code_context(output)
            self._reset_current_tag_state()

            # Return output + any remaining content processed
            return output + await self._process_normal_buffer()

        # Still waiting for closing tag - keep buffering
        return ""

    def _enrich_email_attachments(self, content: dict[str, Any]) -> dict[str, Any]:
        """Enrich draft_email attachments with file metadata from conversation.

        Converts attachment strings to objects with name, size, and type.
        """
        attachments = content.get("attachments")
        if not attachments:
            return content

        # Handle comma-separated string format
        if isinstance(attachments, str):
            attachments = [a.strip() for a in attachments.split(",") if a.strip()]

        if not isinstance(attachments, list):
            return content

        # Look up conversation attachments to get file metadata
        conv_attachments = search_attachment_files(
            conversation_id=self.conversation_id,
            limit=100,
        )
        # Create lookup by filename for size and type
        metadata_lookup = {
            att["original_name"]: {
                "file_id": att.get("file_id"),
                "size": att.get("file_size", 0),
                "type": att.get("file_type", ""),
            }
            for att in conv_attachments
        }

        # Enrich attachments with metadata
        enriched = []
        for att in attachments:
            if isinstance(att, str):
                # Convert string to object with metadata lookup
                meta = metadata_lookup.get(att, {})
                enriched.append(
                    {
                        "file_id": meta.get("file_id"),
                        "name": att,
                        "size": meta.get("size", 0),
                        "type": meta.get("type", ""),
                    }
                )
            elif isinstance(att, dict):
                # Already an object, ensure it has size and type
                if "name" in att:
                    meta = metadata_lookup.get(att["name"], {})
                    if "file_id" not in att:
                        att["file_id"] = meta.get("file_id")
                    if "size" not in att:
                        att["size"] = meta.get("size", 0)
                    if "type" not in att:
                        att["type"] = meta.get("type", "")
                enriched.append(att)
            else:
                enriched.append(att)

        content["attachments"] = enriched
        return content

    def _normalize_stream_status(self, stream_status: str) -> str:
        normalized = stream_status.strip().lower()
        if normalized not in VALID_STREAM_STATUSES:
            raise ValueError(
                f"Invalid stream status '{stream_status}'. Expected one of {sorted(VALID_STREAM_STATUSES)}"
            )
        return normalized

    def _assert_stream_status_transition(self, next_status: str) -> str:
        normalized_next = self._normalize_stream_status(next_status)
        current_status = self.current_artifact_stream_status
        allowed_next_statuses = ALLOWED_STREAM_STATUS_TRANSITIONS.get(current_status, set())
        if normalized_next not in allowed_next_statuses:
            artifact_label = self.tag_type or "unknown"
            artifact_id = self.active_artifact_id or "unknown"
            raise ValueError(
                f"Invalid stream_status transition for {artifact_label}:{artifact_id}: "
                f"{current_status or 'unset'} -> {normalized_next}. "
                f"Allowed: {sorted(allowed_next_statuses)}"
            )
        self.current_artifact_stream_status = normalized_next
        return normalized_next

    def _is_non_empty_value(self, value: Any) -> bool:
        if value is None:
            return False
        if isinstance(value, str):
            return bool(value.strip())
        if isinstance(value, dict):
            return any(self._is_non_empty_value(v) for v in value.values())
        if isinstance(value, list):
            return any(self._is_non_empty_value(v) for v in value)
        return True

    def _compute_generic_render_meta(self, content: dict[str, Any]) -> tuple[bool, int, str]:
        if not isinstance(content, dict):
            return (False, 0, "field")

        non_empty_fields = sum(1 for value in content.values() if self._is_non_empty_value(value))
        return (non_empty_fields > 0, non_empty_fields, "field")

    def _compute_artifact_render_meta(
        self,
        artifact_type: str,
        content: dict[str, Any],
    ) -> tuple[bool, int, str]:
        if artifact_type == "draft_plan":
            return compute_plan_render_meta(content)
        return self._compute_generic_render_meta(content)

    def _extract_artifact_inner_content(self, artifact_type: str, artifact_xml: str) -> str:
        opening_end = artifact_xml.find(">")
        if opening_end == -1:
            return ""
        inner_content = artifact_xml[opening_end + 1 :]
        closing_tag = f"</{artifact_type}>"
        closing_idx = inner_content.find(closing_tag)
        if closing_idx != -1:
            inner_content = inner_content[:closing_idx]
        return inner_content

    def _append_partial_field(
        self,
        fields: dict[str, Any],
        key: str,
        value: Any,
    ) -> None:
        if key not in fields:
            fields[key] = value
            return
        existing = fields[key]
        if isinstance(existing, list):
            existing.append(value)
            return
        fields[key] = [existing, value]

    def _parse_partial_xml_fields(self, inner_content: str) -> dict[str, Any]:
        matches = re.finditer(r"<([a-zA-Z_][a-zA-Z0-9_]*)>([\s\S]*?)</\1>", inner_content)
        fields: dict[str, Any] = {}
        for match in matches:
            key = match.group(1)
            raw_value = match.group(2).strip()
            if not raw_value:
                continue
            try:
                parsed_value = json.loads(raw_value)
                self._append_partial_field(fields, key, parsed_value)
                continue
            except Exception:
                pass

            normalized_value = re.sub(r"<[^>]+>", " ", raw_value)
            normalized_value = re.sub(r"\s+", " ", normalized_value).strip()
            if not normalized_value:
                continue
            self._append_partial_field(fields, key, normalized_value)
        return fields

    def _parse_partial_json_object(self, inner_content: str) -> dict[str, Any]:
        trimmed = inner_content.strip()
        if not trimmed.startswith("{"):
            return {}

        candidate_positions: list[tuple[int, bool]] = []
        depth = 0
        in_string = False
        escape_next = False

        for idx, char in enumerate(trimmed):
            if escape_next:
                escape_next = False
                continue
            if char == "\\":
                escape_next = True
                continue
            if char == '"':
                in_string = not in_string
                continue
            if in_string:
                continue

            if char == "{":
                depth += 1
                continue
            if char == "}":
                depth -= 1
                if depth == 0:
                    candidate_positions.append((idx + 1, False))
                continue
            if char == "," and depth == 1:
                candidate_positions.append((idx, True))

        for end_idx, requires_closing_brace in reversed(candidate_positions):
            if end_idx <= 1:
                continue
            candidate = trimmed[:end_idx]
            if requires_closing_brace:
                candidate = candidate.rstrip()
                if candidate.endswith(","):
                    candidate = candidate[:-1]
                candidate = f"{candidate}}}"
            try:
                parsed = json.loads(candidate)
            except Exception:
                continue
            if isinstance(parsed, dict):
                return parsed
        return {}

    def _parse_partial_streaming_artifact_content(
        self,
        artifact_type: str,
        artifact_xml: str,
    ) -> dict[str, Any]:
        if artifact_type == "draft_plan":
            return parse_partial_draft_plan_xml(artifact_xml)

        inner_content = self._extract_artifact_inner_content(artifact_type, artifact_xml)
        if not inner_content.strip():
            return {}

        partial_xml_fields = self._parse_partial_xml_fields(inner_content)
        if partial_xml_fields:
            return partial_xml_fields

        return self._parse_partial_json_object(inner_content)

    def _build_artifact_marker(
        self,
        *,
        artifact_type: str,
        artifact_id: str,
        stream_status: str,
        has_renderable_payload: bool,
        renderable_unit_count: int,
        renderable_unit_type: str,
    ) -> str:
        if not artifact_type or not artifact_id:
            raise ValueError("artifact_type and artifact_id are required for artifact markers")

        normalized_status = self._normalize_stream_status(stream_status)
        if renderable_unit_count < 0:
            raise ValueError(f"renderable_unit_count must be >= 0 for artifact {artifact_type}:{artifact_id}")
        normalized_unit_type = renderable_unit_type.strip().lower()
        if not normalized_unit_type:
            raise ValueError(f"renderable_unit_type is required for artifact {artifact_type}:{artifact_id}")

        return (
            f"[artifact:{artifact_type}:{artifact_id}:{normalized_status}:"
            f"{str(has_renderable_payload).lower()}:{renderable_unit_count}:{normalized_unit_type}]"
        )

    def _emit_artifact_marker_if_changed(
        self,
        *,
        artifact_type: str,
        artifact_id: str,
        stream_status: str,
        has_renderable_payload: bool,
        renderable_unit_count: int,
        renderable_unit_type: str,
    ) -> str:
        marker = self._build_artifact_marker(
            artifact_type=artifact_type,
            artifact_id=artifact_id,
            stream_status=stream_status,
            has_renderable_payload=has_renderable_payload,
            renderable_unit_count=renderable_unit_count,
            renderable_unit_type=renderable_unit_type,
        )
        if marker == self.last_emitted_artifact_marker:
            return ""
        self.last_emitted_artifact_marker = marker
        return marker

    async def _emit_streaming_progress_marker_if_needed(self) -> str:
        if not self._is_streaming_artifact() or not self.active_artifact_id or not self.tag_start:
            return ""

        if len(self.buffer) <= len(self.tag_start):
            return ""

        artifact_type = self.tag_type
        if not artifact_type:
            return ""
        if f"</{artifact_type}>" in self.buffer:
            return ""

        if not self.artifact_execution_marked:
            try:
                self._assert_stream_status_transition("executing")
                await ArtifactService.update_artifact_state(
                    artifact_id=self.active_artifact_id,
                    state={"stream_status": "executing"},
                )
                self.artifact_execution_marked = True
            except ValueError:
                raise
            except Exception as e:
                logger.warning(f"Failed to mark streaming artifact as executing: {e}")
        partial_content = self._parse_partial_streaming_artifact_content(
            artifact_type,
            self.buffer,
        )
        has_renderable_payload, renderable_unit_count, renderable_unit_type = self._compute_artifact_render_meta(
            artifact_type, partial_content
        )
        if not has_renderable_payload:
            return ""

        if renderable_unit_count < self.last_partial_renderable_unit_count:
            return ""

        partial_content_signature = json.dumps(
            partial_content,
            sort_keys=True,
            ensure_ascii=False,
        )
        if (
            renderable_unit_count == self.last_partial_renderable_unit_count
            and partial_content_signature == self.last_partial_content_signature
        ):
            return ""

        try:
            artifact = await ArtifactService.update_artifact_content(
                artifact_id=self.active_artifact_id,
                content=partial_content,
                updated_by_part_id=self.message_id,
            )
            if not artifact:
                return ""

            self.last_partial_renderable_unit_count = renderable_unit_count
            self.last_partial_content_signature = partial_content_signature
            marker = self._emit_artifact_marker_if_changed(
                artifact_type=artifact_type,
                artifact_id=artifact.artifact_id,
                stream_status="executing",
                has_renderable_payload=has_renderable_payload,
                renderable_unit_count=renderable_unit_count,
                renderable_unit_type=renderable_unit_type,
            )
            return marker
        except Exception as e:
            logger.warning(f"Failed to persist partial {artifact_type} payload: {e}")
            return ""

    def _is_streaming_artifact(self) -> bool:
        return bool(self.tag_type and self.tag_type in STREAMING_ARTIFACT_TYPES)

    async def _mark_incomplete_streaming_artifact_as_error(self, reason: str) -> None:
        if not self._is_streaming_artifact() or not self.active_artifact_id:
            return

        artifact_id = self.active_artifact_id
        artifact_type = self.tag_type or "unknown"
        try:
            self._assert_stream_status_transition("error")
        except ValueError as transition_error:
            logger.warning(
                "Skipping incomplete streaming artifact error transition for "
                f"{artifact_type}:{artifact_id} ({reason}): {transition_error}"
            )
            return

        try:
            await ArtifactService.update_artifact_state(
                artifact_id=artifact_id,
                state={"stream_status": "error"},
            )
        except Exception as e:
            logger.warning(
                "Failed to mark incomplete streaming artifact as error for "
                f"{artifact_type}:{artifact_id} ({reason}): {e}"
            )

    def _extract_artifact_id(self, xml_fragment: str) -> str | None:
        id_match = ID_ATTR_PATTERN.search(xml_fragment)
        return id_match.group(1) if id_match else None

    def _reset_current_tag_state(self) -> None:
        self.in_tag = False
        self.tag_type = None
        self.tag_start = None
        self.active_artifact_id = None
        self.artifact_execution_marked = False
        self.last_emitted_artifact_marker = None
        self.last_partial_renderable_unit_count = 0
        self.last_partial_content_signature = None
        self.current_artifact_stream_status = None

    async def _emit_streaming_artifact_marker_if_needed(self, opening_tag: str) -> str:
        if not self._is_streaming_artifact():
            return ""
        if self.active_artifact_id:
            return ""

        artifact_type = self.tag_type
        if not artifact_type:
            return ""

        artifact = None
        existing_id = self._extract_artifact_id(opening_tag)
        try:
            if existing_id:
                artifact = await ArtifactService.update_artifact_state(
                    artifact_id=existing_id,
                    state={"stream_status": "in_progress"},
                )
                if artifact is None:
                    artifact = await ArtifactService.create_artifact(
                        conversation_id=self.conversation_id,
                        artifact_type=artifact_type,
                        content={},
                        created_by_part_id=self.message_id,
                        artifact_id=existing_id,
                        state={"stream_status": "in_progress"},
                    )
            else:
                artifact = await ArtifactService.create_artifact(
                    conversation_id=self.conversation_id,
                    artifact_type=artifact_type,
                    content={},
                    created_by_part_id=self.message_id,
                    state={"stream_status": "in_progress"},
                )
        except Exception as e:
            logger.warning(f"Failed to initialize streaming artifact: {e}")
            return ""

        self._assert_stream_status_transition("in_progress")
        self.active_artifact_id = artifact.artifact_id
        raw_artifact_content = getattr(artifact, "content", {})
        artifact_content = raw_artifact_content if isinstance(raw_artifact_content, dict) else {}
        has_renderable_payload, renderable_unit_count, renderable_unit_type = self._compute_artifact_render_meta(
            artifact_type, artifact_content
        )
        self.last_partial_renderable_unit_count = renderable_unit_count
        self.last_partial_content_signature = (
            json.dumps(artifact_content, sort_keys=True, ensure_ascii=False) if artifact_content else None
        )
        return self._emit_artifact_marker_if_changed(
            artifact_type=artifact_type,
            artifact_id=artifact.artifact_id,
            stream_status="in_progress",
            has_renderable_payload=has_renderable_payload,
            renderable_unit_count=renderable_unit_count,
            renderable_unit_type=renderable_unit_type,
        )

    async def _write_artifact_context(
        self,
        artifact_type: str,
        artifact_id: str,
        content: dict[str, Any],
        state: dict[str, Any],
    ) -> None:
        """Write a system_context summary part for a successfully persisted artifact.

        For enrichable types, also fires an async task to fetch a richer summary
        from the Core API and upsert the same context part with enriched content.
        """
        spec = ARTIFACTS.get(artifact_type)
        if not spec:
            return
        try:
            summary = spec.summary_fn(content, state)
            if not summary:
                return
            status = derive_status(spec, state)
            await write_artifact_summary_part(
                conversation_id=self.conversation_id,
                artifact_id=artifact_id,
                artifact_type=artifact_type,
                status=status,
                summary=summary,
            )
        except Exception as e:
            logger.warning("Failed to write artifact context for %s:%s: %s", artifact_type, artifact_id, e)

        if artifact_type in ENRICHABLE_ARTIFACT_TYPES:
            asyncio.create_task(
                _enrich_artifact_summary(artifact_id, artifact_type, content, self.conversation_id)
            )

    async def _finalize_streaming_artifact(self, artifact_xml: str) -> str:
        artifact_type = self.tag_type
        if not artifact_type:
            return await self._create_or_update_artifact(artifact_xml, stream_status="complete")

        if artifact_type == "draft_plan":
            content = parse_partial_draft_plan_xml(artifact_xml)
            if not content:
                content = parse_artifact_xml(artifact_type, artifact_xml)
        else:
            content = parse_artifact_xml(artifact_type, artifact_xml)
        if artifact_type == "draft_email":
            content = self._enrich_email_attachments(content)

        artifact_id = self.active_artifact_id
        if artifact_id:
            artifact = await ArtifactService.update_artifact_content(
                artifact_id=artifact_id,
                content=content,
                updated_by_part_id=self.message_id,
            )
            if artifact:
                self._assert_stream_status_transition("complete")
                await ArtifactService.update_artifact_state(
                    artifact_id=artifact.artifact_id,
                    state={"stream_status": "complete"},
                )
                has_renderable_payload, renderable_unit_count, renderable_unit_type = (
                    self._compute_artifact_render_meta(artifact_type, content)
                )
                await self._write_artifact_context(
                    artifact_type, artifact.artifact_id, content, artifact.state or {},
                )
                return self._emit_artifact_marker_if_changed(
                    artifact_type=artifact_type,
                    artifact_id=artifact.artifact_id,
                    stream_status="complete",
                    has_renderable_payload=has_renderable_payload,
                    renderable_unit_count=renderable_unit_count,
                    renderable_unit_type=renderable_unit_type,
                )

        # Fallback to close-time create/update if the streaming artifact id is unavailable.
        return await self._create_or_update_artifact(artifact_xml, stream_status="complete")

    async def _create_or_update_artifact(
        self,
        artifact_xml: str,
        stream_status: str | None = None,
    ) -> str:
        """Parse artifact XML and create or update database record.

        If the XML includes an `id` attribute (e.g., `<draft_email id="art_abc123">`),
        the agent is signaling it wants to update an existing artifact. Otherwise,
        a new artifact is created with a backend-assigned ID.

        Returns:
            The artifact reference marker string
        """
        if not self.tag_type:
            raise ValueError("Artifact tag type is required before create/update")

        stream_status_to_emit = self._normalize_stream_status(stream_status) if stream_status else "complete"
        should_assert_stream_transition = self._is_streaming_artifact() and (
            stream_status is not None or self.current_artifact_stream_status is not None
        )
        if should_assert_stream_transition:
            self._assert_stream_status_transition(stream_status_to_emit)

        # Check if artifact has an id attribute (agent is updating an existing artifact)
        existing_id = self._extract_artifact_id(artifact_xml)

        # Parse the artifact content
        if self.tag_type == "draft_plan":
            content = parse_partial_draft_plan_xml(artifact_xml)
            if not content:
                content = parse_artifact_xml(self.tag_type, artifact_xml)
        else:
            content = parse_artifact_xml(self.tag_type, artifact_xml)

        # Enrich draft_email attachments with file sizes
        if self.tag_type == "draft_email":
            content = self._enrich_email_attachments(content)

        if existing_id:
            # Agent is updating an existing artifact
            artifact = await ArtifactService.update_artifact_content(
                artifact_id=existing_id,
                content=content,
                updated_by_part_id=self.message_id,
            )
            if artifact:
                if stream_status:
                    await ArtifactService.update_artifact_state(
                        artifact_id=artifact.artifact_id,
                        state={"stream_status": stream_status_to_emit},
                    )
                has_renderable_payload, renderable_unit_count, renderable_unit_type = (
                    self._compute_artifact_render_meta(self.tag_type, content)
                )
                await self._write_artifact_context(
                    self.tag_type, artifact.artifact_id, content, artifact.state or {},
                )
                return self._emit_artifact_marker_if_changed(
                    artifact_type=self.tag_type,
                    artifact_id=artifact.artifact_id,
                    stream_status=stream_status_to_emit,
                    has_renderable_payload=has_renderable_payload,
                    renderable_unit_count=renderable_unit_count,
                    renderable_unit_type=renderable_unit_type,
                )
            else:
                logger.warning(f"Artifact {existing_id} not found for update, creating new")

        # Create new artifact
        artifact = await ArtifactService.create_artifact(
            conversation_id=self.conversation_id,
            artifact_type=self.tag_type,
            content=content,
            created_by_part_id=self.message_id,
            state={"stream_status": stream_status_to_emit},
        )

        has_renderable_payload, renderable_unit_count, renderable_unit_type = self._compute_artifact_render_meta(
            self.tag_type, content
        )
        await self._write_artifact_context(
            self.tag_type, artifact.artifact_id, content, artifact.state or {},
        )
        return self._emit_artifact_marker_if_changed(
            artifact_type=self.tag_type,
            artifact_id=artifact.artifact_id,
            stream_status=stream_status_to_emit,
            has_renderable_payload=has_renderable_payload,
            renderable_unit_count=renderable_unit_count,
            renderable_unit_type=renderable_unit_type,
        )

    async def flush(self) -> str:
        """Flush any remaining buffer content.

        Call this at the end of the stream to emit any remaining content.

        Returns:
            Any remaining buffer content
        """
        if self.in_tag:
            # Stream ended with incomplete tag — strip the opening tag to avoid
            # sending malformed XML to the frontend.
            logger.warning(f"Stream ended with incomplete {self.tag_type} tag")
            await self._mark_incomplete_streaming_artifact_as_error("stream_end_with_incomplete_tag")
            # Remove the leading <tag_type ...> so the client gets plain text, not broken XML
            output = re.sub(
                rf"^<{re.escape(self.tag_type)}[^>]*>",
                "",
                self.buffer,
            )
            self.buffer = ""
            self._advance_markdown_code_context(output)
            self._reset_current_tag_state()
            return output

        output = self.buffer
        self.buffer = ""
        self._advance_markdown_code_context(output)
        return output


async def wrap_stream_with_artifact_middleware(
    stream: Any,
    conversation_id: str,
    message_id: str,
) -> Any:
    """Wrap an async generator stream with artifact middleware.

    This is a convenience function to wrap any async generator that yields
    string chunks with artifact processing.

    Args:
        stream: Async generator yielding string chunks
        conversation_id: The conversation ID
        message_id: The assistant message ID

    Yields:
        Processed chunks with artifact references
    """
    middleware = ArtifactMiddleware(conversation_id, message_id)

    async for chunk in stream:
        processed = await middleware.process_chunk(chunk)
        if processed:
            yield processed

    # Flush remaining content
    final = await middleware.flush()
    if final:
        yield final
