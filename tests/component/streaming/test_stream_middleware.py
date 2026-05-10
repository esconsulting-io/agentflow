#!/usr/bin/env python3
"""
Stream Middleware Tests

Tests for the XML tag buffering middleware that ensures complete tags
are emitted atomically to prevent partial rendering on the frontend.

Tests cover:
1. Artifact tags (draft_email, draft_meeting_invite) - DB-backed
2. UI Component tags (meetings, charts, etc.) - transient buffering
3. Self-closing tags (table, sparkline, badge, charts)
4. Edge cases (partial tags, buffer limits, malformed XML)
"""

import os
import random
import re
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

import pytest

from framework.artifacts.defaults import _DEFAULTS, ArtifactDefault, register_default
from framework.streaming.artifact_middleware import (
    MAX_BUFFER_SIZE,
    PARTIAL_TAG_PATTERN,
    SELF_CLOSING_PATTERN,
    ArtifactMiddleware,
    _get_tag_open_pattern,
    _tasks_table_payload_from_cache_ref,
)
from framework.streaming.artifact_parsers import (
    SELF_CLOSING_TAGS,
    UNBUFFERED_UI_COMPONENT_TAGS,
    invalidate_artifact_type_caches,
)

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.unit,
]


def _register_test_artifact(type_name: str, *, supports_streaming: bool = True) -> None:
    """Register a transient artifact type for test purposes."""
    existing = _DEFAULTS.get(type_name)
    if existing is not None:
        existing.supports_streaming = supports_streaming
        invalidate_artifact_type_caches()
    else:
        register_default(
            ArtifactDefault(
                name=type_name,
                description="test",
                body="",
                label=type_name,
                icon="article",
                default_status="Done",
                in_progress_status="Analyzing",
                supports_streaming=supports_streaming,
            )
        )
        invalidate_artifact_type_caches()


def _unregister_test_artifact(type_name: str) -> None:
    """Remove a transient artifact type after tests."""
    _DEFAULTS.pop(type_name, None)
    invalidate_artifact_type_caches()


def artifact_marker(
    artifact_type: str,
    artifact_id: str,
    stream_status: str,
    has_renderable_payload: bool,
) -> str:
    return (
        f'<artifact-marker type="{artifact_type}" id="{artifact_id}"'
        f' stream_status="{stream_status}"'
        f' has_renderable_payload="{str(has_renderable_payload).lower()}" />'
    )


class TestPatternMatching:
    """Test the regex patterns for tag detection."""

    def test_tag_open_pattern_matches_simple_tags(self):
        """Test _get_tag_open_pattern() matches simple opening tags."""
        test_cases = [
            ("<timeline>", "timeline"),
            ("<draft_email>", "draft_email"),
            ("<highlight>", "highlight"),
            ("<code>", "code"),
        ]
        for text, expected_tag in test_cases:
            match = _get_tag_open_pattern().search(text)
            assert match is not None, f"Pattern should match: {text}"
            assert match.group(1) == expected_tag

    def test_tag_open_pattern_matches_tags_with_attributes(self):
        """Test _get_tag_open_pattern() matches tags with attributes."""
        test_cases = [
            '<draft_email id="art_123">',
            '<code language="python">',
            "<timeline view='list'>",
        ]
        for text in test_cases:
            match = _get_tag_open_pattern().search(text)
            assert match is not None, f"Pattern should match: {text}"

    def test_tag_open_pattern_excludes_unbuffered_tags(self):
        """Unbuffered tags should never enter buffered middleware flow."""
        for tag in UNBUFFERED_UI_COMPONENT_TAGS:
            match = _get_tag_open_pattern().search(f"<{tag}>")
            assert match is None, f"Unbuffered tag should not match _get_tag_open_pattern(): {tag}"

    def test_self_closing_pattern(self):
        """Test SELF_CLOSING_PATTERN matches self-closing tags."""
        test_cases = [
            "<badge />",
        ]
        for text in test_cases:
            match = SELF_CLOSING_PATTERN.search(text)
            assert match is not None, f"Pattern should match: {text}"

    def test_partial_tag_pattern(self):
        """Test PARTIAL_TAG_PATTERN matches incomplete tags at end."""
        test_cases = [
            ("some text <meet", "<meet"),
            ("content <draft_", "<draft_"),
            ("text <", "<"),
        ]
        for text, expected in test_cases:
            match = PARTIAL_TAG_PATTERN.search(text)
            assert match is not None, f"Pattern should match partial tag in: {text}"
            assert match.group(0) == expected

    def test_tasks_table_cache_ref_payload_normalizes_list_tasks_result(self):
        payload = _tasks_table_payload_from_cache_ref(
            {
                "tasks": {
                    "data": [
                        {"uuid": "task-1", "name": "Follow up"},
                        {"uuid": " task-2 ", "name": "Prep renewal"},
                        {"uuid": "", "name": "Skip blank"},
                    ],
                }
            }
        )

        assert payload == {
            "title": "Tasks",
            "taskUuids": ["task-1", "task-2"],
        }

    def test_tasks_table_cache_ref_payload_normalizes_task_uuid_summary(self):
        payload = _tasks_table_payload_from_cache_ref(
            {
                "title": "Saved tasks",
                "task_uuids": ["task-1", " task-2 ", ""],
            }
        )

        assert payload == {
            "title": "Saved tasks",
            "taskUuids": ["task-1", "task-2"],
        }


