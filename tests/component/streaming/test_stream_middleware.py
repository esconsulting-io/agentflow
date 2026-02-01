#!/usr/bin/env python3
"""
Stream Middleware Tests

Tests for the XML tag buffering middleware that ensures complete tags
are emitted atomically to prevent partial rendering on the frontend.

Tests cover:
1. Artifact tags (email_draft, meeting_scheduler) - DB-backed
2. UI Component tags (calendar, meetings, charts, etc.) - transient buffering
3. Self-closing tags (table, sparkline, badge, charts)
4. Edge cases (partial tags, buffer limits, malformed XML)
"""

import os
import sys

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
    UI_COMPONENT_TAGS,
    SELF_CLOSING_TAGS,
)


class TestTagRegistries:
    """Test the tag registry configurations."""

    def test_artifact_types_defined(self):
        """Test that artifact types are properly defined."""
        assert "email_draft" in ARTIFACT_TYPES
        assert "meeting_scheduler" in ARTIFACT_TYPES
        assert len(ARTIFACT_TYPES) == 2

    def test_ui_component_tags_defined(self):
        """Test that UI component tags are properly defined."""
        expected_tags = {
            "calendar", "meetings", "table", "highlight", "code", "json",
            "line_chart", "bar_chart", "donut_chart", "sparkline",
            "badge", "timeline", "map", "quiz", "kpi",
            "task_list", "task", "cta", "word_cloud", "cite",
        }
        for tag in expected_tags:
            assert tag in UI_COMPONENT_TAGS, f"Missing UI component tag: {tag}"

    def test_self_closing_tags_defined(self):
        """Test that self-closing tags are properly defined."""
        expected = {"table", "line_chart", "bar_chart", "donut_chart", "sparkline", "badge"}
        assert SELF_CLOSING_TAGS == expected

    def test_all_buffered_tags_is_union(self):
        """Test that ALL_BUFFERED_TAGS is the union of artifact and UI tags."""
        assert ALL_BUFFERED_TAGS == ARTIFACT_TYPES | UI_COMPONENT_TAGS

    def test_no_overlap_between_artifact_and_ui(self):
        """Test that artifact types and UI components don't overlap."""
        overlap = ARTIFACT_TYPES & UI_COMPONENT_TAGS
        assert len(overlap) == 0, f"Unexpected overlap: {overlap}"


class TestPatternMatching:
    """Test the regex patterns for tag detection."""

    def test_tag_open_pattern_matches_simple_tags(self):
        """Test TAG_OPEN_PATTERN matches simple opening tags."""
        test_cases = [
            ("<calendar>", "calendar"),
            ("<meetings>", "meetings"),
            ("<email_draft>", "email_draft"),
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
            '<email_draft id="art_123">',
            '<table data="[...]">',
            '<code language="python">',
            "<calendar type='month'>",
        ]
        for text in test_cases:
            match = TAG_OPEN_PATTERN.search(text)
            assert match is not None, f"Pattern should match: {text}"

    def test_self_closing_pattern(self):
        """Test SELF_CLOSING_PATTERN matches self-closing tags."""
        test_cases = [
            '<table data="[...]" />',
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
            ("some text <cale", "<cale"),
            ("content <email_", "<email_"),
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
    async def test_calendar_tag_buffered_until_complete(self, middleware):
        """Test that calendar tag is buffered until closing tag."""
        # First chunk - opening tag starts buffering
        result1 = await middleware.process_chunk("Here are your meetings: <calendar>")
        assert result1 == "Here are your meetings: "
        assert middleware.in_tag is True
        assert middleware.tag_type == "calendar"

        # Second chunk - still buffering
        result2 = await middleware.process_chunk('{"events": []}')
        assert result2 == ""  # Buffered, not emitted

        # Third chunk - closing tag triggers emission
        result3 = await middleware.process_chunk("</calendar> Done!")
        assert '<calendar>{"events": []}</calendar>' in result3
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
        content = "Text <highlight>Important</highlight> more <calendar>{}</calendar> end"
        
        # Process in chunks
        result = ""
        for i in range(0, len(content), 10):
            chunk = content[i:i+10]
            result += await middleware.process_chunk(chunk)
        result += await middleware.flush()
        
        assert "<highlight>Important</highlight>" in result
        assert "<calendar>{}</calendar>" in result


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
    async def test_table_self_closing(self, middleware):
        """Test self-closing table tag emitted immediately."""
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
    async def test_self_closing_with_content_before(self, middleware):
        """Test self-closing tag with content before it."""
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
        result1 = await middleware.process_chunk("Text ending with <cale")
        assert result1 == "Text ending with "
        assert middleware.buffer == "<cale"

        # Complete the tag
        result2 = await middleware.process_chunk("ndar>{}</calendar>")
        assert "<calendar>{}</calendar>" in result2

    @pytest.mark.asyncio
    async def test_partial_tag_that_isnt_buffered_type(self, middleware):
        """Test partial tag that isn't a known type."""
        # <unknown is not a buffered tag, should eventually emit
        result1 = await middleware.process_chunk("Text <unknown")
        # Partial tag is kept in buffer until we know what it is
        assert "Text " in result1 or middleware.buffer == "<unknown"

    @pytest.mark.asyncio
    async def test_streaming_calendar_character_by_character(self, middleware):
        """Test calendar tag streamed character by character."""
        full_content = "<calendar>{}</calendar>"
        
        accumulated = ""
        for char in full_content:
            result = await middleware.process_chunk(char)
            accumulated += result
        accumulated += await middleware.flush()
        
        assert "<calendar>{}</calendar>" in accumulated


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
        await middleware.process_chunk("<calendar>")
        assert middleware.in_tag is True
        
        # Add content exceeding max buffer
        large_content = "x" * (MAX_BUFFER_SIZE + 1000)
        result = await middleware.process_chunk(large_content)
        
        # Buffer should have been flushed
        assert middleware.in_tag is False
        assert "<calendar>" in result

    @pytest.mark.asyncio
    async def test_flush_incomplete_tag_at_stream_end(self, middleware):
        """Test that incomplete tags are flushed at stream end."""
        await middleware.process_chunk("<calendar>partial content")
        assert middleware.in_tag is True
        
        # Flush at stream end
        result = await middleware.flush()
        assert "<calendar>partial content" in result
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
        result = await middleware.process_chunk("<calendar></calendar>")
        assert result == "<calendar></calendar>"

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
        "calendar", "meetings", "timeline", "kpi",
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
