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
import sys
from types import SimpleNamespace

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.unit,
]

# Add parent directory to path for imports
current_dir = os.path.dirname(os.path.abspath(__file__))
parent_dir = os.path.dirname(os.path.dirname(os.path.dirname(current_dir)))
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

from framework.streaming.artifact_middleware import (
    ArtifactMiddleware,
    TAG_OPEN_PATTERN,
    SELF_CLOSING_PATTERN,
    PARTIAL_TAG_PATTERN,
    MAX_BUFFER_SIZE,
)
from framework.streaming.artifact_parsers import (
    ALL_BUFFERED_TAGS,
    ARTIFACT_TYPES,
    STREAMING_ARTIFACT_TYPES,
    UI_COMPONENT_TAGS,
    UNBUFFERED_UI_COMPONENT_TAGS,
    SELF_CLOSING_TAGS,
)


class TestTagRegistries:
    """Test the tag registry configurations."""

    def test_artifact_types_defined(self):
        """Test that artifact types are properly defined."""
        assert "draft_email" in ARTIFACT_TYPES
        assert "draft_meeting_invite" in ARTIFACT_TYPES
        assert "draft_plan" in ARTIFACT_TYPES
        assert len(ARTIFACT_TYPES) >= 3

    def test_ui_component_tags_defined(self):
        """Test that UI component tags are properly defined."""
        expected_tags = {
            "meetings", "highlight", "code", "json",
            "line_chart", "bar_chart", "donut_chart", "sparkline",
            "badge", "timeline", "map", "quiz", "kpi",
            "task_list", "task", "cta", "word_cloud", "cite",
        }
        for tag in expected_tags:
            assert tag in UI_COMPONENT_TAGS, f"Missing UI component tag: {tag}"

    def test_self_closing_tags_defined(self):
        """Test that self-closing tags are properly defined."""
        expected = {"line_chart", "bar_chart", "donut_chart", "sparkline", "badge"}
        assert SELF_CLOSING_TAGS == expected

    def test_all_buffered_tags_is_union(self):
        """Test that ALL_BUFFERED_TAGS is the union of artifact and UI tags."""
        assert ALL_BUFFERED_TAGS == ARTIFACT_TYPES | UI_COMPONENT_TAGS

    def test_unbuffered_ui_component_tags_defined(self):
        """Test tags that intentionally stream through without middleware buffering."""
        assert UNBUFFERED_UI_COMPONENT_TAGS == {"table"}

    def test_streaming_artifact_types_defined(self):
        """Test artifact types that are visible before close."""
        assert STREAMING_ARTIFACT_TYPES == {
            "draft_email",
            "draft_meeting_invite",
            "draft_slack_message",
        }

    def test_no_overlap_between_artifact_and_ui(self):
        """Test that artifact types and UI components don't overlap."""
        overlap = ARTIFACT_TYPES & UI_COMPONENT_TAGS
        assert len(overlap) == 0, f"Unexpected overlap: {overlap}"