class TestMiddlewareBasics:
    """Test basic middleware functionality."""

    @pytest.fixture
    def middleware(self):
        """Create a middleware instance for testing."""
        return ArtifactMiddleware(
            conversation_id="conv_test_123",
            message_id="msg_test_456",
        )

    @pytest.mark.asyncio
    async def test_passthrough_plain_text(self, middleware):
        """Test that plain text passes through unchanged."""
        result = await middleware.process_chunk("Hello, world!")
        assert result == "Hello, world!"

    @pytest.mark.asyncio
    async def test_passthrough_markdown(self, middleware):
        """Test that markdown passes through unchanged."""
        markdown = "# Header\n\n- Item 1\n- Item 2\n\n**Bold text**"
        result = await middleware.process_chunk(markdown)
        assert result == markdown

    @pytest.mark.asyncio
    async def test_literal_artifact_tag_inside_inline_code_passthrough(
        self,
        middleware,
        monkeypatch,
    ):
        """Literal `<artifact_type>` text in inline code should never trigger artifact parsing."""

        async def fail_create_artifact(**_kwargs):
            raise AssertionError("create_artifact should not be called for inline code literals")

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fail_create_artifact,
        )

        content = "If you want, I can return a real `<company_news>` artifact after the tool call completes."
        result = await middleware.process_chunk(content)
        assert result == content
        assert middleware.in_tag is False
        assert await middleware.flush() == ""

    @pytest.mark.asyncio
    async def test_literal_artifact_tag_inside_inline_code_passthrough_across_chunks(
        self,
        middleware,
        monkeypatch,
    ):
        """Inline-code guard must work even when backticks and tags split across chunks."""

        async def fail_create_artifact(**_kwargs):
            raise AssertionError("create_artifact should not be called for inline code literals")

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fail_create_artifact,
        )

        chunk1 = "Returning a real `"
        chunk2 = "<company_news>` artifact preview."
        result1 = await middleware.process_chunk(chunk1)
        result2 = await middleware.process_chunk(chunk2)
        flushed = await middleware.flush()

        assert result1 + result2 + flushed == chunk1 + chunk2
        assert middleware.in_tag is False

    @pytest.mark.asyncio
    async def test_flush_empty_buffer(self, middleware):
        """Test flushing when buffer is empty."""
        result = await middleware.flush()
        assert result == ""


class TestUIComponentBuffering:
    """Test buffering of UI component tags (non-artifact)."""

    @pytest.fixture
    def middleware(self):
        """Create a middleware instance for testing."""
        return ArtifactMiddleware(
            conversation_id="conv_test_123",
            message_id="msg_test_456",
        )

    @pytest.mark.asyncio
    async def test_timeline_tag_buffered_until_complete(self, middleware):
        """Test that timeline tag is buffered until closing tag."""
        # First chunk - opening tag starts buffering
        result1 = await middleware.process_chunk("Here is a timeline: <timeline>")
        assert result1 == "Here is a timeline: "
        assert middleware.in_tag is True
        assert middleware.tag_type == "timeline"

        # Second chunk - still buffering
        result2 = await middleware.process_chunk("step 1")
        assert result2 == ""  # Buffered, not emitted

        # Third chunk - closing tag triggers emission
        result3 = await middleware.process_chunk("</timeline> Done!")
        assert "<timeline>step 1</timeline>" in result3
        assert "Done!" in result3
        assert middleware.in_tag is False

    @pytest.mark.asyncio
    async def test_task_list_tag_buffered(self, middleware):
        """Test that task_list tag is buffered until complete."""
        result1 = await middleware.process_chunk("<task_list>")
        assert result1 == ""

        result2 = await middleware.process_chunk('[{"title":"Step 1"}]')
        assert result2 == ""

        result3 = await middleware.process_chunk("</task_list>")
        assert '<task_list>[{"title":"Step 1"}]</task_list>' in result3

    @pytest.mark.asyncio
    async def test_highlight_tag_buffered(self, middleware):
        """Test highlight tag buffering."""
        result1 = await middleware.process_chunk("Important: <highlight>")
        assert result1 == "Important: "

        result2 = await middleware.process_chunk("Critical info!</highlight>")
        assert result2 == "<highlight>Critical info!</highlight>"

    @pytest.mark.asyncio
    async def test_code_tag_buffered(self, middleware):
        """Test code tag buffering with language attribute."""
        result = await middleware.process_chunk('<code language="python">print("hello")</code>')
        assert result == '<code language="python">print("hello")</code>'

    @pytest.mark.asyncio
    async def test_multiple_ui_tags_in_sequence(self, middleware):
        """Test multiple UI component tags processed correctly."""
        content = "Text <highlight>Important</highlight> more <timeline>{}</timeline> end"

        # Process in chunks
        result = ""
        for i in range(0, len(content), 10):
            chunk = content[i : i + 10]
            result += await middleware.process_chunk(chunk)
        result += await middleware.flush()

        assert "<highlight>Important</highlight>" in result
        assert "<timeline>{}</timeline>" in result

    @pytest.mark.asyncio
    async def test_magazine_artifact_marker_replaces_loading_xml(self, middleware, monkeypatch):
        """Magazine loading now flows through artifact markers/progress, not a UI XML tag."""

        async def fake_create_artifact(**kwargs):
            return SimpleNamespace(id="art_magazine_123", content=kwargs["content"], state=kwargs.get("state") or {})

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fake_create_artifact,
        )

        result = await middleware.process_chunk(
            "Here's a magazine on **customer onboarding** -- built to stick. <magazine>"
        )

        assert (
            artifact_marker(
                artifact_type="magazine",
                artifact_id="art_magazine_123",
                stream_status="in_progress",
                has_renderable_payload=False,
            )
            in result
        )
        assert "<magazine_loading" not in result
        assert "<magazine>" not in result
        assert middleware.drain_live_stream_payloads() == [
            {
                "type": "artifact_progress",
                "artifact_id": "art_magazine_123",
                "artifact_type": "magazine",
                "phase": "cover",
                "status": "Choosing the cover energy...",
                "status_label": "Choosing the cover energy...",
            }
        ]

    @pytest.mark.asyncio
    async def test_magazine_progress_streams_declared_updates(self, middleware, monkeypatch):
        states = []

        async def fake_create_artifact(**kwargs):
            states.append(kwargs.get("state") or {})
            return SimpleNamespace(id="art_magazine_123", content=kwargs["content"], state=kwargs.get("state") or {})

        async def fake_update_artifact_state(artifact_id: str, state: dict):
            states.append({"artifact_id": artifact_id, **state})
            return SimpleNamespace(id=artifact_id, state=state)

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fake_create_artifact,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_state",
            fake_update_artifact_state,
        )

        await middleware.process_chunk("<magazine>")
        middleware.drain_live_stream_payloads()
        result = await middleware.process_chunk("x" * 1700)

        assert result == artifact_marker(
            artifact_type="magazine",
            artifact_id="art_magazine_123",
            stream_status="executing",
            has_renderable_payload=False,
        )
        assert states[-1]["progress_phase"] == "pull_quotes"
        assert middleware.drain_live_stream_payloads()[-1]["status"] == "Setting the pull quotes just so..."

    @pytest.mark.asyncio
    async def test_magazine_artifact_marker_works_after_previous_chunk(self, middleware, monkeypatch):
        async def fake_create_artifact(**kwargs):
            return SimpleNamespace(id="art_magazine_123", content=kwargs["content"], state=kwargs.get("state") or {})

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fake_create_artifact,
        )

        intro = await middleware.process_chunk("Here's a magazine on **customer onboarding** -- built to stick. ")
        result = await middleware.process_chunk("<magazine>")

        assert "customer onboarding" in intro
        assert (
            artifact_marker(
                artifact_type="magazine",
                artifact_id="art_magazine_123",
                stream_status="in_progress",
                has_renderable_payload=False,
            )
            in result
        )
        assert "<magazine>" not in result


