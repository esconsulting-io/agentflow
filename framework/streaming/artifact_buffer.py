"""Incremental XML tag scanning and Markdown holdback state for artifact streams."""

import asyncio
import contextlib
import re
from typing import Any

from framework.artifact_authoring import ArtifactAuthoringScope, artifact_authoring_scope
from framework.artifacts.authored_content import AuthoredArtifactContent
from framework.artifacts.child_drafts import child_scope_live_payload
from framework.artifacts.defaults import get_artifact_default
from framework.artifacts.markers import (
    ARTIFACT_MARKER_TAG_CANDIDATE_PATTERN,
    ARTIFACT_MARKER_TAG_NAME,
    scan_markdown_code_state,
)
from framework.artifacts.progress import artifact_result_delta_payload
from framework.citations.egress import CitationInvocation
from framework.database.base import ArtifactData
from framework.dataset_store import PublicCachedSource
from framework.observability.enhanced_logger import get_logger
from framework.streaming.artifact_parsers import (
    SELF_CLOSING_TAGS,
    artifact_vocabulary,
    get_all_buffered_tags,
    get_all_unbuffered_tags,
    get_artifact_types,
    primed_artifact_tenant,
)

logger = get_logger()


UNASSIGNED_ARTIFACT_NOTE = "\n\n*A {label} was left out because it is not enabled for this agent.*\n\n"
# One quote-aware attribute grammar for every tag pattern, the same grammar the SPA's
# chart parser uses: a ``>`` inside a quoted value never ends the tag.
TAG_ATTRIBUTES = r"""(?:"[^"]*"|'[^']*'|[^"'>])*"""
# Attributes after a tag name: absent, or whitespace then the shared grammar.
_TAG_REST = rf"(?:\s{TAG_ATTRIBUTES})?"
# A partial opener at the end of the buffer: complete values, then at most one open quote.
# Unquoted ``<`` cannot belong to an opener still being streamed.
_PARTIAL_TAG_REST = r"""(?:\s(?:"[^"]*"|'[^']*'|[^"'<>])*(?:"[^"]*|'[^']*)?)?"""


def _tag_open_regex(tag_names: set[str] | frozenset[str]) -> re.Pattern:
    return re.compile(r"<(" + "|".join(sorted(re.escape(tag) for tag in tag_names)) + rf"){_TAG_REST}/?>")


# Self-closing tags use a static set (badge, cite) — safe to compile at import.
SELF_CLOSING_PATTERN = re.compile(r"<(" + "|".join(SELF_CLOSING_TAGS) + rf"){_TAG_REST}/>")


# Only primed tenants have distinct vocabularies; None is the code and extension defaults. The vocabulary owner
# drops these whenever a tenant's overlay changes.
def _get_buffered_tags() -> set[str]:
    return artifact_vocabulary.derived("buffered_tags", primed_artifact_tenant(), get_all_buffered_tags)


def _get_tag_open_pattern() -> re.Pattern:
    return artifact_vocabulary.derived(
        "tag_open_pattern", primed_artifact_tenant(), lambda: _tag_open_regex(_get_buffered_tags())
    )


def _unbuffered_opener_pattern() -> re.Pattern:
    tags = get_all_unbuffered_tags()
    return (
        re.compile(r"<(" + "|".join(sorted(re.escape(tag) for tag in tags)) + r")(?![\w-])")
        if tags
        else re.compile(r"(?!)")
    )


# Pattern to detect potential partial opening tags at end of buffer.
# Keeps incomplete starts like "<cite", "<cite type=\"web\"", and "<cal"
# buffered until they can be parsed as complete opening/self-closing tags.
PARTIAL_TAG_PATTERN = re.compile(rf"<[a-z_][a-z0-9_-]*{_PARTIAL_TAG_REST}$|<$")

# Unbuffered UI tags (charts, tables, metric, sparkline) are held from their opener until the
# shared grammar finds the tag's ``>``, so a ref can be validated before anything is shown.
# A view tag that never completes within this bound fails closed instead of wedging the stream.
MAX_UNBUFFERED_TAG_CHARS = 128 * 1024

# Pattern to detect an incomplete opening tag with attributes at end of buffer
# Example: '<cite type="web" id="abc"' (no closing '>' yet)
PARTIAL_OPEN_WITH_ATTRS_PATTERN = re.compile(rf"<([a-z_][a-z0-9_-]*){_PARTIAL_TAG_REST}$")