class TestPatternMatching:
    """Test the regex patterns for tag detection."""

    def test_tag_open_pattern_matches_simple_tags(self):
        """Test TAG_OPEN_PATTERN matches simple opening tags."""
        test_cases = [
            ("<meetings>", "meetings"),
            ("<draft_email>", "draft_email"),
            ("<highlight>", "highlight"),
            ("<code>", "code"),
        ]
        for text, expected_tag in test_cases:
            match = TAG_OPEN_PATTERN.search(text)
            assert match is not None, f"Pattern should match: {text}"
            assert match.group(1) == expected_tag

    def test_tag_open_pattern_matches_tags_with_attributes(self):
        """Test TAG_OPEN_PATTERN matches tags with attributes."""
        test_cases = [
            '<draft_email id="art_123">',
            '<code language="python">',
            "<meetings view='list'>",
        ]
        for text in test_cases:
            match = TAG_OPEN_PATTERN.search(text)
            assert match is not None, f"Pattern should match: {text}"

    def test_self_closing_pattern(self):
        """Test SELF_CLOSING_PATTERN matches self-closing tags."""
        test_cases = [
            "<sparkline values='1,2,3' />",
            '<line_chart x="a,b" y="1,2" />',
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
    async def test_meetings_tag_buffered(self, middleware):
        """Test that meetings tag is buffered until complete."""
        result1 = await middleware.process_chunk("<meetings>")
        assert result1 == ""
        
        result2 = await middleware.process_chunk('[{"uuid": "123"}]')
        assert result2 == ""
        
        result3 = await middleware.process_chunk("</meetings>")
        assert '<meetings>[{"uuid": "123"}]</meetings>' in result3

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
            chunk = content[i:i+10]
            result += await middleware.process_chunk(chunk)
        result += await middleware.flush()
        
        assert "<highlight>Important</highlight>" in result
        assert "<timeline>{}</timeline>" in result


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
        result = await middleware.process_chunk('<table data="[{\"a\":1}]" />')
        assert '<table data="[{\"a\":1}]" />' in result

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
    async def test_table_passthrough_with_content_before(self, middleware):
        """Unbuffered table passthrough preserves preceding text."""
        result = await middleware.process_chunk('Here is data: <table data="[]" />')
        assert result == 'Here is data: <table data="[]" />'

    @pytest.mark.asyncio
    async def test_multiple_self_closing_tags(self, middleware):
        """Test multiple self-closing tags in one chunk."""
        result = await middleware.process_chunk(
            '<sparkline values="1,2" /> and <badge variant="info" />'
        )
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
        # <unknown is not a buffered tag, should eventually emit
        result1 = await middleware.process_chunk("Text <unknown")
        # Partial tag is kept in buffer until we know what it is
        assert "Text " in result1 or middleware.buffer == "<unknown"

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
        """Test that incomplete tags are flushed at stream end."""
        await middleware.process_chunk("<timeline>partial content")
        assert middleware.in_tag is True
        
        # Flush at stream end
        result = await middleware.flush()
        assert "<timeline>partial content" in result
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
            chunk = content[i:i+20]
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

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "artifact_type, inner_xml",
        [
            ("draft_email", "<subject>Quarterly update</subject>"),
            ("draft_meeting_invite", "<name>Pipeline Review</name>"),
            ("draft_slack_message", "<text>Status update</text>"),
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
            return SimpleNamespace(artifact_id=artifact_id or "art_stream_123")

        async def fake_update_artifact_state(artifact_id: str, state: dict):
            updated_states.append({"artifact_id": artifact_id, "state": state})
            return SimpleNamespace(artifact_id=artifact_id)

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
            return SimpleNamespace(artifact_id=artifact_id)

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

        result1 = await middleware.process_chunk(f"Before <{artifact_type}>")
        assert result1 == f"Before [artifact:{artifact_type}:art_stream_123]"

        result2 = await middleware.process_chunk(inner_xml)
        assert result2 == ""

        result3 = await middleware.process_chunk(f"</{artifact_type}> after")
        assert result3 == f"[artifact:{artifact_type}:art_stream_123] after"

        assert created and created[0]["state"].get("stream_status") == "in_progress"
        assert created[0]["artifact_type"] == artifact_type
        assert any(s["state"].get("stream_status") == "executing" for s in updated_states)
        assert any(s["state"].get("stream_status") == "complete" for s in updated_states)
        assert updated_contents and updated_contents[0]["artifact_id"] == "art_stream_123"

    @pytest.mark.asyncio
    async def test_non_streaming_artifact_emits_marker_on_close(self, middleware, monkeypatch):
        async def fake_create_artifact(
            conversation_id: str,
            artifact_type: str,
            content: dict,
            created_by_part_id: str,
            artifact_id: str | None = None,
            state: dict | None = None,
        ):
            return SimpleNamespace(artifact_id=artifact_id or "art_plan_123")

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fake_create_artifact,
        )

        result1 = await middleware.process_chunk("Before <draft_plan>")
        assert result1 == "Before "

        result2 = await middleware.process_chunk("<title>Plan</title></draft_plan>")
        assert result2 == "[artifact:draft_plan:art_plan_123]"


class TestUnbufferedTableStreaming:
    """Test that table tags now stream through without middleware buffering."""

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
    @pytest.mark.parametrize("tag", [
        "meetings", "timeline", "kpi",
        "highlight", "code", "json", "quiz", "map",
        "task_list", "task", "cta", "word_cloud", "cite",
    ])
    async def test_content_bearing_tags_buffered(self, middleware, tag):
        """Test that all content-bearing UI tags are buffered correctly."""
        content = f"<{tag}>test content</{tag}>"
        
        # Stream in chunks to test buffering
        result = ""
        for i in range(0, len(content), 5):
            chunk = content[i:i+5]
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