class TestSelfClosingTags:
    """Test handling of self-closing tags."""

    @pytest.fixture
    def middleware(self):
        """Create a middleware instance for testing."""
        return ArtifactMiddleware(
            conversation_id="conv_test_123",
            message_id="msg_test_456",
        )

    @pytest.mark.asyncio
    async def test_table_self_closing_passthrough(self, middleware):
        """Table tags are intentionally passthrough (not middleware-buffered)."""
        result = await middleware.process_chunk('<table data="[{"a":1}]" />')
        assert '<table data="[{"a":1}]" />' in result

    @pytest.mark.asyncio
    async def test_sparkline_self_closing(self, middleware):
        """Test self-closing sparkline tag."""
        result = await middleware.process_chunk('<sparkline values="1,2,3,4,5" />')
        assert '<sparkline values="1,2,3,4,5" />' in result

    @pytest.mark.asyncio
    async def test_chart_self_closing(self, middleware):
        """Test self-closing chart tags."""
        result = await middleware.process_chunk('<line_chart x="a,b" y="1,2" />')
        assert '<line_chart x="a,b" y="1,2" />' in result

    @pytest.mark.asyncio
    async def test_badge_self_closing(self, middleware):
        """Test self-closing badge tag."""
        result = await middleware.process_chunk('<badge variant="success" />')
        assert '<badge variant="success" />' in result

    @pytest.mark.asyncio
    async def test_cite_self_closing(self, middleware):
        """Test self-closing cite tag."""
        cite_tag = (
            '<cite type="web" id="tc_123" url="https://example.com" source_name="Example" title="Example title" />'
        )
        result = await middleware.process_chunk(cite_tag)
        assert cite_tag in result

    @pytest.mark.asyncio
    async def test_table_passthrough_with_content_before(self, middleware):
        """Unbuffered table passthrough preserves preceding text."""
        result = await middleware.process_chunk('Here is data: <table data="[]" />')
        assert result == 'Here is data: <table data="[]" />'

    @pytest.mark.asyncio
    async def test_multiple_self_closing_tags(self, middleware):
        """Test multiple self-closing tags in one chunk."""
        result = await middleware.process_chunk('<sparkline values="1,2" /> and <badge variant="info" />')
        assert '<sparkline values="1,2" />' in result
        assert '<badge variant="info" />' in result


class TestPartialTagHandling:
    """Test handling of partial tags at chunk boundaries."""

    @pytest.fixture
    def middleware(self):
        """Create a middleware instance for testing."""
        return ArtifactMiddleware(
            conversation_id="conv_test_123",
            message_id="msg_test_456",
        )

    @pytest.mark.asyncio
    async def test_partial_tag_buffered(self, middleware):
        """Test that partial tags at chunk end are buffered."""
        # Chunk ends with partial tag
        result1 = await middleware.process_chunk("Text ending with <time")
        assert result1 == "Text ending with "
        assert middleware.buffer == "<time"

        # Complete the tag
        result2 = await middleware.process_chunk("line>{}</timeline>")
        assert "<timeline>{}</timeline>" in result2

    @pytest.mark.asyncio
    async def test_partial_tag_that_isnt_buffered_type(self, middleware):
        """Test partial tag that isn't a known type."""
        # <unknown is not a buffered tag, so it should stream through.
        result1 = await middleware.process_chunk("Text <unknown")
        assert result1 == "Text <unknown"
        assert middleware.buffer == ""

    @pytest.mark.asyncio
    async def test_partial_cite_tag_with_attributes_is_buffered(self, middleware):
        """Self-closing cite tags split at attribute boundaries should not leak partial XML."""
        chunk1 = 'Fact: <cite type="web" id="tc_123" url="https://example'
        chunk2 = '.com" source_name="Example" title="Example title" /> done.'

        result1 = await middleware.process_chunk(chunk1)
        assert result1 == "Fact: "

        result2 = await middleware.process_chunk(chunk2)
        assert (
            result2 == '<cite type="web" id="tc_123" url="https://example.com" '
            'source_name="Example" title="Example title" /> done.'
        )
        assert middleware.buffer == ""
        assert middleware.in_tag is False

    @pytest.mark.asyncio
    async def test_streaming_timeline_character_by_character(self, middleware):
        """Test timeline tag streamed character by character."""
        full_content = "<timeline>{}</timeline>"

        accumulated = ""
        for char in full_content:
            result = await middleware.process_chunk(char)
            accumulated += result
        accumulated += await middleware.flush()

        assert "<timeline>{}</timeline>" in accumulated

    @pytest.mark.asyncio
    async def test_partial_open_tag_with_attributes_buffered(self, middleware):
        """Test attribute-bearing partial open tags are buffered."""
        result1 = await middleware.process_chunk(
            'Intro <cite type="web" id="https://example.com" source_name="Example"'
        )
        assert result1 == "Intro "
        assert middleware.buffer.startswith('<cite type="web"')

        result2 = await middleware.process_chunk(">Example Source</cite> outro")
        assert result2 == '<cite type="web" id="https://example.com" source_name="Example">Example Source</cite> outro'


class TestBufferSafeguards:
    """Test buffer size limits and safeguards."""

    @pytest.fixture
    def middleware(self):
        """Create a middleware instance for testing."""
        return ArtifactMiddleware(
            conversation_id="conv_test_123",
            message_id="msg_test_456",
        )

    @pytest.mark.asyncio
    async def test_max_buffer_size_defined(self):
        """Test that MAX_BUFFER_SIZE is reasonably large."""
        assert MAX_BUFFER_SIZE == 512 * 1024  # 512KB

    @pytest.mark.asyncio
    async def test_buffer_overflow_flushes(self, middleware):
        """Test that exceeding buffer size causes flush."""
        # Start a tag that will never close
        await middleware.process_chunk("<timeline>")
        assert middleware.in_tag is True

        # Add content exceeding max buffer
        large_content = "x" * (MAX_BUFFER_SIZE + 1000)
        result = await middleware.process_chunk(large_content)

        # Buffer should have been flushed
        assert middleware.in_tag is False
        assert "<timeline>" in result

    @pytest.mark.asyncio
    async def test_flush_incomplete_tag_at_stream_end(self, middleware):
        """Test that incomplete tags are flushed with a synthesized close tag."""
        await middleware.process_chunk("<timeline>partial content")
        assert middleware.in_tag is True

        # Flush at stream end — the rescue helper appends </timeline> so the
        # emitted XML block is well-formed instead of discarding the opening tag.
        result = await middleware.flush()
        assert result == "<timeline>partial content</timeline>"
        assert middleware.in_tag is False