# Any complete self-closing tag; ``ref`` is read from its parsed attributes.
SELF_CLOSING_TAG_PATTERN = re.compile(rf"<(\w+)({_TAG_REST})/>")
_REF_ATTRIBUTE = re.compile(r"""\s+([A-Za-z_][\w:-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""")


# Inline (non-ref) data sources each view tag accepts; ``metric`` exists only ref-bound.
_INLINE_VIEW_DATA_SOURCES: dict[str, tuple[frozenset[str], ...]] = {
    "line_chart": (frozenset({"rows"}), frozenset({"x", "y"})),
    "bar_chart": (frozenset({"rows"}), frozenset({"x", "y"})),
    "donut_chart": (frozenset({"rows"}), frozenset({"labels", "values"})),
    "scatter_chart": (frozenset({"rows"}),),
    "heatmap_chart": (frozenset({"rows"}),),
    "bubble_chart": (frozenset({"rows"}),),
    "waterfall_chart": (frozenset({"rows"}),),
    "beeswarm_chart": (frozenset({"rows"}),),
    "table": (frozenset({"data"}), frozenset({"rows"})),
    "metric": (),
}


def _tag_attribute_names(view: str, tag: str) -> set[str]:
    return {match.group(1) for match in _REF_ATTRIBUTE.finditer(tag[len(view) + 1 :])}


def _inline_view_data_source_issue(view: str, tag: str) -> str | None:
    """Explain why a complete view tag has no usable data source, or ``None`` when it has one."""
    names = _tag_attribute_names(view, tag)
    if "ref" in names:
        return None
    if any(source <= names for source in _INLINE_VIEW_DATA_SOURCES[view]):
        return None
    accepted = " or ".join("+".join(sorted(source)) for source in _INLINE_VIEW_DATA_SOURCES[view])
    return f"<{view}> has no data source. Bind a cached dataset with ref" + (
        f", or give inline {accepted}." if accepted else "; it has no inline form."
    )


def _without_ref_attribute(attribute_text: str) -> str:
    return "".join(match.group(0) for match in _REF_ATTRIBUTE.finditer(attribute_text) if match.group(1) != "ref")


def _ref_attribute(attribute_text: str) -> str | None:
    """Return a tag's ``ref`` value, reading only quoted attribute values."""
    for match in _REF_ATTRIBUTE.finditer(attribute_text):
        if match.group(1) == "ref":
            return match.group(2) if match.group(2) is not None else match.group(3)
    return None


# Self-closing artifact-ref tag emitted by the LLM to surface an existing
# artifact, e.g. ``<artifact ref="art_abc123def456" />``. The resolver looks
# up the artifact in the DB and splices an ``<artifact-marker .../>`` tag
# into the stream in place of the tag.
ARTIFACT_REF_TAG_NAME = "artifact"
ARTIFACT_REF_TAG_PATTERN = re.compile(r'<artifact ref="(?P<artifact_id>art_[A-Za-z0-9_-]{1,128})" />')
ARTIFACT_REF_TAG_CANDIDATE_PATTERN = re.compile(r"<artifact(?![A-Za-z0-9_-])(?:\"[^\"]*\"|'[^']*'|[^\"'>])*>")
ARTIFACT_MARKER_TAG_START_PATTERN = re.compile(r"</?artifact-marker(?![A-Za-z0-9_-])")