class TestEdgeCases:
    """Test edge cases and special scenarios."""

    @pytest.fixture
    def middleware(self):
        """Create a middleware instance for testing."""
        return ArtifactMiddleware(
            conversation_id="conv_test_123",
            message_id="msg_test_456",
        )

    @pytest.mark.asyncio
    async def test_empty_tag(self, middleware):
        """Test empty tag content."""
        result = await middleware.process_chunk("<timeline></timeline>")
        assert result == "<timeline></timeline>"

    @pytest.mark.asyncio
    async def test_nested_angle_brackets_in_content(self, middleware):
        """Test content with angle brackets inside tags."""
        result = await middleware.process_chunk('<code>if x < 10: print("small")</code>')
        # The tag should buffer until closing tag
        assert '<code>if x < 10: print("small")</code>' in result

    @pytest.mark.asyncio
    async def test_tag_with_newlines(self, middleware):
        """Test multi-line tag content."""
        content = """<highlight>
Line 1
Line 2
Line 3
</highlight>"""
        result = await middleware.process_chunk(content)
        assert "Line 1" in result
        assert "Line 3" in result
        assert "<highlight>" in result
        assert "</highlight>" in result

    @pytest.mark.asyncio
    async def test_mixed_content_and_tags(self, middleware):
        """Test mixed markdown and XML tags."""
        content = """# Header

Here's important info:

<highlight>Critical data</highlight>

And a chart:

<sparkline values="1,2,3" />

The end."""

        # Process in chunks
        result = ""
        for i in range(0, len(content), 20):
            chunk = content[i : i + 20]
            result += await middleware.process_chunk(chunk)
        result += await middleware.flush()

        assert "# Header" in result
        assert "<highlight>Critical data</highlight>" in result
        assert '<sparkline values="1,2,3" />' in result
        assert "The end." in result


class TestStreamingArtifacts:
    """Test opt-in streaming artifact lifecycle states."""

    @pytest.fixture
    def middleware(self):
        return ArtifactMiddleware(
            conversation_id="conv_test_123",
            message_id="msg_test_456",
        )

    def test_stream_status_transition_guard_rejects_regression(self, middleware):
        middleware.tag_type = "draft_plan"
        middleware.active_artifact_id = "art_guard_123"
        middleware.current_artifact_stream_status = "complete"

        with pytest.raises(ValueError, match="Invalid stream_status transition"):
            middleware._assert_stream_status_transition("executing")

    @pytest.mark.asyncio
    async def test_emit_streaming_artifact_marker_skips_when_active_id_exists(
        self,
        middleware,
        monkeypatch,
    ):
        middleware.tag_type = "draft_email"
        middleware.active_artifact_id = "art_existing_123"

        async def fail_create_artifact(**_kwargs):
            raise AssertionError("create_artifact should not be called")

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fail_create_artifact,
        )

        marker = await middleware._emit_streaming_artifact_marker_if_needed("<draft_email>")
        assert marker == ""

    @pytest.mark.asyncio
    async def test_streaming_artifact_id_from_other_conversation_creates_fresh_artifact(
        self,
        middleware,
        monkeypatch,
    ):
        middleware.tag_type = "draft_email"
        updated_states = []
        created = []

        async def fake_get_artifact(artifact_id: str):
            return SimpleNamespace(
                id=artifact_id,
                conversation_id="conv_other",
                artifact_type="draft_email",
                state={},
            )

        async def fake_update_artifact_state(artifact_id: str, state: dict):
            updated_states.append({"artifact_id": artifact_id, "state": state})
            return SimpleNamespace(id=artifact_id, content={}, state=state)

        async def fake_create_artifact(
            *,
            conversation_id: str,
            artifact_type: str,
            content: dict,
            created_by_part_id: str,
            artifact_id: str | None = None,
            state: dict | None = None,
        ):
            created.append(
                {
                    "conversation_id": conversation_id,
                    "artifact_type": artifact_type,
                    "artifact_id": artifact_id,
                    "state": state or {},
                }
            )
            return SimpleNamespace(id="art_fresh_123", content=content, state=state or {})

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            fake_get_artifact,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_state",
            fake_update_artifact_state,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fake_create_artifact,
        )

        marker = await middleware._emit_streaming_artifact_marker_if_needed('<draft_email id="art_foreign_123">')

        assert marker == artifact_marker(
            artifact_type="draft_email",
            artifact_id="art_fresh_123",
            stream_status="in_progress",
            has_renderable_payload=False,
        )
        assert updated_states == []
        assert created == [
            {
                "conversation_id": "conv_test_123",
                "artifact_type": "draft_email",
                "artifact_id": None,
                "state": {"stream_status": "in_progress"},
            }
        ]

    @pytest.mark.asyncio
    async def test_close_time_artifact_id_from_other_conversation_creates_fresh_artifact(
        self,
        middleware,
        monkeypatch,
    ):
        middleware.tag_type = "draft_email"
        updated_contents = []
        created = []

        async def fake_get_artifact(artifact_id: str):
            return SimpleNamespace(
                id=artifact_id,
                conversation_id="conv_other",
                artifact_type="draft_email",
                state={"stream_status": "complete"},
            )

        async def fake_update_artifact_content(
            *,
            artifact_id: str,
            content: dict,
            updated_by_part_id: str,
        ):
            updated_contents.append(
                {
                    "artifact_id": artifact_id,
                    "content": content,
                    "updated_by_part_id": updated_by_part_id,
                }
            )
            return SimpleNamespace(id=artifact_id, content=content, state={})

        async def fake_create_artifact(
            *,
            conversation_id: str,
            artifact_type: str,
            content: dict,
            created_by_part_id: str,
            artifact_id: str | None = None,
            state: dict | None = None,
        ):
            created.append(
                {
                    "conversation_id": conversation_id,
                    "artifact_type": artifact_type,
                    "content": content,
                    "artifact_id": artifact_id,
                    "state": state or {},
                }
            )
            return SimpleNamespace(id="art_fresh_close_123", content=content, state=state or {})

        async def fake_write_artifact_context(*_args, **_kwargs):
            return None

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            fake_get_artifact,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content",
            fake_update_artifact_content,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fake_create_artifact,
        )
        monkeypatch.setattr(middleware, "_write_artifact_context", fake_write_artifact_context)

        marker = await middleware._create_or_update_artifact(
            '<draft_email id="art_foreign_123"><subject>Safe copy</subject></draft_email>'
        )

        assert marker == artifact_marker(
            artifact_type="draft_email",
            artifact_id="art_fresh_close_123",
            stream_status="complete",
            has_renderable_payload=True,
        )
        assert updated_contents == []
        assert created == [
            {
                "conversation_id": "conv_test_123",
                "artifact_type": "draft_email",
                "content": {"subject": "Safe copy"},
                "artifact_id": None,
                "state": {"stream_status": "complete"},
            }
        ]

    @pytest.mark.asyncio
    async def test_close_time_preserves_model_requested_id_when_no_existing_artifact(
        self,
        middleware,
        monkeypatch,
    ):
        middleware.tag_type = "draft_email"
        created = []

        async def fake_get_artifact(artifact_id: str):
            return None

        async def fail_update_artifact_content(**_kwargs):
            raise AssertionError("update_artifact_content should not be called when no existing artifact")

        async def fake_create_artifact(
            *,
            conversation_id: str,
            artifact_type: str,
            content: dict,
            created_by_part_id: str,
            artifact_id: str | None = None,
            state: dict | None = None,
        ):
            created.append(
                {
                    "conversation_id": conversation_id,
                    "artifact_type": artifact_type,
                    "content": content,
                    "artifact_id": artifact_id,
                    "state": state or {},
                }
            )
            return SimpleNamespace(id=artifact_id, content=content, state=state or {})

        async def fake_write_artifact_context(*_args, **_kwargs):
            return None

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            fake_get_artifact,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content",
            fail_update_artifact_content,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fake_create_artifact,
        )
        monkeypatch.setattr(middleware, "_write_artifact_context", fake_write_artifact_context)

        marker = await middleware._create_or_update_artifact(
            '<draft_email id="art_user_supplied_xyz"><subject>Preserved id</subject></draft_email>'
        )

        assert marker == artifact_marker(
            artifact_type="draft_email",
            artifact_id="art_user_supplied_xyz",
            stream_status="complete",
            has_renderable_payload=True,
        )
        assert created == [
            {
                "conversation_id": "conv_test_123",
                "artifact_type": "draft_email",
                "content": {"subject": "Preserved id"},
                "artifact_id": "art_user_supplied_xyz",
                "state": {"stream_status": "complete"},
            }
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "artifact_type, inner_xml",
        [
            ("draft_email", "<subject>Quarterly update</subject>"),
            ("draft_meeting_invite", "<name>Pipeline Review</name>"),
            ("draft_slack_message", "<text>Status update</text>"),
            (
                "slack_channel_history",
                '{"conversation_id":"C123","thread_ts":null,"messages":[{"ts":"1737678000.123456","thread_ts":"1737678000.123456","text":"hello","user":"U123","subtype":null,"bot_id":null,"parent_user_id":"U456","reply_count":2,"latest_reply":"1737678001.123456"}],"has_more":false,"next_cursor":null}',
            ),
            (
                "slack_thread_history",
                '{"conversation_id":"C123","thread_ts":"1737678000.123456","messages":[{"ts":"1737678000.123456","thread_ts":"1737678000.123456","text":"hello","user":"U123","subtype":null,"bot_id":null,"parent_user_id":"U456","reply_count":2,"latest_reply":"1737678001.123456"}],"has_more":false,"next_cursor":null}',
            ),
            ("draft_plan", "<title>Pipeline plan</title>"),
            ("draft_scheduled_task", "<name>Follow up</name>"),
        ],
    )
    async def test_streaming_artifact_emits_marker_before_close(
        self,
        middleware,
        monkeypatch,
        artifact_type,
        inner_xml,
    ):
        created = []
        updated_states = []
        updated_contents = []
        written_contexts = []

        async def fake_create_artifact(
            conversation_id: str,
            artifact_type: str,
            content: dict,
            created_by_part_id: str,
            artifact_id: str | None = None,
            state: dict | None = None,
        ):
            created.append(
                {
                    "conversation_id": conversation_id,
                    "artifact_type": artifact_type,
                    "content": content,
                    "created_by_part_id": created_by_part_id,
                    "artifact_id": artifact_id,
                    "state": state or {},
                }
            )
            return SimpleNamespace(id=artifact_id or "art_stream_123", content=content, state=state or {})

        async def fake_update_artifact_state(artifact_id: str, state: dict):
            updated_states.append({"artifact_id": artifact_id, "state": state})
            return SimpleNamespace(id=artifact_id)

        async def fake_update_artifact_content(
            artifact_id: str,
            content: dict,
            updated_by_part_id: str,
        ):
            updated_contents.append(
                {
                    "artifact_id": artifact_id,
                    "content": content,
                    "updated_by_part_id": updated_by_part_id,
                }
            )
            return SimpleNamespace(id=artifact_id, content=content, state={})

        async def fake_write_artifact_context(
            artifact_type: str,
            artifact_id: str,
            content: dict,
            state: dict,
            cache_id: str | None = None,
        ):
            written_contexts.append(
                {
                    "artifact_type": artifact_type,
                    "artifact_id": artifact_id,
                    "content": content,
                    "state": state,
                    "cache_id": cache_id,
                }
            )

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fake_create_artifact,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_state",
            fake_update_artifact_state,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content",
            fake_update_artifact_content,
        )
        monkeypatch.setattr(middleware, "_write_artifact_context", fake_write_artifact_context)

        result1 = await middleware.process_chunk(f"Before <{artifact_type}>")
        assert result1 == (
            "Before "
            + artifact_marker(
                artifact_type=artifact_type,
                artifact_id="art_stream_123",
                stream_status="in_progress",
                has_renderable_payload=False,
            )
        )

        result2 = await middleware.process_chunk(inner_xml)
        assert result2 == artifact_marker(
            artifact_type=artifact_type,
            artifact_id="art_stream_123",
            stream_status="executing",
            has_renderable_payload=True,
        )

        result3 = await middleware.process_chunk(f"</{artifact_type}> after")
        assert result3 == (
            artifact_marker(
                artifact_type=artifact_type,
                artifact_id="art_stream_123",
                stream_status="complete",
                has_renderable_payload=True,
            )
            + " after"
        )

        assert created and created[0]["state"].get("stream_status") == "in_progress"
        assert created[0]["artifact_type"] == artifact_type
        assert any(s["state"].get("stream_status") == "executing" for s in updated_states)
        assert any(s["state"].get("stream_status") == "complete" for s in updated_states)
        assert updated_contents and updated_contents[0]["artifact_id"] == "art_stream_123"
        assert written_contexts[-1]["state"].get("stream_status") == "complete"
        if artifact_type in {"slack_channel_history", "slack_thread_history"}:
            message = updated_contents[0]["content"]["messages"][0]
            assert message["parent_user_id"] == "U456"
            assert message["reply_count"] == 2
            assert message["latest_reply"] == "1737678001.123456"
            assert updated_contents[0]["content"]["has_more"] is False
            assert updated_contents[0]["content"]["next_cursor"] is None

    @pytest.mark.asyncio
    async def test_draft_plan_persists_incremental_partials_emits_state_transitions(self, middleware, monkeypatch):
        """Each partial chunk persists fresh content, but the wire marker only
        changes on actual stream_status / has_renderable_payload transitions.

        The marker carries lifecycle signal, not progress signal; the SPA reads
        the latest content from the DB on its own cadence rather than from
        per-update marker bytes."""
        updated_contents = []

        async def fake_create_artifact(
            *,
            conversation_id: str,
            artifact_type: str,
            content: dict,
            created_by_part_id: str,
            artifact_id: str | None = None,
            state: dict | None = None,
        ):
            return SimpleNamespace(id=artifact_id or "art_plan_stream_123", content=content, state=state or {})

        async def fake_update_artifact_state(artifact_id: str, state: dict):
            return SimpleNamespace(id=artifact_id)

        async def fake_update_artifact_content(
            *,
            artifact_id: str,
            content: dict,
            updated_by_part_id: str,
        ):
            updated_contents.append(content)
            return SimpleNamespace(id=artifact_id, content=content, state={})

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fake_create_artifact,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_state",
            fake_update_artifact_state,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content",
            fake_update_artifact_content,
        )

        start = await middleware.process_chunk("Before <draft_plan>")
        assert start == (
            "Before "
            + artifact_marker(
                artifact_type="draft_plan",
                artifact_id="art_plan_stream_123",
                stream_status="in_progress",
                has_renderable_payload=False,
            )
        )

        first_partial = await middleware.process_chunk(
            "<title>Pipeline plan</title><steps><step><content>Step 1</content></step>"
        )
        # Transition: in_progress -> executing (has_renderable_payload flips true).
        assert first_partial == artifact_marker(
            artifact_type="draft_plan",
            artifact_id="art_plan_stream_123",
            stream_status="executing",
            has_renderable_payload=True,
        )

        # No transition: still executing with renderable payload. Content
        # persisted to DB, but no redundant wire marker.
        second_partial = await middleware.process_chunk("<step><content>Step 2</content></step>")
        assert second_partial == ""

        # Transition: executing -> complete.
        complete = await middleware.process_chunk("</steps></draft_plan>")
        assert complete == artifact_marker(
            artifact_type="draft_plan",
            artifact_id="art_plan_stream_123",
            stream_status="complete",
            has_renderable_payload=True,
        )
        # Each partial chunk still persists fresh content to the DB.
        assert len(updated_contents) >= 3

    @pytest.mark.asyncio
    async def test_streaming_artifact_single_chunk_skips_executing_state_update(
        self,
        middleware,
        monkeypatch,
    ):
        updated_states = []

        async def fake_create_artifact(
            *,
            conversation_id: str,
            artifact_type: str,
            content: dict,
            created_by_part_id: str,
            artifact_id: str | None = None,
            state: dict | None = None,
        ):
            return SimpleNamespace(id=artifact_id or "art_single_chunk_123", content=content, state=state or {})

        async def fake_update_artifact_state(artifact_id: str, state: dict):
            updated_states.append({"artifact_id": artifact_id, "state": state})
            return SimpleNamespace(id=artifact_id)

        async def fake_update_artifact_content(
            *,
            artifact_id: str,
            content: dict,
            updated_by_part_id: str,
        ):
            return SimpleNamespace(id=artifact_id, content=content, state={})

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fake_create_artifact,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_state",
            fake_update_artifact_state,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content",
            fake_update_artifact_content,
        )

        output = await middleware.process_chunk(
            "Before <draft_email><subject>Quarterly update</subject></draft_email> after"
        )

        assert output == (
            "Before "
            + artifact_marker(
                artifact_type="draft_email",
                artifact_id="art_single_chunk_123",
                stream_status="in_progress",
                has_renderable_payload=False,
            )
            + artifact_marker(
                artifact_type="draft_email",
                artifact_id="art_single_chunk_123",
                stream_status="complete",
                has_renderable_payload=True,
            )
            + " after"
        )
        assert all(state_update["state"].get("stream_status") != "executing" for state_update in updated_states)

    @pytest.mark.asyncio
    async def test_streaming_artifact_flush_marks_error_on_incomplete_tag(
        self,
        middleware,
        monkeypatch,
    ):
        updated_states = []

        async def fake_create_artifact(
            *,
            conversation_id: str,
            artifact_type: str,
            content: dict,
            created_by_part_id: str,
            artifact_id: str | None = None,
            state: dict | None = None,
        ):
            return SimpleNamespace(id=artifact_id or "art_incomplete_flush_123", content=content, state=state or {})

        async def fake_update_artifact_state(artifact_id: str, state: dict):
            updated_states.append({"artifact_id": artifact_id, "state": state})
            return SimpleNamespace(id=artifact_id)

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fake_create_artifact,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_state",
            fake_update_artifact_state,
        )

        start = await middleware.process_chunk("Before <draft_email>")
        assert start == (
            "Before "
            + artifact_marker(
                artifact_type="draft_email",
                artifact_id="art_incomplete_flush_123",
                stream_status="in_progress",
                has_renderable_payload=False,
            )
        )

        partial = await middleware.process_chunk("<subject>Half written")
        assert partial == ""

        flushed = await middleware.flush()
        assert flushed == (
            artifact_marker(
                artifact_type="draft_email",
                artifact_id="art_incomplete_flush_123",
                stream_status="error",
                has_renderable_payload=False,
            )
            + "<draft_email><subject>Half written</draft_email>"
        )
        assert any(state_update["state"].get("stream_status") == "error" for state_update in updated_states)
        # Rescue path records the failure reason alongside the error state.
        assert any(
            state_update["state"].get("failure_reason", "").startswith("stream_end_with_incomplete_tag")
            for state_update in updated_states
        )

    @pytest.mark.asyncio
    async def test_streaming_artifact_buffer_overflow_marks_error(
        self,
        middleware,
        monkeypatch,
    ):
        updated_states = []

        async def fake_create_artifact(
            *,
            conversation_id: str,
            artifact_type: str,
            content: dict,
            created_by_part_id: str,
            artifact_id: str | None = None,
            state: dict | None = None,
        ):
            return SimpleNamespace(id=artifact_id or "art_overflow_123", content=content, state=state or {})

        async def fake_update_artifact_state(artifact_id: str, state: dict):
            updated_states.append({"artifact_id": artifact_id, "state": state})
            return SimpleNamespace(id=artifact_id)

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fake_create_artifact,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_state",
            fake_update_artifact_state,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.MAX_BUFFER_SIZE",
            64,
        )

        start = await middleware.process_chunk("Before <draft_email>")
        assert start == (
            "Before "
            + artifact_marker(
                artifact_type="draft_email",
                artifact_id="art_overflow_123",
                stream_status="in_progress",
                has_renderable_payload=False,
            )
        )

        overflow = await middleware.process_chunk("x" * 80)
        assert overflow == (
            artifact_marker(
                artifact_type="draft_email",
                artifact_id="art_overflow_123",
                stream_status="error",
                has_renderable_payload=False,
            )
            + "<draft_email>"
            + ("x" * 80)
            + "</draft_email>"
        )
        assert middleware.in_tag is False
        assert any(state_update["state"].get("stream_status") == "error" for state_update in updated_states)
        # Rescue path records the failure reason alongside the error state.
        assert any(
            state_update["state"].get("failure_reason", "").startswith("buffer_overflow")
            for state_update in updated_states
        )

    @pytest.mark.asyncio
    async def test_streaming_artifact_close_fallback_creates_complete_after_init_failure(
        self,
        middleware,
        monkeypatch,
    ):
        created_states = []

        async def flaky_create_artifact(
            *,
            conversation_id: str,
            artifact_type: str,
            content: dict,
            created_by_part_id: str,
            artifact_id: str | None = None,
            state: dict | None = None,
        ):
            created_states.append(state or {})
            if len(created_states) == 1:
                raise RuntimeError("transient initialization failure")
            return SimpleNamespace(id=artifact_id or "art_fallback_123", content=content, state=state or {})

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            flaky_create_artifact,
        )

        open_result = await middleware.process_chunk("Before <draft_email>")
        assert open_result == "Before "

        close_result = await middleware.process_chunk("<subject>Quarterly update</subject></draft_email> after")
        assert close_result == (
            artifact_marker(
                artifact_type="draft_email",
                artifact_id="art_fallback_123",
                stream_status="complete",
                has_renderable_payload=True,
            )
            + " after"
        )
        assert len(created_states) == 2
        assert created_states[0].get("stream_status") == "in_progress"
        assert created_states[1].get("stream_status") == "complete"

    @pytest.mark.asyncio
    async def test_account_summary_streaming_partial_json_updates(self, middleware, monkeypatch):
        _register_test_artifact("account_summary", supports_streaming=True)
        updated_contents = []

        async def fake_create_artifact(
            *,
            conversation_id: str,
            artifact_type: str,
            content: dict,
            created_by_part_id: str,
            artifact_id: str | None = None,
            state: dict | None = None,
        ):
            return SimpleNamespace(id=artifact_id or "art_account_123", content=content, state=state or {})

        async def fake_update_artifact_state(artifact_id: str, state: dict):
            return SimpleNamespace(id=artifact_id)

        async def fake_update_artifact_content(
            *,
            artifact_id: str,
            content: dict,
            updated_by_part_id: str,
        ):
            updated_contents.append(content)
            return SimpleNamespace(id=artifact_id, content=content, state={})

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fake_create_artifact,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_state",
            fake_update_artifact_state,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content",
            fake_update_artifact_content,
        )

        result1 = await middleware.process_chunk("Before <account_summary>")
        assert result1 == (
            "Before "
            + artifact_marker(
                artifact_type="account_summary",
                artifact_id="art_account_123",
                stream_status="in_progress",
                has_renderable_payload=False,
            )
        )

        result2 = await middleware.process_chunk('{"summary":"Account snapshot",')
        assert result2 == artifact_marker(
            artifact_type="account_summary",
            artifact_id="art_account_123",
            stream_status="executing",
            has_renderable_payload=True,
        )

        result3 = await middleware.process_chunk('"recommendations":["Call back"]')
        assert result3 == ""

        result4 = await middleware.process_chunk("}</account_summary>")
        assert result4 == artifact_marker(
            artifact_type="account_summary",
            artifact_id="art_account_123",
            stream_status="complete",
            has_renderable_payload=True,
        )
        assert updated_contents
        assert updated_contents[0]["summary"] == "Account snapshot"