class ArtifactStreamBuffer:
    """Track one stream's tag boundaries, pending text and incremental scan positions."""

    def __init__(
        self,
        conversation_id: str,
        message_id: str,
        *,
        expand_cache_refs: bool = True,
        allowed_artifact_types: set[str] | frozenset[str],
        force_streaming_artifact_types: set[str] | frozenset[str] | None = None,
        authoring_scope: ArtifactAuthoringScope | None = None,
        citation_invocation: CitationInvocation | None = None,
    ):
        """Initialize the middleware.

        Args:
            conversation_id: The conversation ID for artifact creation
            message_id: The assistant message ID that is creating artifacts
            expand_cache_refs: Whether to expand ref="cr_..." tags inline.
                Set to False for sub-agent streams so cache refs pass through
                intact to the parent agent and are only expanded in the
                client-facing stream.
            allowed_artifact_types: Artifact type names this stream is allowed
                to create or surface. Any other known artifact tag fails closed:
                its raw text is removed and replaced with a short note.
            force_streaming_artifact_types: Artifact types this middleware
                instance should stream even when the global artifact catalog does
                not expose them as LLM-authored streaming XML artifacts. This is
                for private tool/sub-agent streams that still want the shared
                artifact lifecycle and live-delta plumbing.
            authoring_scope: The agent execution this stream belongs to. Its artifact
                writes are drafts when the execution is delegated, and its presentations
                publish the drafts of the sub-agents it called.
        """
        self.conversation_id = conversation_id
        self._citation_invocation = citation_invocation
        self.authoring_scope = authoring_scope
        self._authored_content = AuthoredArtifactContent(conversation_id)
        # Validation result for a tag this stream rejected. The owning agent persists it as the
        # conversation message that follows the withdrawn response.
        self.generation_feedback: str | None = None
        # The rejected tag exactly as the model wrote it, quoted to it on the correcting call
        # only. None when the tag never closed, so no extent of its own text exists.
        self.rejected_output: str | None = None
        self.message_id = message_id
        self.expand_cache_refs = expand_cache_refs
        self.allowed_artifact_types = frozenset(allowed_artifact_types)
        # Unassigned artifact types already replaced by a note in this stream.
        self._stripped_artifact_types: set[str] = set()
        self.force_streaming_artifact_types = frozenset(force_streaming_artifact_types or ())
        self._allowed_tag_open_pattern: re.Pattern | None = None
        self.buffer = ""
        self.in_tag = False  # True when buffering inside a tag
        self.tag_type: str | None = None  # The current tag type being buffered
        self.tag_start: str | None = None  # The opening tag string
        self.active_artifact_id: str | None = None  # Existing/new artifact id for streaming artifacts
        self._streamed_artifact_ids: dict[str, None] = {}
        self._artifact_publications: dict[str, ArtifactData] = {}
        self._artifact_public_ids: dict[str, str] = {}
        self.artifact_execution_marked = False  # Whether "executing" state has been persisted
        self.last_emitted_artifact_marker: str | None = None
        self.last_partial_renderable_unit_count = 0
        self.last_partial_content_signature: str | None = None
        self.last_partial_parsed_body_size = 0
        self.last_partial_persisted_body_size = 0
        self.last_partial_persisted_at = 0.0
        self.current_artifact_stream_status: str | None = None
        self._queued_live_stream_payloads: list[dict[str, Any]] = []
        self._artifact_progress_index = -1
        self._partial_artifact_write_task: asyncio.Task[Any] | None = None
        self._pending_partial_artifact_write: tuple[str, str, dict[str, Any]] | None = None
        # Lowest buffer index a closing tag could still start at. While inside a
        # tag the close tag can only appear straddling freshly-appended bytes, so
        # each delta rescans from here instead of from 0 — O(total) total work
        # over the stream instead of O(total^2) per large artifact.
        self._close_scan_start = 0
        # Same incremental-scan idea for normal-buffer partial open tags. Once
        # a chunk ends with a possible buffered opener (for example
        # ``<draft_email title="...``), the expensive full-buffer regex passes
        # can wait until newly appended bytes contain either the closing ``>``
        # or a malformed nested ``<``.
        self._pending_partial_tag_name: str | None = None
        self._partial_tag_scan_start = 0
        # Quote state (``"``/``'``/``None``) at ``_partial_tag_scan_start`` so the
        # delimiter scan resumes from that offset instead of re-walking the whole
        # opener from index 1 each chunk — keeps a long attribute value streamed
        # across many chunks O(total) instead of O(total^2).
        self._partial_tag_quote_state: str | None = None
        # UI component opening tags are safe for the client to see before the
        # body is complete. Track the emitted opening tag so close/flush emits
        # only the remaining text.
        self._emitted_ui_opening_tag_len = 0
        # Track markdown code context so literal tag references like
        # `<company_news>` aren't parsed as executable XML.
        self.in_fenced_code_block = False
        self.in_inline_code_span = False
        self._fenced_code_delimiter_char: str | None = None
        self._fenced_code_delimiter_length = 0
        self._inline_code_delimiter_length = 0
        self._markdown_line_indent: int | None = 0
        # Memoise cache_ref lookups for the stream's lifetime — the same
        # cr_... id can appear repeatedly (across chunks when an earlier
        # match landed in a fence, or within one chunk when the agent
        # emits the same artifact twice). None is a legit value (expired
        # ref); the dict's absence vs presence is the "looked up?" signal.
        self._resolved_cache_refs: dict[tuple[str, str], Any] = {}
        self._public_result_sources: dict[str, PublicCachedSource | None] = {}
        self._public_result_scope: (
            tuple[str | None, str | None, str, str | None, ArtifactAuthoringScope | None] | None
        ) = None
        # Exact ref-bound view tags already validated, so a tag still in the buffer is not re-checked.
        self._validated_view_tags: set[str] = set()
        # Quote-aware scan state for an unbuffered opener held at ``buffer[0]``.
        self._unbuffered_scan_from = 1
        self._unbuffered_quote: str | None = None
        # Same memoisation contract for ``<artifact ref="art_..." />`` tags.
        # ``None`` means the lookup ran and the artifact was not found (LLM
        # hallucinated the id) — distinct from "not yet looked up".
        self._resolved_artifact_refs: dict[str, ArtifactData] = {}

    def _known_artifact_types(self) -> set[str]:
        return get_artifact_types() | set(self.force_streaming_artifact_types)

    def _artifact_type_is_allowed(self, artifact_type: str | None) -> bool:
        if not artifact_type:
            return False
        return artifact_type in self.force_streaming_artifact_types or artifact_type in self.allowed_artifact_types

    def _can_handle_artifact_type(self, artifact_type: str | None) -> bool:
        return bool(
            artifact_type
            and artifact_type in self._known_artifact_types()
            and self._artifact_type_is_allowed(artifact_type)
        )

    def _buffered_tags(self) -> set[str]:
        # Unassigned artifact tags are buffered too, so they can be removed instead of streaming as text.
        return set(_get_buffered_tags()) | set(self.force_streaming_artifact_types)

    def _tag_open_pattern(self) -> re.Pattern | None:
        if not self.force_streaming_artifact_types:
            return _get_tag_open_pattern()
        if self._allowed_tag_open_pattern is None:
            buffered_tags = self._buffered_tags()
            if not buffered_tags:
                return None
            self._allowed_tag_open_pattern = _tag_open_regex(buffered_tags)
        return self._allowed_tag_open_pattern

    def _strip_unassigned_artifact(self, artifact_type: str, *, event: str) -> str:
        """Fail closed on a known artifact type this run may not emit.

        The caller drops the tag's raw text and emits the returned note in its
        place, so neither the user nor the saved response ever sees the tag.
        This is the single seam for unassigned tags.
        """
        logger.warning(
            f"Artifact type {artifact_type!r} is not assigned to this agent for this run; removing the tag",
            event=event,
            data={
                "artifact_type": artifact_type,
                "conversation_id": self.conversation_id,
                "message_id": self.message_id,
            },
        )
        if artifact_type in self._stripped_artifact_types:
            return ""
        self._stripped_artifact_types.add(artifact_type)
        return UNASSIGNED_ARTIFACT_NOTE.format(label=artifact_type.replace("_", " "))

    def drain_live_stream_payloads(self) -> list[dict[str, Any]]:
        """Return and clear live stream payloads produced while processing chunks.

        A delegated execution's artifacts are drafts, so its frames leave as draft placeholders.
        """
        payloads = self._queued_live_stream_payloads
        self._queued_live_stream_payloads = []
        with self._authoring():
            return [child_scope_live_payload(payload) for payload in payloads]

    def _artifact_streams_result(self, artifact_type: str | None = None) -> bool:
        resolved_type = artifact_type or self.tag_type
        artifact_default = get_artifact_default(resolved_type) if resolved_type else None
        return bool(artifact_default is None or artifact_default.stream_result)

    def _queue_artifact_result_delta(
        self,
        artifact: ArtifactData | Any = None,
        *,
        content: dict[str, Any],
        state: dict[str, Any] | None = None,
        artifact_id: str | None = None,
        artifact_type: str | None = None,
    ) -> None:
        artifact_id = artifact_id or getattr(artifact, "id", None)
        artifact_type = artifact_type or getattr(artifact, "artifact_type", None) or self.tag_type
        if not artifact_id or not artifact_type:
            return

        payload = artifact_result_delta_payload(
            artifact=artifact,
            artifact_id=self._artifact_public_ids.get(artifact_id, artifact_id),
            artifact_type=artifact_type,
            content=content,
            state=state,
            conversation_id=self.conversation_id,
        )
        self._queued_live_stream_payloads.append(payload)

    def _authoring(self) -> contextlib.AbstractContextManager[None]:
        if self.authoring_scope is None:
            return contextlib.nullcontext()
        return artifact_authoring_scope(self.authoring_scope)

    def _hold_from(self, start: int, pending_name: str | None) -> str:
        """Keep the buffer from ``start`` as a pending partial tag and return the text before it."""
        output = self.buffer[:start]
        self.buffer = self.buffer[start:]
        self._remember_pending_partial_tag_scan(pending_name)
        self._advance_markdown_code_context(output)
        return output

    def _emit_before_partial_tail(self) -> str | None:
        """Emit text before a partial tag or markdown control at the buffer end, or None if there is none."""
        # Check for partial tag at end (could be start of a buffered tag).
        # Handles cases where attributes are still streaming and '>' has
        # not arrived yet, holding fragments like '<cite type="web" id="...'
        # back from the client until the tag is complete.
        partial_marker = self._find_partial_artifact_marker()
        if partial_marker:
            marker_start, pending_name = partial_marker
            return self._hold_from(marker_start, pending_name)

        partial_open_with_attrs_match = PARTIAL_OPEN_WITH_ATTRS_PATTERN.search(self.buffer)
        if partial_open_with_attrs_match:
            partial_tag_type = partial_open_with_attrs_match.group(1)
            if (
                partial_tag_type in self._partial_tag_candidates()
                or partial_tag_type in {ARTIFACT_REF_TAG_NAME, ARTIFACT_MARKER_TAG_NAME}
            ) and (
                partial_tag_type == ARTIFACT_MARKER_TAG_NAME
                or not self._is_position_inside_markdown_code(partial_open_with_attrs_match.start())
            ):
                return self._hold_from(partial_open_with_attrs_match.start(), partial_tag_type)

        partial_match = PARTIAL_TAG_PATTERN.search(self.buffer)
        if partial_match:
            partial_tag = partial_match.group(0)
            partial_name = self._partial_tag_name(partial_tag)
            if self._should_buffer_partial_tag(partial_tag) and (
                partial_name == ARTIFACT_MARKER_TAG_NAME
                or not self._is_position_inside_markdown_code(partial_match.start())
            ):
                # Keep possible buffered-tag prefix in buffer, emit the rest.
                return self._hold_from(partial_match.start(), partial_name)

        trailing_control_start = self._trailing_markdown_control_start()
        if trailing_control_start is not None:
            output = self.buffer[:trailing_control_start]
            self.buffer = self.buffer[trailing_control_start:]
            self._advance_markdown_code_context(output)
            return output
        return None

    def _find_first_cache_ref_tag(self) -> re.Match | None:
        for match in SELF_CLOSING_TAG_PATTERN.finditer(self.buffer):
            if (_ref_attribute(match.group(2)) or "").startswith("cr_") and not self._is_position_inside_markdown_code(
                match.start()
            ):
                return match
        return None

    def _unbuffered_tag_end(self) -> int:
        """Index of the ``>`` closing the unbuffered opener at ``buffer[0]``, or -1 while it is open.

        Applies the shared quote-aware grammar incrementally: the scan resumes
        where the previous delta stopped, so a long tag costs O(length) overall.
        """
        quote = self._unbuffered_quote
        index = self._unbuffered_scan_from
        buffer = self.buffer
        while index < len(buffer):
            char = buffer[index]
            if quote is not None:
                if char == quote:
                    quote = None
            elif char in ('"', "'"):
                quote = char
            elif char == ">":
                self._reset_unbuffered_scan()
                return index
            index += 1
        self._unbuffered_scan_from = index
        self._unbuffered_quote = quote
        return -1

    def _reset_unbuffered_scan(self) -> None:
        self._unbuffered_scan_from = 1
        self._unbuffered_quote = None

    def _held_unbuffered_opener(self) -> re.Match | None:
        if self._is_position_inside_markdown_code(0):
            return None
        return _unbuffered_opener_pattern().match(self.buffer)

    def _advance_markdown_code_context(self, text: str) -> None:
        """Advance the instance's markdown code-span state over emitted text."""
        if not text:
            return
        (
            self._fenced_code_delimiter_char,
            self._fenced_code_delimiter_length,
            self._inline_code_delimiter_length,
            self._markdown_line_indent,
        ) = scan_markdown_code_state(
            text,
            self._fenced_code_delimiter_char,
            self._fenced_code_delimiter_length,
            self._inline_code_delimiter_length,
            self._markdown_line_indent,
        )
        self.in_fenced_code_block = self._fenced_code_delimiter_char is not None
        self.in_inline_code_span = self._inline_code_delimiter_length > 0

    def _is_position_inside_markdown_code(self, position: int) -> bool:
        """Return True when the given buffer position is inside markdown code context."""
        if position <= 0:
            return self.in_fenced_code_block or self.in_inline_code_span
        fence_char, _, inline, _ = scan_markdown_code_state(
            self.buffer[:position],
            self._fenced_code_delimiter_char,
            self._fenced_code_delimiter_length,
            self._inline_code_delimiter_length,
            self._markdown_line_indent,
        )
        return fence_char is not None or inline > 0

    def _find_first_match_outside_markdown_code(self, pattern: re.Pattern) -> re.Match | None:
        """Find first regex match not inside markdown inline/fenced code.

        Uses incremental scanning: each buffer character is visited at most once
        across all candidate matches, making this O(n) instead of O(n*m).
        """
        fence_char = self._fenced_code_delimiter_char
        fence_length = self._fenced_code_delimiter_length
        inline = self._inline_code_delimiter_length
        line_indent = self._markdown_line_indent
        last_scanned = 0

        for match in pattern.finditer(self.buffer):
            pos = match.start()
            if pos > last_scanned:
                fence_char, fence_length, inline, line_indent = scan_markdown_code_state(
                    self.buffer[last_scanned:pos],
                    fence_char,
                    fence_length,
                    inline,
                    line_indent,
                )
                last_scanned = pos
            if fence_char is None and inline == 0:
                return match
        return None

    def _find_partial_artifact_marker(self) -> tuple[int, str | None] | None:
        """Find an unfinished model-authored marker while passing server markers through."""
        for match in ARTIFACT_MARKER_TAG_START_PATTERN.finditer(self.buffer):
            start = match.start()
            if self._is_position_inside_markdown_code(start):
                continue
            if ARTIFACT_MARKER_TAG_CANDIDATE_PATTERN.match(self.buffer, start) is None:
                pending_name = None if match.group(0).startswith("</") else ARTIFACT_MARKER_TAG_NAME
                return start, pending_name

        start = self.buffer.rfind("<")
        if start == -1 or self._is_position_inside_markdown_code(start):
            return None
        fragment = self.buffer[start:]
        prefixes = (f"<{ARTIFACT_MARKER_TAG_NAME}", f"</{ARTIFACT_MARKER_TAG_NAME}")
        if any(prefix.startswith(fragment) for prefix in prefixes):
            return start, None
        return None

    def _trailing_markdown_control_start(self) -> int | None:
        """Hold trailing escapes/delimiters so chunk splits cannot change code state."""
        if not self.buffer:
            return None
        if self.buffer[-1] in {" ", "\t", "\r"}:
            fence = re.search(r"(?:^|\n) {0,3}(`{3,}|~{3,})[ \t\r]*\Z", self.buffer)
            if fence is not None:
                return fence.start(1)
        if self.buffer[-1] not in {"\\", "`", "~"}:
            return None
        control = self.buffer[-1]
        start = len(self.buffer) - 1
        while start > 0 and self.buffer[start - 1] == control:
            start -= 1
        if control in {"`", "~"}:
            while start > 0 and self.buffer[start - 1] == "\\":
                start -= 1
        return start

    @staticmethod
    def _partial_tag_name(partial_tag: str) -> str | None:
        if partial_tag == "<":
            return None
        if not partial_tag.startswith("<"):
            return None
        partial_body = partial_tag[1:].lstrip()
        if not partial_body:
            return None
        name_match = re.match(r"[a-z_][a-z0-9_-]*", partial_body)
        if not name_match:
            return None
        return name_match.group(0)

    def _should_buffer_partial_tag(self, partial_tag: str) -> bool:
        return self._partial_opener_text_is_viable(partial_tag)

    def _partial_tag_candidates(self) -> set[str]:
        return self._buffered_tags() | self._known_artifact_types() | {ARTIFACT_REF_TAG_NAME, ARTIFACT_MARKER_TAG_NAME}

    def _partial_opener_text_is_viable(self, text: str) -> bool:
        """Return True only while ``text`` can still become a buffered tag.

        A prefix like ``<b`` is viable because ``badge`` starts with ``b``.
        Once the model emits ``<b `` the tag name has ended, so it can no
        longer become ``<badge ...>`` and should be released as prose.
        An unbuffered UI tag is viable only while it can still become a
        ``ref="cr_…"`` cache-ref tag, so ``<table data=`` keeps streaming.
        Its name prefix counts too: tokenizers split ``<line_chart`` into
        ``<`` ``line`` ``_chart``, so ``<line`` must wait for the next delta.
        """
        if not text.startswith("<"):
            return False
        if text == "<":
            return True

        body = text[1:]
        if not body:
            return False

        name_match = re.match(r"[a-z_][a-z0-9_-]*", body)
        if not name_match:
            return False

        tag_name = name_match.group(0)
        candidates = self._partial_tag_candidates()
        unbuffered_tags = get_all_unbuffered_tags()
        rest = body[name_match.end() :]
        if tag_name in unbuffered_tags:
            # The unbuffered-opener hold owns these; it fails closed for view tags.
            return len(text) <= MAX_UNBUFFERED_TAG_CHARS
        if name_match.end() == len(body):
            return any(candidate.startswith(tag_name) for candidate in candidates | unbuffered_tags)

        terminator = rest[0]
        if tag_name not in candidates:
            return False
        return terminator.isspace() or terminator == ">"

    def _partial_opener_is_still_viable(self) -> bool:
        return self._partial_opener_text_is_viable(self.buffer)

    def _partial_opener_is_unbuffered_tag(self, text: str) -> bool:
        """Return True when ``text`` is held only because it may become an unbuffered cache-ref tag."""
        name_match = re.match(r"<([a-z_][a-z0-9_-]*)", text)
        if name_match is None:
            return False
        tag_name = name_match.group(1)
        if tag_name in get_all_unbuffered_tags():
            return True
        return name_match.end() == len(text) and not any(
            candidate.startswith(tag_name) for candidate in self._partial_tag_candidates()
        )

    def _remember_pending_partial_tag_scan(self, tag_name: str | None) -> None:
        self._pending_partial_tag_name = tag_name
        # ``output`` before the opener was just sliced off the buffer, so the
        # opener starts at index 0. Scanning begins at index 1 (past the leading
        # ``<``) with no quote open; the first delimiter scan walks the existing
        # opener once and then advances the resume offset for later chunks.
        self._partial_tag_scan_start = 1 if tag_name else 0
        self._partial_tag_quote_state = None

    def _clear_pending_partial_tag_scan(self) -> None:
        self._pending_partial_tag_name = None
        self._partial_tag_scan_start = 0
        self._partial_tag_quote_state = None

    def _pending_partial_tag_is_waiting(self) -> bool:
        tag_name = self._pending_partial_tag_name
        if not tag_name:
            return False
        if not self.buffer.startswith(f"<{tag_name}"):
            self._clear_pending_partial_tag_scan()
            return False
        if not self._partial_opener_is_still_viable():
            self._clear_pending_partial_tag_scan()
            return False
        if tag_name not in self._partial_tag_candidates():
            completed_name = self._partial_tag_name(self.buffer)
            if completed_name in self._partial_tag_candidates():
                self._pending_partial_tag_name = completed_name

        # A ``<`` or ``>`` inside an attribute value (for example
        # ``title="a<b"``) is data, not tag structure, so the opener must stay
        # held back rather than being treated as a closed tag or a malformed
        # nested ``<`` and leaked as visible text. The scan resumes from
        # ``_partial_tag_scan_start`` with the quote state persisted at that
        # offset, so a quote opened before it is still honored without
        # re-walking the whole opener each chunk.
        start = min(max(1, self._partial_tag_scan_start), len(self.buffer))
        close_idx, nested_open_idx = self._find_tag_delimiters(start)
        if nested_open_idx != -1 and (close_idx == -1 or nested_open_idx < close_idx):
            self._clear_pending_partial_tag_scan()
            return False
        if close_idx == -1:
            self._partial_tag_scan_start = len(self.buffer)
            return True

        self._clear_pending_partial_tag_scan()
        return False

    def _find_tag_delimiters(self, start: int) -> tuple[int, int]:
        """Find the first ``>`` and first ``<`` in the buffered opener at or after
        ``start``, skipping any that fall inside an unterminated attribute-value
        quote. Returns ``(close_idx, nested_open_idx)``, each ``-1`` if absent.

        The walk begins at ``start`` from the quote state persisted at that
        offset (``_partial_tag_quote_state``) rather than re-tracking quote state
        from index 1, and persists the quote state at ``len(buffer)`` on exit so
        the next chunk resumes from there — O(total) over the stream instead of
        O(total^2) for an attribute value streamed across many chunks.

        Backslash-escaped quotes inside an attribute value are not handled: a
        ``\\"`` toggles quote state here as if the value had closed. This fails
        safe — at worst the opener is held back and dropped at flush rather than
        leaked — and XML attribute values use entity escaping (``&quot;``), not
        backslash escapes, so a real artifact opener never hits this case.
        """
        in_quote = self._partial_tag_quote_state
        close_idx = -1
        nested_open_idx = -1
        for idx in range(start, len(self.buffer)):
            char = self.buffer[idx]
            if in_quote is not None:
                if char == in_quote:
                    in_quote = None
                continue
            if char in ('"', "'"):
                in_quote = char
                continue
            if char == ">" and close_idx == -1:
                close_idx = idx
            elif char == "<" and nested_open_idx == -1:
                nested_open_idx = idx
            if close_idx != -1 and nested_open_idx != -1:
                break
        # When the opener stays pending no delimiter was found, so the loop ran
        # to ``len(buffer)`` and ``in_quote`` is exactly the quote state there;
        # the caller advances ``_partial_tag_scan_start`` to match. The clear()
        # paths reset this, so a stale value from an early break is never read.
        self._partial_tag_quote_state = in_quote
        return close_idx, nested_open_idx

    def _buffer_is_partial_tag_holdback(self) -> bool:
        if not self.buffer:
            return False
        if self._find_partial_artifact_marker() is not None:
            return True
        if self._pending_partial_tag_is_waiting():
            return True
        partial_match = PARTIAL_TAG_PATTERN.fullmatch(self.buffer)
        return partial_match is not None and self._should_buffer_partial_tag(partial_match.group(0))

    def _find_closing_tag(self, closing_tag: str) -> int:
        """Locate ``closing_tag`` in the buffer without rescanning from 0.

        Matching is case-insensitive: opening tags already match with
        ``re.IGNORECASE``, and models often emit ``</Draft_artifact_renderer>``
        (or similar) which would otherwise leave a completed payload buffered
        forever and then get discarded by non-streaming rescue as ``""``.

        While inside a tag the buffer only grows by appended deltas, so a
        complete closing tag can only first appear straddling the bytes added
        since the last scan. ``_close_scan_start`` is the lowest index a close
        tag could still begin at; everything before it has already been proven
        close-tag-free. On a miss it advances to just before the trailing
        ``len(closing_tag) - 1`` bytes (the only region a future delta could
        complete a split close tag in), keeping total scan work O(total
        buffer) over the stream instead of O(total^2).

        Returns the buffer offset immediately after the close tag, or -1 if absent.
        """
        start = min(self._close_scan_start, len(self.buffer))
        # Case-insensitive search; ASCII tag names keep a fixed matched length.
        pattern = re.compile(re.escape(closing_tag), re.IGNORECASE)
        match = pattern.search(self.buffer, start)
        if match is None:
            self._close_scan_start = max(start, len(self.buffer) - len(closing_tag) + 1)
            return -1
        return match.end()

    def _reset_current_tag_state(self) -> None:
        self.in_tag = False
        self.tag_type = None
        self.tag_start = None
        self.active_artifact_id = None
        self.artifact_execution_marked = False
        self.last_emitted_artifact_marker = None
        self.last_partial_renderable_unit_count = 0
        self.last_partial_content_signature = None
        self.last_partial_parsed_body_size = 0
        self.last_partial_persisted_body_size = 0
        self.last_partial_persisted_at = 0.0
        self.current_artifact_stream_status = None
        self._partial_artifact_write_task = None
        self._pending_partial_artifact_write = None
        self._artifact_progress_index = -1
        self._close_scan_start = 0
        self._emitted_ui_opening_tag_len = 0

    def _unemitted_current_ui_tag_buffer(self, end: int | None = None) -> str:
        return self.buffer[self._emitted_ui_opening_tag_len : end]

    def _current_tag_body_size(self) -> int:
        opening_tag_size = len(self.tag_start) if self.tag_start else 0
        return max(0, len(self.buffer) - opening_tag_size)