class TestUnbufferedStreamingTags:
    """Test tags that stream through without middleware buffering."""

    @pytest.fixture
    def middleware(self):
        return ArtifactMiddleware(
            conversation_id="conv_test_123",
            message_id="msg_test_456",
        )

    @pytest.mark.asyncio
    async def test_partial_table_chunks_pass_through(self, middleware):
        chunk1 = 'Before <table data="[{\\"account\\":\\"Acme\\"}'
        chunk2 = ',{\\"account\\":\\"Syncly\\"}]" columns="[]"/> after'

        result1 = await middleware.process_chunk(chunk1)
        result2 = await middleware.process_chunk(chunk2)

        assert result1 == chunk1
        assert result2 == chunk2

    @pytest.mark.asyncio
    async def test_partial_unbuffered_tag_prefix_passes_through(self, middleware):
        chunk1 = "Before <tab"
        chunk2 = 'le data="[]" /> after'

        result1 = await middleware.process_chunk(chunk1)
        result2 = await middleware.process_chunk(chunk2)

        assert result1 == chunk1
        assert result2 == chunk2

    @pytest.mark.asyncio
    async def test_partial_line_chart_chunks_pass_through(self, middleware):
        chunk1 = 'Before <line_chart x="Jan,Feb" y="10,20'
        chunk2 = ',30" theme="modern" /> after'

        result1 = await middleware.process_chunk(chunk1)
        result2 = await middleware.process_chunk(chunk2)

        assert result1 == chunk1
        assert result2 == chunk2

    @pytest.mark.asyncio
    async def test_partial_meetings_chunks_pass_through(self, middleware):
        chunk1 = 'Before <meetings>[{"uuid":"m_1","name":"Pipeline Review"'
        chunk2 = ',{"uuid":"m_2"}]</meetings> after'

        result1 = await middleware.process_chunk(chunk1)
        result2 = await middleware.process_chunk(chunk2)

        assert result1 == chunk1
        assert result2 == chunk2

    @pytest.mark.asyncio
    async def test_activity_timeline_buffered_as_artifact(self, middleware, monkeypatch):
        _register_test_artifact("account_activity_timeline", supports_streaming=False)

        async def fake_create_artifact(
            *,
            conversation_id: str,
            artifact_type: str,
            content: dict,
            created_by_part_id: str,
            artifact_id: str | None = None,
            state: dict | None = None,
        ):
            return SimpleNamespace(id="art_timeline_123", content=content, state=state or {})

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fake_create_artifact,
        )

        chunk1 = 'Before <account_activity_timeline>{"account_id":"acc_1"'
        chunk2 = ',"types":["email","meeting"]}</account_activity_timeline> after'

        result1 = await middleware.process_chunk(chunk1)
        result2 = await middleware.process_chunk(chunk2)

        combined = result1 + result2
        assert "Before" in combined
        assert "after" in combined
        assert "<account_activity_timeline>" not in combined


class TestChunkBoundaryInvariants:
    """Ensure chunk boundaries do not change final stream contract."""

    @staticmethod
    def _chunks_for_split_points(content: str, split_points: list[int]) -> list[str]:
        if not split_points:
            return [content]

        chunks: list[str] = []
        cursor = 0
        for split_point in split_points:
            chunks.append(content[cursor:split_point])
            cursor = split_point
        chunks.append(content[cursor:])
        return [chunk for chunk in chunks if chunk]

    @pytest.mark.asyncio
    async def test_random_chunk_boundaries_preserve_final_plan_marker(self, monkeypatch):
        content = (
            "Before "
            "<draft_plan><title>Pipeline plan</title><steps>"
            "<step><content>Step 1</content></step>"
            "<step><content>Step 2</content></step>"
            "</steps></draft_plan> "
            "after <table data='[]' />."
        )

        async def run_stream(split_points: list[int]) -> str:
            middleware = ArtifactMiddleware(
                conversation_id="conv_test_123",
                message_id="msg_test_456",
            )

            create_count = {"value": 0}

            async def fake_create_artifact(
                *,
                conversation_id: str,
                artifact_type: str,
                content: dict,
                created_by_part_id: str,
                artifact_id: str | None = None,
                state: dict | None = None,
            ):
                create_count["value"] += 1
                resolved_id = artifact_id or f"art_stream_{create_count['value']}"
                return SimpleNamespace(id=resolved_id, content=content, state=state or {})

            async def fake_update_artifact_state(artifact_id: str, state: dict):
                return SimpleNamespace(id=artifact_id)

            async def fake_update_artifact_content(
                *,
                artifact_id: str,
                content: dict,
                updated_by_part_id: str,
            ):
                return SimpleNamespace(id=artifact_id, content=content, state={})

            monkeypatch.setattr(
                "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
                fake_create_artifact,
            )
            monkeypatch.setattr(
                "framework.streaming.artifact_middleware.ArtifactService.update_artifact_state",
                fake_update_artifact_state,
            )
            monkeypatch.setattr(
                "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content",
                fake_update_artifact_content,
            )

            output = ""
            for chunk in self._chunks_for_split_points(content, split_points):
                output += await middleware.process_chunk(chunk)
            output += await middleware.flush()
            return output

        marker_strip_pattern = r"<artifact-marker\b[^>]*/>"
        complete_marker_pattern = (
            r'<artifact-marker[^>]*\btype="draft_plan"[^>]*\bid="art_stream_1"'
            r'[^>]*\bstream_status="complete"[^>]*/>'
        )

        baseline_output = await run_stream([])
        baseline_without_markers = re.sub(marker_strip_pattern, "", baseline_output)
        baseline_complete_markers = re.findall(complete_marker_pattern, baseline_output)
        assert baseline_complete_markers, "Expected complete marker in baseline output"
        baseline_complete_marker = baseline_complete_markers[-1]

        rng = random.Random(20260222)
        for _ in range(30):
            split_count = rng.randint(1, min(len(content) - 1, 16))
            split_points = sorted(rng.sample(range(1, len(content)), split_count))
            candidate_output = await run_stream(split_points)

            candidate_without_markers = re.sub(marker_strip_pattern, "", candidate_output)
            assert candidate_without_markers == baseline_without_markers

            candidate_complete_markers = re.findall(complete_marker_pattern, candidate_output)
            assert candidate_complete_markers, f"Expected complete marker for split points {split_points}"
            assert candidate_complete_markers[-1] == baseline_complete_marker


class TestAllUIComponentTags:
    """Test all UI component tags are properly buffered."""

    @pytest.fixture
    def middleware(self):
        """Create a middleware instance for testing."""
        return ArtifactMiddleware(
            conversation_id="conv_test_123",
            message_id="msg_test_456",
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "tag",
        [
            "timeline",
            "kpi",
            "highlight",
            "code",
            "json",
            "quiz",
            "map",
            "task_list",
            "task",
            "cta",
            "word_cloud",
            "cite",
        ],
    )
    async def test_content_bearing_tags_buffered(self, middleware, tag):
        """Test that all content-bearing UI tags are buffered correctly."""
        content = f"<{tag}>test content</{tag}>"

        # Stream in chunks to test buffering
        result = ""
        for i in range(0, len(content), 5):
            chunk = content[i : i + 5]
            result += await middleware.process_chunk(chunk)
        result += await middleware.flush()

        # Complete tag should be in output
        assert f"<{tag}>" in result
        assert f"</{tag}>" in result
        assert "test content" in result

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tag", SELF_CLOSING_TAGS)
    async def test_self_closing_tags_emitted(self, middleware, tag):
        """Test that all self-closing tags are emitted correctly."""
        content = f'<{tag} attr="value" />'
        result = await middleware.process_chunk(content)
        assert f'<{tag} attr="value" />' in result
