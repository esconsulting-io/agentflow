#!/usr/bin/env python3
"""
Stream Middleware Tests

Tests for the XML tag buffering middleware that prepares artifact markers,
buffered UI loading shells, and raw passthrough UI tags for the frontend.

Tests cover:
1. Artifact tags (report and transient generic test types) - DB-backed
2. UI Component tags (extension-owned and core charts) - transient buffering
3. Self-closing tags (table, sparkline, badge, charts)
4. Edge cases (partial tags, buffer limits, malformed XML)
"""

import asyncio
import json
import os
import random
import re
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

import pytest

from framework.artifacts.defaults import _DEFAULTS, ArtifactDefault, register_default
from framework.extensions import register_extension_streaming_tags
from framework.extensions.contributions import extension_contribution_registry
from framework.streaming.artifact_middleware import (
    _EXPIRED_CACHE_MSG,
    MAX_BUFFER_SIZE,
    MAX_PARTIAL_CACHE_REF_OPENER_CHARS,
    PARTIAL_TAG_PATTERN,
    SELF_CLOSING_PATTERN,
    ArtifactMiddleware,
    ArtifactService,
    _get_tag_open_pattern,
)
from framework.streaming.artifact_parsers import (
    SELF_CLOSING_TAGS,
    UNBUFFERED_UI_COMPONENT_TAGS,
    get_all_buffered_tags,
    invalidate_artifact_type_caches,
)

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.unit,
]

# Model deltas for `` ref="cr_123456abcdef" />\n\nDone.`` exactly as tiktoken
# o200k_base and cl100k_base tokenize it: a cache-ref tag never arrives whole.
_CACHE_REF_TOKENS = [" ref", '="', "cr", "_", "123", "456", "abcdef", '"', " />\n\n", "Done", "."]


@pytest.fixture(autouse=True)
def _bridge_atomic_artifact_service(monkeypatch):
    """Route atomic context service calls through the legacy fakes in this file.

    Most tests in this module monkeypatch ``create_artifact`` /
    ``update_artifact_content`` directly because that was the old streaming
    persistence seam. Production now uses context-writing variants for terminal
    saves; this bridge keeps each test focused on streaming behavior while
    still exercising the new middleware call sites.
    """

    async def _create_artifact_with_context(**kwargs):
        kwargs.pop("write_context", None)
        return await ArtifactService.create_artifact(**kwargs)

    async def _update_artifact_content_state_with_context(
        *,
        artifact_id: str,
        content: dict,
        state: dict,
        updated_by_part_id: str,
        validate_content: bool = True,
        write_context: bool = True,  # noqa: ARG001
    ):
        artifact = await ArtifactService.update_artifact_content(
            artifact_id=artifact_id,
            content=content,
            updated_by_part_id=updated_by_part_id,
            validate_content=validate_content,
        )
        if artifact is None:
            return None
        if state:
            await ArtifactService.update_artifact_state(artifact_id, state)
            existing_state = getattr(artifact, "state", {}) or {}
            artifact.state = {**existing_state, **state}
        return artifact

    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.create_artifact_with_context",
        _create_artifact_with_context,
    )
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content_state_with_context",
        _update_artifact_content_state_with_context,
    )


def _register_test_artifact(
    type_name: str,
    *,
    supports_streaming: bool = True,
    cache_ref_normalizer=None,
) -> None:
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
                cache_ref_normalizer=cache_ref_normalizer,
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
            ("<report>", "report"),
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
            '<report id="art_123">',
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
            ("some text <customer", "<customer"),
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
    @pytest.mark.parametrize(
        "mode",
        ["plain", "revision", "revision_single", "revision_attributes", "literal_revision", "data_id", "quoted_id"],
    )
    async def test_disallowed_artifact_tag_cannot_claim_a_saved_revision(self, monkeypatch, mode):
        _register_test_artifact("restricted_artifact", supports_streaming=False)
        try:

            async def fail_create_artifact(*_args, **_kwargs):
                raise AssertionError("create_artifact should not be called for disallowed artifacts")

            monkeypatch.setattr(
                "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
                fail_create_artifact,
            )
            monkeypatch.setattr(
                "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
                fail_create_artifact,
            )
            monkeypatch.setattr(
                "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content_state_with_context",
                fail_create_artifact,
            )
            middleware = ArtifactMiddleware(
                conversation_id="conv_test_123",
                message_id="msg_test_456",
                allowed_artifact_types=frozenset({"allowed_artifact"}),
            )

            attribute = {
                "plain": "",
                "revision": ' id="art_existing_123"',
                "revision_single": " id='art_existing_123'",
                "revision_attributes": ' title="Draft" id="art_existing_123"',
                "literal_revision": ' id="art_existing_123"',
                "data_id": ' data-id="art_existing_123"',
                "quoted_id": " title=\"Example id='art_existing_123'\"",
            }[mode]
            xml = f"<restricted_artifact{attribute}><title>Revised draft</title></restricted_artifact>"
            if mode == "literal_revision":
                xml = f"```xml\n{xml}\n```"
            # Providers split the opener and ID across arbitrary deltas.
            chunks = [await middleware.process_chunk(character) for character in xml]
            chunks.append(await middleware.flush())
            result = "".join(chunks)

            if mode.startswith("revision"):
                assert result == ""
                assert middleware.generation_feedback is not None
                assert "not saved" in middleware.generation_feedback
                assert "not assigned" in middleware.generation_feedback
                assert "parent" in middleware.generation_feedback
                assert "Revised draft" not in middleware.generation_feedback
            else:
                assert result == xml
                assert middleware.generation_feedback is None
            assert middleware.in_tag is False
            assert middleware.streamed_artifact_ids == []
        finally:
            _unregister_test_artifact("restricted_artifact")

    @pytest.mark.asyncio
    async def test_allowed_artifact_tag_still_creates(self, monkeypatch):
        _register_test_artifact("allowed_artifact", supports_streaming=False)
        try:
            created: list[dict] = []

            async def fake_create_artifact(**kwargs):
                created.append(kwargs)
                return SimpleNamespace(id="art_allowed_123", content=kwargs["content"], state=kwargs.get("state") or {})

            monkeypatch.setattr(
                "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
                fake_create_artifact,
            )
            middleware = ArtifactMiddleware(
                conversation_id="conv_test_123",
                message_id="msg_test_456",
                allowed_artifact_types=frozenset({"allowed_artifact"}),
            )

            result = await middleware.process_chunk("<allowed_artifact><title>OK</title></allowed_artifact>")

            assert created and created[0]["artifact_type"] == "allowed_artifact"
            assert result == artifact_marker("allowed_artifact", "art_allowed_123", "complete", True)
        finally:
            _unregister_test_artifact("allowed_artifact")

    @pytest.mark.asyncio
    async def test_existing_artifact_ref_is_rendered_outside_authoring_catalog(self, monkeypatch):
        _register_test_artifact("restricted_artifact", supports_streaming=False)
        try:

            async def fake_get_artifact(artifact_id: str):
                return SimpleNamespace(
                    id=artifact_id,
                    conversation_id="conv_test_123",
                    artifact_type="restricted_artifact",
                    content={"title": "Secret"},
                    state={},
                )

            monkeypatch.setattr(
                "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
                fake_get_artifact,
            )
            middleware = ArtifactMiddleware(
                conversation_id="conv_test_123",
                message_id="msg_test_456",
                allowed_artifact_types=frozenset({"allowed_artifact"}),
            )

            result = await middleware.process_chunk('Before <artifact ref="art_secret_123" /> after')

            assert result == (
                f"Before {artifact_marker('restricted_artifact', 'art_secret_123', 'complete', True)} after"
            )
        finally:
            _unregister_test_artifact("restricted_artifact")

    @pytest.mark.asyncio
    async def test_disallowed_artifact_cache_ref_is_not_expanded(self, monkeypatch):
        _register_test_artifact("restricted_artifact", supports_streaming=False)
        try:

            class FailCache:
                async def get(self, *_args, **_kwargs):
                    raise AssertionError("cache should not be fetched for disallowed artifact cache refs")

            monkeypatch.setattr("framework.tools.result_cache.get_result_cache", lambda: FailCache())
            middleware = ArtifactMiddleware(
                conversation_id="conv_test_123",
                message_id="msg_test_456",
                allowed_artifact_types=frozenset({"allowed_artifact"}),
            )

            ref_tag = '<restricted_artifact ref="cr_abcdef123456" />'
            result = await middleware.process_chunk(f"Before {ref_tag} after")

            assert result == "Before  after"
        finally:
            _unregister_test_artifact("restricted_artifact")

    @pytest.mark.asyncio
    async def test_model_authored_non_llm_type_passes_through(self, monkeypatch):
        """A non-LLM-authored type the model hand-writes in prose is never parsed.

        ``Agent._resolve_allowed_artifact_types`` strips
        artifact types declared with ``llm_authored=False`` (podcast_episode, model_council, ...)
        from the allowed set, so such a type is a known artifact yet absent from
        ``allowed_artifact_types``. A fabricated body the model emits in prose
        must pass through as plain text rather than becoming a rendered artifact.
        This fixture stands in for one of those types.
        """
        _register_test_artifact("non_llm_authored_fixture", supports_streaming=False)
        try:

            async def fail_create_artifact(**_kwargs):
                raise AssertionError("create_artifact should not be called for model-authored non-LLM types")

            monkeypatch.setattr(
                "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
                fail_create_artifact,
            )
            middleware = ArtifactMiddleware(
                conversation_id="conv_test_123",
                message_id="msg_test_456",
                allowed_artifact_types=frozenset({"report"}),
            )

            xml = "<non_llm_authored_fixture><verdict>fabricated deliberation</verdict></non_llm_authored_fixture>"
            result = await middleware.process_chunk(xml)

            assert result == xml
            assert middleware.in_tag is False
            assert middleware.streamed_artifact_ids == []
        finally:
            _unregister_test_artifact("non_llm_authored_fixture")

    @pytest.mark.asyncio
    async def test_tool_produced_non_llm_type_still_renders_via_force_streaming(self, monkeypatch):
        """The owning tool's ``force_streaming_artifact_types`` still renders the type.

        Even with ``allowed_artifact_types`` excluding it (matching the resolver),
        the tool-produced artifact must render — the gate only closes the
        model-authored prose path, not the tool output path.
        """
        _register_test_artifact("non_llm_authored_fixture", supports_streaming=False)
        try:
            created: list[dict] = []

            async def fake_create_artifact(**kwargs):
                created.append(kwargs)
                return SimpleNamespace(id="art_forced_123", content=kwargs["content"], state=kwargs.get("state") or {})

            async def fake_update_artifact_content(**kwargs):
                return SimpleNamespace(id=kwargs["artifact_id"], content=kwargs["content"], state={})

            async def fake_update_artifact_state(artifact_id, state):
                return SimpleNamespace(id=artifact_id, content={}, state=state)

            monkeypatch.setattr(
                "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
                fake_create_artifact,
            )
            monkeypatch.setattr(
                "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content",
                fake_update_artifact_content,
            )
            monkeypatch.setattr(
                "framework.streaming.artifact_middleware.ArtifactService.update_artifact_state",
                fake_update_artifact_state,
            )
            middleware = ArtifactMiddleware(
                conversation_id="conv_test_123",
                message_id="msg_test_456",
                allowed_artifact_types=frozenset({"report"}),
                force_streaming_artifact_types={"non_llm_authored_fixture"},
            )

            xml = "<non_llm_authored_fixture><title>OK</title></non_llm_authored_fixture>"
            result = await middleware.process_chunk(xml)

            assert created and created[0]["artifact_type"] == "non_llm_authored_fixture"
            assert artifact_marker("non_llm_authored_fixture", "art_forced_123", "complete", True) in result
        finally:
            _unregister_test_artifact("non_llm_authored_fixture")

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
    @pytest.mark.parametrize("fence", ["```", "~~~"])
    async def test_literal_artifact_tag_inside_fence_passthrough_at_every_chunk_boundary(
        self,
        monkeypatch,
        fence,
    ):
        async def fail_create_artifact(**_kwargs):
            raise AssertionError("create_artifact should not be called for fenced code literals")

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fail_create_artifact,
        )

        content = f"{fence}xml\n<company_news>\n{fence}\nDone."
        for split_at in range(1, len(content)):
            middleware = ArtifactMiddleware(conversation_id="conv_test", message_id="msg_test")
            result = await middleware.process_chunk(content[:split_at])
            result += await middleware.process_chunk(content[split_at:])
            result += await middleware.flush()

            assert result == content, split_at
            assert middleware.in_tag is False

    @pytest.mark.asyncio
    async def test_flush_empty_buffer(self, middleware):
        """Test flushing when buffer is empty."""
        result = await middleware.flush()
        assert result == ""


class TestUIComponentBuffering:
    """Test streaming presentation for buffered UI component tags."""

    @pytest.fixture
    def middleware(self):
        """Create a middleware instance for testing."""
        return ArtifactMiddleware(
            conversation_id="conv_test_123",
            message_id="msg_test_456",
        )

    @pytest.mark.asyncio
    async def test_timeline_tag_buffered_until_complete(self, middleware):
        """Timeline opening tags should emit a visible loading shell before the body is complete."""
        result1 = await middleware.process_chunk("Here is a timeline: <timeline>")
        assert result1 == "Here is a timeline: <timeline>"
        assert middleware.in_tag is True
        assert middleware.tag_type == "timeline"

        result2 = await middleware.process_chunk("step 1")
        assert result2 == ""  # Buffered, not emitted

        result3 = await middleware.process_chunk("</timeline> Done!")
        assert result3 == "step 1</timeline> Done!"
        assert "Done!" in result3
        assert middleware.in_tag is False
        assert result1 + result2 + result3 == "Here is a timeline: <timeline>step 1</timeline> Done!"

    @pytest.mark.asyncio
    async def test_task_list_tag_buffered(self, middleware):
        """Task-list bodies should buffer after the visible opening shell."""
        result1 = await middleware.process_chunk("<task_list>")
        assert result1 == "<task_list>"

        result2 = await middleware.process_chunk('[{"title":"Step 1"}]')
        assert result2 == ""

        result3 = await middleware.process_chunk("</task_list>")
        assert result3 == '[{"title":"Step 1"}]</task_list>'
        assert result1 + result2 + result3 == '<task_list>[{"title":"Step 1"}]</task_list>'

    @pytest.mark.asyncio
    async def test_extension_buffered_tag_uses_registered_stream_contract(self, middleware):
        snapshot = extension_contribution_registry.snapshot()
        try:
            register_extension_streaming_tags("test.ui", buffered_tags=("customer_card",))
            invalidate_artifact_type_caches()

            result1 = await middleware.process_chunk("Before <customer_card>")
            result2 = await middleware.process_chunk('{"title":"Account"}')
            result3 = await middleware.process_chunk("</customer_card> after")

            assert result1 == "Before <customer_card>"
            assert result2 == ""
            assert result3 == '{"title":"Account"}</customer_card> after'
        finally:
            extension_contribution_registry.restore(snapshot)
            invalidate_artifact_type_caches()

    def test_extension_tag_cannot_shadow_an_artifact_type(self):
        snapshot = extension_contribution_registry.snapshot()
        artifact_type = "streaming_collision_artifact"
        try:
            _register_test_artifact(artifact_type)
            register_extension_streaming_tags("test.ui", unbuffered_tags=(artifact_type,))

            with pytest.raises(ValueError, match="reserved tags"):
                get_all_buffered_tags()
        finally:
            extension_contribution_registry.restore(snapshot)
            _unregister_test_artifact(artifact_type)

    @pytest.mark.asyncio
    async def test_highlight_tag_buffered(self, middleware):
        """Highlight bodies should buffer after the visible opening shell."""
        result1 = await middleware.process_chunk("Important: <highlight>")
        assert result1 == "Important: <highlight>"

        result2 = await middleware.process_chunk("Critical info!</highlight>")
        assert result2 == "Critical info!</highlight>"
        assert result1 + result2 == "Important: <highlight>Critical info!</highlight>"

    @pytest.mark.asyncio
    async def test_code_opening_tag_emits_visible_loading_shell(self, middleware):
        result1 = await middleware.process_chunk('Example: <code language="python">')
        assert result1 == 'Example: <code language="python">'

        result2 = await middleware.process_chunk('print("hello")')
        assert result2 == ""

        result3 = await middleware.process_chunk("</code>")
        assert result3 == 'print("hello")</code>'
        assert result1 + result2 + result3 == 'Example: <code language="python">print("hello")</code>'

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
    async def test_chart_self_closing(self, middleware):
        """Test self-closing chart tags."""
        result = await middleware.process_chunk('<line_chart x="a,b" y="1,2" />')
        assert '<line_chart x="a,b" y="1,2" />' in result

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
    async def test_partial_tag_prefix_releases_when_name_stops_being_viable(self, middleware):
        """A prose fragment like '<b ' is not a future '<badge>' opener."""
        result1 = await middleware.process_chunk("This is <b")
        assert result1 == "This is "
        assert middleware.buffer == "<b"

        result2 = await middleware.process_chunk(" old text")

        assert result2 == "<b old text"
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

    @pytest.mark.asyncio
    async def test_partial_open_tag_with_lt_in_attribute_value_does_not_leak(self, middleware):
        """A '<' inside an attribute value is data, not a nested tag.

        The opener must stay held back across chunks instead of being flushed
        as visible raw XML once a '<' arrives before the closing '>'.
        """
        result1 = await middleware.process_chunk('<timeline label="Hi ')
        assert result1 == ""
        assert middleware.buffer == '<timeline label="Hi '

        # '<' arrives inside the still-open attribute quote: must not leak.
        result2 = await middleware.process_chunk("a < b")
        assert result2 == ""
        assert middleware.buffer == '<timeline label="Hi a < b'

        # Quote closes, the real '>' arrives: opener resolves to a tag, never
        # leaking the held-back '<timeline label="Hi a < b' prefix as prose.
        result3 = await middleware.process_chunk('">{}</timeline> done')
        assert result3 == '<timeline label="Hi a < b">{}</timeline> done'
        assert middleware.buffer == ""
        assert middleware.in_tag is False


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
    async def test_buffer_overflow_flushes(self, middleware):
        """Test that exceeding buffer size causes flush."""
        # Start a tag that will never close
        opening = await middleware.process_chunk("<timeline>")
        assert opening == "<timeline>"
        assert middleware.in_tag is True

        # Add content exceeding max buffer
        large_content = "x" * (MAX_BUFFER_SIZE + 1000)
        result = await middleware.process_chunk(large_content)

        # Buffer should have been flushed
        assert middleware.in_tag is False
        assert opening + result == f"<timeline>{large_content}</timeline>"

    @pytest.mark.asyncio
    async def test_close_tag_chunk_that_crosses_buffer_cap_finalizes_artifact(self, middleware, monkeypatch):
        """The runaway-buffer guard must not rescue a valid tag whose closing
        tag arrives in the same chunk that crosses the size cap."""
        _register_test_artifact("large_blob", supports_streaming=False)
        created: list[dict] = []

        async def fake_create_artifact(**kwargs):
            created.append(kwargs)
            return SimpleNamespace(id="art_large_blob_123", content=kwargs["content"], state=kwargs.get("state") or {})

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fake_create_artifact,
        )

        try:
            opening = "<large_blob>"
            json_prefix = '{"content":"'
            first_body = "x" * (MAX_BUFFER_SIZE - len(opening) - len(json_prefix) - 1)
            assert await middleware.process_chunk(opening + json_prefix + first_body) == ""

            result = await middleware.process_chunk('"}</large_blob>')
        finally:
            _unregister_test_artifact("large_blob")

        assert result == artifact_marker(
            artifact_type="large_blob",
            artifact_id="art_large_blob_123",
            stream_status="complete",
            has_renderable_payload=True,
        )
        assert created[0]["content"]["content"].startswith("x")

    @pytest.mark.asyncio
    async def test_flush_incomplete_tag_at_stream_end(self, middleware):
        """Test that incomplete tags are flushed with a synthesized close tag."""
        result1 = await middleware.process_chunk("<timeline>partial content")
        assert result1 == "<timeline>"
        assert middleware.in_tag is True

        # Flush at stream end — the rescue helper appends </timeline> so the
        # emitted XML block is well-formed instead of discarding the opening tag.
        result = await middleware.flush()
        assert result == "partial content</timeline>"
        assert result1 + result == "<timeline>partial content</timeline>"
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

    @pytest.mark.asyncio
    async def test_non_streaming_revision_publishes_saved_content_to_open_panels(self, middleware, monkeypatch):
        type_name = "saved_renderer_fixture"
        _register_test_artifact(type_name, supports_streaming=False)
        existing = SimpleNamespace(
            id="art_delivery_123",
            conversation_id="conv_test_123",
            artifact_type=type_name,
            content={"completion": 0.37},
            state={"stream_status": "complete"},
        )

        async def get_artifact(artifact_id):
            assert artifact_id == existing.id
            return existing

        async def persist_revision(**kwargs):
            existing.content = kwargs["content"]
            existing.state = {**existing.state, **kwargs["state"]}
            return existing

        monkeypatch.setattr(ArtifactService, "get_artifact", get_artifact)
        monkeypatch.setattr(ArtifactService, "update_artifact_content_state_with_context", persist_revision)
        try:
            await middleware.process_chunk(
                f'<{type_name} id="{existing.id}">{{"completion":1,"state":"awaiting sign-off"}}</{type_name}>'
            )
            assert existing.content == {"completion": 1, "state": "awaiting sign-off"}
            updates = middleware.drain_live_stream_payloads()
            assert len(updates) == 1
            assert {
                key: updates[0][key]
                for key in ("type", "artifact_id", "artifact_type", "conversation_id", "content", "state")
            } == {
                "type": "artifact_result_delta",
                "artifact_id": existing.id,
                "artifact_type": type_name,
                "conversation_id": "conv_test_123",
                "content": existing.content,
                "state": {"stream_status": "complete"},
            }
        finally:
            _unregister_test_artifact(type_name)

    def test_stream_status_transition_guard_rejects_regression(self, middleware):
        middleware.tag_type = "draft_plan"
        middleware.active_artifact_id = "art_guard_123"
        middleware.current_artifact_stream_status = "complete"

        with pytest.raises(ValueError, match="Invalid stream_status transition"):
            middleware._assert_stream_status_transition("executing")

    def test_reset_current_tag_state_resets_partial_body_throttle(self, middleware):
        middleware.last_partial_persisted_body_size = 100_000

        middleware._reset_current_tag_state()

        assert middleware.last_partial_persisted_body_size == 0

    @pytest.mark.asyncio
    async def test_partial_artifact_write_background_error_logs_context(self, middleware, monkeypatch):
        async def _raise_unexpected_error(**_kwargs):
            raise OSError("database socket closed")

        warnings: list[tuple[str, dict]] = []

        def _record_warning(message, **kwargs):
            warnings.append((message, kwargs))

        monkeypatch.setattr(ArtifactService, "update_artifact_content", _raise_unexpected_error)
        monkeypatch.setattr("framework.streaming.artifact_middleware.logger.warning", _record_warning)

        task = middleware._schedule_partial_artifact_write(
            artifact_id="art_background_error_123",
            artifact_type="draft_plan",
            content={"title": "Partial"},
        )

        with pytest.raises(OSError):
            await task
        await asyncio.sleep(0)

        assert any(
            kwargs.get("event") == "artifact.partial_update.background_failed"
            and kwargs.get("data", {}).get("artifact_id") == "art_background_error_123"
            and kwargs.get("data", {}).get("error_type") == "OSError"
            for _, kwargs in warnings
        )

    @pytest.mark.asyncio
    async def test_partial_artifact_write_cancellation_is_logged_and_contained(self, middleware, monkeypatch):
        async def _raise_cancelled(**_kwargs):
            raise asyncio.CancelledError("write cancelled")

        warnings: list[str] = []

        monkeypatch.setattr(ArtifactService, "update_artifact_content", _raise_cancelled)
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.logger.warning",
            lambda message, **_kwargs: warnings.append(message),
        )

        await middleware._persist_partial_artifact_update(
            artifact_id="art_cancelled_123",
            artifact_type="draft_plan",
            content={"title": "Partial"},
        )

        assert warnings == ["Failed to persist partial draft_plan payload: write cancelled"]

    @pytest.mark.asyncio
    async def test_cache_ref_artifact_skips_redundant_replay_context(self, middleware, monkeypatch):
        initialized: list[dict] = []
        updated: list[dict] = []

        class _Cache:
            async def get(self, conversation_id: str, cache_id: str):
                assert conversation_id == "conv_test_123"
                assert cache_id == "cr_123456abcdef"
                return {"content": "# Cached report"}

        async def fake_create_artifact(**kwargs):
            initialized.append(kwargs)
            return SimpleNamespace(
                id="art_cache_report_123",
                content=kwargs["content"],
                state=kwargs.get("state") or {},
            )

        async def fake_update_artifact_content_state_with_context(**kwargs):
            updated.append(kwargs)
            return SimpleNamespace(
                id=kwargs["artifact_id"],
                content=kwargs["content"],
                state=kwargs.get("state") or {},
            )

        monkeypatch.setattr("framework.tools.result_cache.get_result_cache", lambda: _Cache())
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fake_create_artifact,
        )
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content_state_with_context",
            fake_update_artifact_content_state_with_context,
        )

        result = await middleware.process_chunk('<report ref="cr_123456abcdef" />')

        assert result == (
            artifact_marker(
                artifact_type="report",
                artifact_id="art_cache_report_123",
                stream_status="in_progress",
                has_renderable_payload=False,
            )
            + artifact_marker(
                artifact_type="report",
                artifact_id="art_cache_report_123",
                stream_status="complete",
                has_renderable_payload=True,
            )
        )
        assert initialized[0]["content"] == {}
        assert initialized[0]["state"] == {"stream_status": "in_progress"}
        assert updated[0]["content"] == {"content": "# Cached report"}
        assert updated[0]["state"]["source_cache_id"] == "cr_123456abcdef"
        assert updated[0]["write_context"] is False

    @pytest.mark.asyncio
    async def test_cache_ref_uses_artifact_owned_normalizer(self, middleware, monkeypatch):
        normalized_inputs: list[dict] = []

        def normalize_cache_result(data: dict) -> dict:
            normalized_inputs.append(data)
            return {"normalized": data["raw"]}

        class _Cache:
            async def get(self, conversation_id: str, cache_id: str):
                assert conversation_id == "conv_test_123"
                assert cache_id == "cr_123456abcdef"
                return {"raw": "value"}

        _register_test_artifact(
            "normalized_cache",
            supports_streaming=False,
            cache_ref_normalizer=normalize_cache_result,
        )
        try:
            monkeypatch.setattr("framework.tools.result_cache.get_result_cache", lambda: _Cache())
            middleware.buffer = '<normalized_cache ref="cr_123456abcdef" />'

            await middleware._expand_cache_refs()

            assert normalized_inputs == [{"raw": "value"}]
            assert middleware.buffer == (
                '<normalized_cache>{"normalized": "value", "_cache_id": "cr_123456abcdef"}</normalized_cache>'
            )
        finally:
            _unregister_test_artifact("normalized_cache")

    @pytest.mark.asyncio
    async def test_existing_cache_ref_artifact_skips_redundant_replay_context(self, middleware, monkeypatch):
        initialized: list[dict] = []
        updated_states: list[dict] = []
        updated: list[dict] = []
        existing = SimpleNamespace(
            id="art_cache_report_123",
            conversation_id="conv_test_123",
            artifact_type="report",
            content={"content": "# Old report"},
            state={},
        )

        class _Cache:
            async def get(self, conversation_id: str, cache_id: str):
                assert conversation_id == "conv_test_123"
                assert cache_id == "cr_123456abcdef"
                return {"content": "# Updated cached report"}

        async def fake_get_artifact(artifact_id: str):
            assert artifact_id == "art_cache_report_123"
            return existing

        async def fake_update_artifact_state(artifact_id: str, state: dict):
            updated_states.append({"artifact_id": artifact_id, "state": state})
            existing.state = state
            return existing

        async def fake_update_artifact_content_state_with_context(**kwargs):
            updated.append(kwargs)
            return SimpleNamespace(
                id=kwargs["artifact_id"],
                content=kwargs["content"],
                state=kwargs.get("state") or {},
            )

        async def fake_create_artifact(**kwargs):
            initialized.append(kwargs)
            return SimpleNamespace(
                id="art_cache_report_123",
                content=kwargs["content"],
                state=kwargs.get("state") or {},
            )

        monkeypatch.setattr("framework.tools.result_cache.get_result_cache", lambda: _Cache())
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            fake_get_artifact,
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
            "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content_state_with_context",
            fake_update_artifact_content_state_with_context,
        )

        result = await middleware.process_chunk('<report id="art_cache_report_123" ref="cr_123456abcdef" />')

        assert result == (
            artifact_marker(
                artifact_type="report",
                artifact_id="art_cache_report_123",
                stream_status="in_progress",
                has_renderable_payload=True,
            )
            + artifact_marker(
                artifact_type="report",
                artifact_id="art_cache_report_123",
                stream_status="complete",
                has_renderable_payload=True,
            )
        )
        assert initialized == []
        assert updated_states == [
            {
                "artifact_id": "art_cache_report_123",
                "state": {"stream_status": "in_progress"},
            }
        ]
        assert updated[0]["content"] == {"content": "# Updated cached report"}
        assert updated[0]["state"]["source_cache_id"] == "cr_123456abcdef"
        assert updated[0]["write_context"] is False

    @pytest.mark.asyncio
    async def test_cache_ref_artifact_passthrough_when_expansion_disabled(self, monkeypatch):
        middleware = ArtifactMiddleware(
            conversation_id="conv_test_123",
            message_id="msg_test_456",
            expand_cache_refs=False,
        )

        class _Cache:
            async def get(self, *_args, **_kwargs):
                raise AssertionError("cache should not be queried")

        monkeypatch.setattr("framework.tools.result_cache.get_result_cache", lambda: _Cache())

        result = await middleware.process_chunk('<report ref="cr_123456abcdef" />')

        assert result == '<report ref="cr_123456abcdef" />'

    @pytest.mark.asyncio
    async def test_malformed_cache_ref_tag_is_dropped_without_lookup(self, middleware, monkeypatch):
        class _Cache:
            async def get(self, *_args, **_kwargs):
                raise AssertionError("cache should not be queried")

        monkeypatch.setattr("framework.tools.result_cache.get_result_cache", lambda: _Cache())

        result = await middleware.process_chunk('Before <report ref="cr_bad/../id" /> after.')

        assert result == "Before  after."

    @pytest.mark.asyncio
    async def test_table_cache_ref_renders_rows(self, middleware, monkeypatch):
        class _Cache:
            async def get_items(self, *_args, **_kwargs):
                return [{"account": "Acme"}]

        monkeypatch.setattr("framework.tools.result_cache.get_result_cache", lambda: _Cache())

        result = await middleware.process_chunk('<table ref="cr_123456abcdef" />')

        assert "<table" in result and "Acme" in result
        assert "no longer available" not in result
        assert "not a single table" not in result

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "chunks",
        [
            ["Here are the records:\n\n", "<table", ' ref="', "cr_123456abcdef", '"', " />"],
            ['Here are the records:\n\n<table ref="cr_123456abcdef"', " />"],
            ["Here are the records:\n\n", "<table ", "re", 'f="cr_123456', 'abcdef" />\n\nTwo accounts', " matched."],
        ],
        ids=["token_deltas", "split_before_self_close", "followed_by_prose"],
    )
    async def test_table_cache_ref_expands_when_split_across_deltas(self, middleware, monkeypatch, chunks):
        class _Cache:
            async def get_items(self, *_args, **_kwargs):
                return [{"account": "Acme"}]

        monkeypatch.setattr("framework.tools.result_cache.get_result_cache", lambda: _Cache())

        result = "".join([await middleware.process_chunk(chunk) for chunk in chunks]) + await middleware.flush()

        assert "<table data='" in result and "Acme" in result
        assert 'ref="cr_123456abcdef"' not in result
        assert result.startswith("Here are the records:\n\n")
        if "matched" in chunks[-1]:
            assert result.endswith("\n\nTwo accounts matched.")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tag", "chunks"),
        [
            # Tokenizers split every chart tag name; ``<table`` is a single token.
            ("line_chart", ["Trend", ":\n\n", "<", "line", "_chart", *_CACHE_REF_TOKENS]),
            ("bar_chart", ["Trend", ":\n\n", "<", "bar", "_chart", *_CACHE_REF_TOKENS]),
            ("donut_chart", ["Trend", ":\n\n", "<", "don", "ut", "_chart", *_CACHE_REF_TOKENS]),
            ("sparkline", ["Trend", ":\n\n", "<s", "park", "line", *_CACHE_REF_TOKENS]),
            ("sparkline", ["T", "rend", ":\n\n", "<", "spark", "line", *_CACHE_REF_TOKENS]),
            ("table", ["Rows", ":\n\n", "<table", *_CACHE_REF_TOKENS]),
        ],
        ids=["line_chart", "bar_chart", "donut_chart", "sparkline_o200k", "sparkline_cl100k", "table"],
    )
    async def test_cache_ref_expands_across_real_token_boundaries(self, middleware, monkeypatch, tag, chunks):
        class _Cache:
            async def get(self, *_args, **_kwargs):
                return {"x": ["Jan", "Feb"], "y": [10, 20]}

            async def get_items(self, *_args, **_kwargs):
                return [{"account": "Acme"}]

        monkeypatch.setattr("framework.tools.result_cache.get_result_cache", lambda: _Cache())
        if tag == "table":
            expanded = """<table data='[{"account": "Acme"}]' />"""
        else:
            expanded = f'<{tag}>{{"x": ["Jan", "Feb"], "y": [10, 20]}}</{tag}>'

        result = "".join([await middleware.process_chunk(chunk) for chunk in chunks]) + await middleware.flush()

        assert result == "".join(chunks).replace(f'<{tag} ref="cr_123456abcdef" />', expanded)
        assert expanded in result

    @pytest.mark.asyncio
    async def test_unclosed_cache_ref_opener_releases_following_prose(self, middleware):
        chunks = ["Rows:\n", "<table", ' ref="cr_123456abcdef"', "\n\nTwo accounts", " matched."]

        results = [await middleware.process_chunk(chunk) for chunk in chunks]

        assert results == ["Rows:\n", "", "", '<table ref="cr_123456abcdef"\n\nTwo accounts', " matched."]
        assert await middleware.flush() == ""

    @pytest.mark.asyncio
    async def test_unclosed_cache_ref_attribute_value_is_released_at_cap(self, middleware):
        # A bounded hold keeps each per-delta viability re-match O(cap), not O(stream).
        opener = '<table ref="cr_123456abcdef" title="'
        prose = "an attribute value that never closes " * 40
        deltas = [opener] + [prose[i : i + 4] for i in range(0, len(prose), 4)]

        emitted = []
        for delta in deltas:
            emitted.append(await middleware.process_chunk(delta))
            assert len(middleware.buffer) <= MAX_PARTIAL_CACHE_REF_OPENER_CHARS

        assert "".join(emitted) + await middleware.flush() == opener + prose

    @pytest.mark.asyncio
    async def test_cache_ref_data_backtick_does_not_hide_later_tags(self, middleware, monkeypatch):
        class _Cache:
            async def get_items(self, *_args, **_kwargs):
                return [{"code": "`x"}]

        monkeypatch.setattr("framework.tools.result_cache.get_result_cache", lambda: _Cache())

        expanded = await middleware.process_chunk('Rows: <table ref="cr_123456abcdef" />\n')
        opener = await middleware.process_chunk("<timeline>")
        body = await middleware.process_chunk('[{"title":"a"}]')

        assert expanded == """Rows: <table data='[{"code": "\\u0060x"}]' />\n"""
        # A literal backtick would open an inline code span, and <timeline> would stream as text.
        assert (opener, body, middleware.in_tag) == ("<timeline>", "", True)

    @pytest.mark.asyncio
    async def test_table_cache_ref_non_tabular_is_not_reported_as_expired(self, middleware, monkeypatch):
        from framework.tools.result_cache import ITEMS_NOT_TABULAR

        class _Cache:
            async def get_items(self, *_args, **_kwargs):
                return ITEMS_NOT_TABULAR

        monkeypatch.setattr("framework.tools.result_cache.get_result_cache", lambda: _Cache())

        result = await middleware.process_chunk('<table ref="cr_123456abcdef" />')

        assert "not a single table" in result
        assert "no longer available" not in result

    @pytest.mark.asyncio
    async def test_table_cache_ref_missing_row_reports_expired(self, middleware, monkeypatch):
        class _Cache:
            async def get_items(self, *_args, **_kwargs):
                return None

        monkeypatch.setattr("framework.tools.result_cache.get_result_cache", lambda: _Cache())

        result = await middleware.process_chunk('<table ref="cr_123456abcdef" />')

        assert "no longer available" in result
        assert "not a single table" not in result

    @pytest.mark.asyncio
    async def test_chart_cache_ref_missing_row_reports_expired_when_split(self, middleware, monkeypatch):
        class _Cache:
            async def get(self, *_args, **_kwargs):
                return None

        monkeypatch.setattr("framework.tools.result_cache.get_result_cache", lambda: _Cache())
        chunks = ["Trend", ":\n\n", "<", "line", "_chart", *_CACHE_REF_TOKENS]

        result = "".join([await middleware.process_chunk(chunk) for chunk in chunks]) + await middleware.flush()

        assert result == f"Trend:\n\n{_EXPIRED_CACHE_MSG.format(cache_id='cr_123456abcdef')}\n\nDone."

    @pytest.mark.asyncio
    async def test_emit_streaming_artifact_marker_skips_when_active_id_exists(
        self,
        middleware,
        monkeypatch,
    ):
        middleware.tag_type = "report"
        middleware.active_artifact_id = "art_existing_123"

        async def fail_create_artifact(**_kwargs):
            raise AssertionError("create_artifact should not be called")

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            fail_create_artifact,
        )

        marker = await middleware._emit_streaming_artifact_marker_if_needed("<report>")
        assert marker == ""

    @pytest.mark.asyncio
    async def test_streaming_artifact_id_from_other_conversation_creates_fresh_artifact(
        self,
        middleware,
        monkeypatch,
    ):
        middleware.tag_type = "report"
        updated_states = []
        created = []

        async def fake_get_artifact(artifact_id: str):
            return SimpleNamespace(
                id=artifact_id,
                conversation_id="conv_other",
                artifact_type="report",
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
            validate_content: bool = True,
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

        marker = await middleware._emit_streaming_artifact_marker_if_needed('<report id="art_foreign_123">')

        assert marker == artifact_marker(
            artifact_type="report",
            artifact_id="art_fresh_123",
            stream_status="in_progress",
            has_renderable_payload=False,
        )
        assert updated_states == []
        assert created == [
            {
                "conversation_id": "conv_test_123",
                "artifact_type": "report",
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
        middleware.tag_type = "report"
        updated_contents = []
        created = []

        async def fake_get_artifact(artifact_id: str):
            return SimpleNamespace(
                id=artifact_id,
                conversation_id="conv_other",
                artifact_type="report",
                state={"stream_status": "complete"},
            )

        async def fake_update_artifact_content(
            *,
            artifact_id: str,
            content: dict,
            updated_by_part_id: str,
            validate_content: bool = True,
            bump_conversation_activity: bool = True,  # noqa: ARG001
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
            validate_content: bool = True,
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

        marker = await middleware._create_or_update_artifact(
            '<report id="art_foreign_123"><title>Safe copy</title><content>Body</content></report>'
        )

        assert marker == artifact_marker(
            artifact_type="report",
            artifact_id="art_fresh_close_123",
            stream_status="complete",
            has_renderable_payload=True,
        )
        assert updated_contents == []
        assert created == [
            {
                "conversation_id": "conv_test_123",
                "artifact_type": "report",
                "content": {"title": "Safe copy", "content": "Body"},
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
        middleware.tag_type = "report"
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
            validate_content: bool = True,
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

        marker = await middleware._create_or_update_artifact(
            '<report id="art_user_supplied_xyz"><title>Preserved id</title><content>Body</content></report>'
        )

        assert marker == artifact_marker(
            artifact_type="report",
            artifact_id="art_user_supplied_xyz",
            stream_status="complete",
            has_renderable_payload=True,
        )
        assert created == [
            {
                "conversation_id": "conv_test_123",
                "artifact_type": "report",
                "content": {"title": "Preserved id", "content": "Body"},
                "artifact_id": "art_user_supplied_xyz",
                "state": {"stream_status": "complete"},
            }
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "artifact_type, inner_xml",
        [
            ("report", "<title>Quarterly update</title><content>Results</content>"),
            ("test_streaming_document", "<title>Pipeline Review</title>"),
        ],
    )
    async def test_streaming_artifact_emits_marker_before_close(
        self,
        middleware,
        monkeypatch,
        artifact_type,
        inner_xml,
    ):
        registered_test_type = artifact_type == "test_streaming_document"
        if registered_test_type:
            _register_test_artifact(artifact_type)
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
            validate_content: bool = True,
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
            validate_content: bool = True,
            bump_conversation_activity: bool = True,  # noqa: ARG001
        ):
            updated_contents.append(
                {
                    "artifact_id": artifact_id,
                    "content": content,
                    "updated_by_part_id": updated_by_part_id,
                }
            )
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

        try:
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
        finally:
            if registered_test_type:
                _unregister_test_artifact(artifact_type)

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
            validate_content: bool = True,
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
            validate_content: bool = True,
            bump_conversation_activity: bool = True,  # noqa: ARG001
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
            "Before <report><title>Quarterly update</title><content>Results</content></report> after"
        )

        assert output == (
            "Before "
            + artifact_marker(
                artifact_type="report",
                artifact_id="art_single_chunk_123",
                stream_status="in_progress",
                has_renderable_payload=False,
            )
            + artifact_marker(
                artifact_type="report",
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
            validate_content: bool = True,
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

        start = await middleware.process_chunk("Before <report>")
        assert start == (
            "Before "
            + artifact_marker(
                artifact_type="report",
                artifact_id="art_incomplete_flush_123",
                stream_status="in_progress",
                has_renderable_payload=False,
            )
        )

        partial = await middleware.process_chunk("<title>Half written")
        assert partial == ""

        flushed = await middleware.flush()
        assert flushed == artifact_marker(
            artifact_type="report",
            artifact_id="art_incomplete_flush_123",
            stream_status="error",
            has_renderable_payload=False,
        )
        assert "Half written" not in flushed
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
            validate_content: bool = True,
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

        start = await middleware.process_chunk("Before <report>")
        assert start == (
            "Before "
            + artifact_marker(
                artifact_type="report",
                artifact_id="art_overflow_123",
                stream_status="in_progress",
                has_renderable_payload=False,
            )
        )

        overflow = await middleware.process_chunk("x" * 80)
        assert overflow == artifact_marker(
            artifact_type="report",
            artifact_id="art_overflow_123",
            stream_status="error",
            has_renderable_payload=False,
        )
        assert "x" not in overflow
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
            validate_content: bool = True,
        ):
            created_states.append(state or {})
            if len(created_states) == 1:
                raise RuntimeError("transient initialization failure")
            return SimpleNamespace(id=artifact_id or "art_fallback_123", content=content, state=state or {})

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
            flaky_create_artifact,
        )

        open_result = await middleware.process_chunk("Before <report>")
        assert open_result == "Before "

        close_result = await middleware.process_chunk(
            "<title>Quarterly update</title><content>Results</content></report> after"
        )
        assert close_result == (
            artifact_marker(
                artifact_type="report",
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
            validate_content: bool = True,
        ):
            return SimpleNamespace(id=artifact_id or "art_account_123", content=content, state=state or {})

        async def fake_update_artifact_state(artifact_id: str, state: dict):
            return SimpleNamespace(id=artifact_id)

        async def fake_update_artifact_content(
            *,
            artifact_id: str,
            content: dict,
            updated_by_part_id: str,
            validate_content: bool = True,
            bump_conversation_activity: bool = True,  # noqa: ARG001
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
        # ``<tab`` could still become ``<table ref="cr_…" />``, which expands only
        # when the whole tag is buffered, so the prefix waits one delta. Once the
        # opener turns out to be ``<table data=`` it is released unchanged.
        chunk1 = "Before <tab"
        chunk2 = 'le data="[]" /> after'

        result1 = await middleware.process_chunk(chunk1)
        result2 = await middleware.process_chunk(chunk2)

        assert result1 == "Before "
        assert result1 + result2 == chunk1 + chunk2
        assert middleware.buffer == ""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "opener",
        ['<table ref="art_12', "<table ref=cr_12", '<table ref="cr_XYZ', '<table ref="cr_123456abcdef0'],
        ids=["artifact_id", "unquoted", "non_hex_id", "id_too_long"],
    )
    async def test_opener_that_cannot_become_cache_ref_is_released_immediately(self, middleware, opener):
        assert await middleware.process_chunk(f"Before {opener}") == f"Before {opener}"
        assert middleware.buffer == ""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "chunks",
        [
            ["Trend:\n", "<line", "_chart", ' ref="cr_123456abcdef"', "\n\nDone"],
            ["Wrap it in an HTML ", "<table"],
            ["Wrap it in an HTML ", "<tab"],
        ],
        ids=["unclosed_ref_then_word", "bare_table", "table_prefix"],
    )
    async def test_stream_end_releases_held_unbuffered_opener(self, middleware, chunks):
        result = "".join([await middleware.process_chunk(chunk) for chunk in chunks]) + await middleware.flush()

        assert result == "".join(chunks)
        assert middleware.buffer == ""

    @pytest.mark.asyncio
    async def test_partial_disambiguated_buffered_prefix_passes_through_without_waiting_for_close(self, middleware):
        result1 = await middleware.process_chunk("Before <draft_p")
        result2 = await middleware.process_chunk("x visible text")

        assert result1 == "Before "
        assert result2 == "<draft_px visible text"

    @pytest.mark.asyncio
    async def test_partial_line_chart_chunks_pass_through(self, middleware):
        chunk1 = 'Before <line_chart x="Jan,Feb" y="10,20'
        chunk2 = ',30" theme="modern" /> after'

        result1 = await middleware.process_chunk(chunk1)
        result2 = await middleware.process_chunk(chunk2)

        assert result1 == chunk1
        assert result2 == chunk2

    @pytest.mark.asyncio
    async def test_extension_unbuffered_tag_chunks_pass_through(self, middleware):
        snapshot = extension_contribution_registry.snapshot()
        try:
            register_extension_streaming_tags("test.ui", unbuffered_tags=("customer_feed",))
            invalidate_artifact_type_caches()
            chunk1 = 'Before <customer_feed>[{"id":"item_1"'
            chunk2 = ',{"id":"item_2"}]</customer_feed> after'

            result1 = await middleware.process_chunk(chunk1)
            result2 = await middleware.process_chunk(chunk2)

            assert result1 == chunk1
            assert result2 == chunk2
        finally:
            extension_contribution_registry.restore(snapshot)
            invalidate_artifact_type_caches()

    @pytest.mark.asyncio
    async def test_extension_unbuffered_tag_cache_ref_expands_when_split(self, middleware, monkeypatch):
        class _Cache:
            async def get(self, *_args, **_kwargs):
                return {"items": [{"id": "item_1"}]}

        monkeypatch.setattr("framework.tools.result_cache.get_result_cache", lambda: _Cache())
        snapshot = extension_contribution_registry.snapshot()
        try:
            register_extension_streaming_tags("test.ui", unbuffered_tags=("customer_feed",))
            invalidate_artifact_type_caches()
            chunks = ["Feed:\n", "<customer", "_feed", ' ref="cr_123456abcdef"', " />", " after"]

            result = "".join([await middleware.process_chunk(chunk) for chunk in chunks]) + await middleware.flush()

            assert result == 'Feed:\n<customer_feed>{"items": [{"id": "item_1"}]}</customer_feed> after'
        finally:
            extension_contribution_registry.restore(snapshot)
            invalidate_artifact_type_caches()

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
            validate_content: bool = True,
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
            '<draft_plan>{"version":1,'
            '"title":"Pipeline plan","steps":['
            '{"id":"step_1","content":"Step 1","status":"pending","order":0},'
            '{"id":"step_2","content":"Step 2","status":"pending","order":1}'
            "]}</draft_plan> "
            "after <table data='[]' />."
        )

        async def run_stream(split_points: list[int]) -> str:
            middleware = ArtifactMiddleware(
                conversation_id="conv_test_123",
                message_id="msg_test_456",
                force_streaming_artifact_types={"draft_plan"},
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
                validate_content: bool = True,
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
                validate_content: bool = True,
                bump_conversation_activity: bool = True,  # noqa: ARG001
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


def _streaming_artifact_fakes(monkeypatch, *, artifact_id: str) -> dict:
    """Install in-memory ``ArtifactService`` fakes for a streaming artifact.

    Returns a capture dict with the persisted content and every state update
    so tests can assert the artifact reaches a terminal state.
    """
    captured: dict = {"content_updates": [], "state_updates": [], "final_content": None}

    async def fake_create_artifact(
        *,
        conversation_id: str,
        artifact_type: str,
        content: dict,
        created_by_part_id: str,
        artifact_id: str | None = None,
        state: dict | None = None,
        validate_content: bool = True,
    ):
        return SimpleNamespace(id=artifact_id or captured["artifact_id"], content=content, state=state or {})

    async def fake_update_artifact_content(
        *,
        artifact_id: str,
        content: dict,
        updated_by_part_id: str,
        validate_content: bool = True,
        bump_conversation_activity: bool = True,  # noqa: ARG001
    ):
        captured["content_updates"].append({"artifact_id": artifact_id, "content": content})
        captured["final_content"] = content
        return SimpleNamespace(id=artifact_id, content=content, state={})

    async def fake_update_artifact_state(artifact_id: str, state: dict):
        captured["state_updates"].append({"artifact_id": artifact_id, "state": state})
        return SimpleNamespace(id=artifact_id, state=state)

    captured["artifact_id"] = artifact_id
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.create_artifact",
        fake_create_artifact,
    )
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content",
        fake_update_artifact_content,
    )
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.update_artifact_state",
        fake_update_artifact_state,
    )
    return captured


class TestArtifactHotPathFixes:
    """Regression coverage for the audited chat-hot-path artifact bugs.

    C1 — close-tag scan must be sub-quadratic over a token-streamed large
         artifact (no O(n^2) per-delta whole-buffer rescan).
    C3 — the non-tag (partial-tag hold-back) path must enforce the same
         buffer-size cap as the in-tag path, flushing as raw visible text.
    H1 — a backtick/fence inside a buffered component payload must not flip
         global markdown-fence state and silently drop later artifacts.
    """

    @pytest.fixture
    def middleware(self):
        return ArtifactMiddleware(
            conversation_id="conv_hotpath_123",
            message_id="msg_hotpath_456",
        )

    def _instrument_close_scan(self, middleware) -> dict:
        """Wrap ``_find_closing_tag`` to total the chars scanned per delta.

        Each call scans ``len(buffer) - _close_scan_start`` chars. With the
        offset fix this sums to O(total bytes); a from-zero rescan every delta
        would sum to ~O(total^2 / 2).
        """
        stats = {"total_scanned": 0, "calls": 0}
        original = middleware._find_closing_tag

        def _wrapped(closing_tag: str) -> int:
            start = min(middleware._close_scan_start, len(middleware.buffer))
            stats["total_scanned"] += max(0, len(middleware.buffer) - start)
            stats["calls"] += 1
            return original(closing_tag)

        middleware._find_closing_tag = _wrapped
        return stats

    @pytest.mark.asyncio
    async def test_c1_large_magazine_streamed_token_by_token_is_subquadratic(
        self,
        middleware,
        monkeypatch,
    ):
        """A ~40KB <magazine> streamed in 1-6 char deltas is emitted intact
        with sub-quadratic close-scan work."""
        captured = _streaming_artifact_fakes(monkeypatch, artifact_id="art_mag_c1")
        stats = self._instrument_close_scan(middleware)

        body = "<section>" + ("Magazine body content. " * 1800) + "</section>"
        full = f"<magazine>{body}</magazine>"
        assert len(full) > 40 * 1024, f"fixture too small: {len(full)} bytes"

        outputs: list[str] = []
        pos = 0
        rng = random.Random(1234)
        while pos < len(full):
            step = rng.randint(1, 6)
            outputs.append(await middleware.process_chunk(full[pos : pos + step]))
            pos += step
        outputs.append(await middleware.flush())
        emitted = "".join(outputs)

        # Artifact reached terminal complete with the full body persisted.
        assert middleware.in_tag is False
        assert captured["final_content"] is not None
        persisted = json.dumps(captured["final_content"])
        assert "Magazine body content." in persisted
        complete_marker = artifact_marker(
            artifact_type="magazine",
            artifact_id="art_mag_c1",
            stream_status="complete",
            has_renderable_payload=True,
        )
        assert complete_marker in emitted
        # No raw XML leaks to the client — markers replace the tag.
        assert "<magazine>" not in emitted
        assert "</magazine>" not in emitted

        # Sub-quadratic proof: from-zero rescan every delta would scan
        # ~ len^2 / 2 chars. The offset scan stays within a small constant
        # multiple of the buffer length.
        n = len(full)
        naive_quadratic = (n * n) // 2
        assert stats["calls"] > 1000, "fixture should produce thousands of deltas"
        assert stats["total_scanned"] < 8 * n, (
            f"close-scan not sub-quadratic: scanned {stats['total_scanned']} chars "
            f"for a {n}-char artifact across {stats['calls']} deltas "
            f"(naive from-zero rescan would be ~{naive_quadratic})"
        )

    @pytest.mark.asyncio
    async def test_c1_small_artifact_correctness(self, middleware, monkeypatch):
        """Small streaming artifact still emits a terminal marker intact."""
        captured = _streaming_artifact_fakes(monkeypatch, artifact_id="art_mag_small")
        full = "<magazine><section>Tiny</section></magazine>"
        out = "".join([await middleware.process_chunk(c) for c in full]) + await middleware.flush()

        assert middleware.in_tag is False
        assert (
            artifact_marker(
                artifact_type="magazine",
                artifact_id="art_mag_small",
                stream_status="complete",
                has_renderable_payload=True,
            )
            in out
        )
        assert "Tiny" in json.dumps(captured["final_content"])

    @pytest.mark.asyncio
    async def test_c1_close_tag_split_across_two_deltas(self, middleware, monkeypatch):
        """The offset scan must still detect a close tag split across deltas."""
        _streaming_artifact_fakes(monkeypatch, artifact_id="art_mag_split")
        await middleware.process_chunk("<magazine><section>Body text here</section>")
        # Close tag arrives split: '</maga' then 'zine>'.
        await middleware.process_chunk("</maga")
        assert middleware.in_tag is True
        out = await middleware.process_chunk("zine>")

        assert middleware.in_tag is False
        assert (
            artifact_marker(
                artifact_type="magazine",
                artifact_id="art_mag_split",
                stream_status="complete",
                has_renderable_payload=True,
            )
            in out
        )

    @pytest.mark.asyncio
    async def test_c1_pending_partial_open_tag_skips_regex_stack(self, middleware, monkeypatch):
        """Once a partial opener is held, later attr bytes only scan the suffix."""
        assert await middleware.process_chunk('Before <report title="') == "Before "

        calls = {"cache": 0, "artifact": 0, "match": 0}

        async def _expand_cache_refs():
            calls["cache"] += 1

        async def _resolve_artifact_refs():
            calls["artifact"] += 1

        def _find_first_match_outside_markdown_code(pattern):
            calls["match"] += 1
            return pattern.search(middleware.buffer)

        monkeypatch.setattr(middleware, "_expand_cache_refs", _expand_cache_refs)
        monkeypatch.setattr(middleware, "_resolve_artifact_refs", _resolve_artifact_refs)
        monkeypatch.setattr(
            middleware,
            "_find_first_match_outside_markdown_code",
            _find_first_match_outside_markdown_code,
        )

        for _ in range(100):
            assert await middleware.process_chunk("x" * 32) == ""

        assert calls == {"cache": 0, "artifact": 0, "match": 0}
        assert middleware.buffer.startswith("<report")

    @pytest.mark.asyncio
    async def test_c1_held_partial_opener_delimiter_scan_is_subquadratic(self, middleware):
        """A long attribute value streamed across many deltas must not rescan
        the whole held-back opener from index 1 each chunk.

        ``_pending_partial_tag_is_waiting`` runs the delimiter scan on every
        chunk while the opener is held. A from-index-1 rescan each delta sums to
        ~O(total^2 / 2); the persisted scan offset keeps it O(total). Total work
        is measured by counting every character the scan actually reads from the
        buffer (a from-index-1 rescan would read the whole growing opener each
        delta, exposing the quadratic blowup).
        """
        reads = {"chars": 0}

        class _CountingStr(str):
            def __getitem__(self, key):
                if isinstance(key, int):
                    reads["chars"] += 1
                return str.__getitem__(self, key)

        original_find = middleware._find_tag_delimiters

        def _counting_find(start: int) -> tuple[int, int]:
            saved = middleware.buffer
            middleware.buffer = _CountingStr(saved)
            try:
                return original_find(start)
            finally:
                middleware.buffer = saved

        middleware._find_tag_delimiters = _counting_find

        # Open a buffered-tag opener with an attribute quote that never closes
        # until the very end, so the opener stays held back the whole time.
        assert await middleware.process_chunk('<timeline label="') == ""
        assert middleware.buffer == '<timeline label="'

        # Stream a long attribute value in small deltas. Each delta must only
        # read the freshly-appended bytes, not the whole growing opener.
        deltas = 800
        for _ in range(deltas):
            assert await middleware.process_chunk("data, " * 4) == ""

        # The opener resolves once the quote and '>' arrive: nothing leaked.
        out = await middleware.process_chunk('">{}</timeline> done')
        assert out.startswith("<timeline label=")
        assert out.endswith("</timeline> done")
        assert middleware.buffer == ""

        n = len(out)
        naive_quadratic = (n * n) // 2
        assert reads["chars"] < 8 * n, (
            f"delimiter scan not sub-quadratic: read {reads['chars']} chars "
            f"for a {n}-char opener across {deltas} deltas "
            f"(naive from-index-1 rescan would be ~{naive_quadratic})"
        )

    @pytest.mark.asyncio
    async def test_c3_non_tag_path_overflow_flushes_as_visible_text(
        self,
        middleware,
        monkeypatch,
    ):
        """The partial-tag hold-back path must enforce MAX_BUFFER_SIZE and
        flush as raw visible text instead of growing unbounded."""
        monkeypatch.setattr("framework.streaming.artifact_middleware.MAX_BUFFER_SIZE", 256)

        # A lone '<' is held back as a possible partial tag start. Without a
        # cap on the non-tag path this buffer would grow without bound.
        held = "<" + ("x" * 400)
        result = await middleware.process_chunk(held)

        assert middleware.in_tag is False
        # Buffer is flushed as raw visible text (not silently retained).
        assert result == held
        assert middleware.buffer == ""

    @pytest.mark.asyncio
    async def test_c3_oversized_single_chunk_complete_artifact_is_parsed_not_flushed_raw(
        self,
        middleware,
        monkeypatch,
    ):
        """A single chunk carrying a fully-formed but >MAX_BUFFER_SIZE artifact
        must be parsed into the artifact, not flushed raw.

        Buffer-cap enforcement runs before open-tag detection in the buggy
        ordering, so an oversized one-shot ``<magazine>...</magazine>`` was
        classified as a non-tag overflow and the raw XML leaked to the wire
        instead of becoming a marker.
        """
        captured = _streaming_artifact_fakes(monkeypatch, artifact_id="art_c3_oneshot")
        monkeypatch.setattr("framework.streaming.artifact_middleware.MAX_BUFFER_SIZE", 256)

        body = "Magazine body content. " * 40  # ~960 bytes > 256-byte cap
        full = f"<magazine><section>{body}</section></magazine>"
        assert len(full) > 256

        out = await middleware.process_chunk(full)

        assert middleware.in_tag is False
        # Parsed into a terminal artifact marker — raw XML must not leak.
        assert (
            artifact_marker(
                artifact_type="magazine",
                artifact_id="art_c3_oneshot",
                stream_status="complete",
                has_renderable_payload=True,
            )
            in out
        )
        assert "<magazine>" not in out
        assert "</magazine>" not in out
        assert captured["final_content"] is not None
        assert "Magazine body content." in json.dumps(captured["final_content"])

    @pytest.mark.asyncio
    async def test_c3_overflow_does_not_leak_held_back_partial_tag_prefix(
        self,
        middleware,
        monkeypatch,
    ):
        """A never-resolving partial-tag opener that blows the cap must be
        released as visible prose instead of silently dropped.

        ``_should_buffer_partial_tag`` holds back ``<report ...`` while the
        ``>`` is awaited. If the attribute run grows past MAX_BUFFER_SIZE with
        no ``>``/``<``, the buffer cap should still preserve the model's text
        rather than swallowing it.
        """
        monkeypatch.setattr("framework.streaming.artifact_middleware.MAX_BUFFER_SIZE", 256)

        prose = "Here is your report: "
        # Plausible buffered-tag opener (`report` is a real buffered tag)
        # whose attribute run never terminates — no '>' and no '<'.
        partial_open = '<report foo="' + ("a" * 400)
        out = await middleware.process_chunk(prose + partial_open)

        assert middleware.in_tag is False
        assert prose in out
        assert partial_open in out
        # Buffer is bounded (not silently retained, not unbounded).
        assert middleware.buffer == ""

    @pytest.mark.asyncio
    async def test_c3_cap_enforced_on_both_paths(self, middleware, monkeypatch):
        """MAX_BUFFER_SIZE is enforced for the tag path (rescue) and the
        non-tag path (raw flush) from one source of truth."""
        captured = _streaming_artifact_fakes(monkeypatch, artifact_id="art_overflow_both")
        monkeypatch.setattr("framework.streaming.artifact_middleware.MAX_BUFFER_SIZE", 64)

        # Non-tag path: prose past the cap flushes raw.
        prose = "y" * 200
        assert await middleware.process_chunk(prose) == prose
        assert middleware.in_tag is False

        # Tag path: an unclosed streaming artifact past the cap is rescued to
        # a terminal error (existing in-tag safeguard, now shared).
        await middleware.process_chunk("<report>")
        overflow = await middleware.process_chunk("z" * 200)
        assert middleware.in_tag is False
        assert (
            artifact_marker(
                artifact_type="report",
                artifact_id="art_overflow_both",
                stream_status="error",
                has_renderable_payload=False,
            )
            in overflow
        )
        assert any(s["state"].get("stream_status") == "error" for s in captured["state_updates"])

    @pytest.mark.asyncio
    async def test_h1_backtick_in_code_component_does_not_drop_later_artifact(
        self,
        middleware,
        monkeypatch,
    ):
        """A <code> payload containing a ``` fence must not flip global
        markdown-fence parity and silently drop a later real <report>."""
        captured = _streaming_artifact_fakes(monkeypatch, artifact_id="art_after_code")

        # A buffered <code> component whose body contains a triple-backtick
        # fence and an odd number of backtick runs. Pre-fix this flipped
        # ``in_fenced_code_block`` so everything after looked "inside code".
        code_block = '<code language="md">Use ```bash\\nls\\n``` and a stray ` tick</code>'
        out_code = await middleware.process_chunk(code_block)
        assert "<code" in out_code and "</code>" in out_code
        # Component payload must NOT have advanced global fence state.
        assert middleware.in_fenced_code_block is False
        assert middleware.in_inline_code_span is False

        # A real streaming artifact later in the SAME response must still be
        # detected, parsed, and driven to a terminal marker.
        prose = " Here is the report you asked for: "
        report = "<report><title>Status</title><content>All good.</content></report>"
        out_report = "".join([await middleware.process_chunk(c) for c in (prose + report)]) + await middleware.flush()

        assert prose in out_report
        assert (
            artifact_marker(
                artifact_type="report",
                artifact_id="art_after_code",
                stream_status="complete",
                has_renderable_payload=True,
            )
            in out_report
        )
        assert captured["final_content"] is not None
        assert captured["final_content"].get("title") == "Status"
        assert "<report>" not in out_report  # replaced by the marker, not dropped

    @pytest.mark.asyncio
    async def test_h1_unbalanced_backticks_in_payload_do_not_corrupt_following_prose(
        self,
        middleware,
        monkeypatch,
    ):
        """An odd backtick count inside a buffered component must leave a real
        following artifact reachable (the corruption symptom is a drop)."""
        captured = _streaming_artifact_fakes(monkeypatch, artifact_id="art_h1_json")

        # <json> component carrying a single stray backtick (odd run count).
        await middleware.process_chunk('<json>{"note": "value with one ` backtick"}</json>')
        assert middleware.in_fenced_code_block is False
        assert middleware.in_inline_code_span is False

        out = await middleware.process_chunk("<report><title>Hi</title><content>Body.</content></report>")
        assert (
            artifact_marker(
                artifact_type="report",
                artifact_id="art_h1_json",
                stream_status="complete",
                has_renderable_payload=True,
            )
            in out
        )
        assert captured["final_content"].get("title") == "Hi"


class TestArtifactWorkflowHardeningRegression:
    """Regression coverage for the re-derived artifact-hardening KEEP-set.

    Each test fails on pristine es/main, isolating one genuine bug the
    reduced PR fixes on top of the merged #80/#63/#38 stack.
    """

    @pytest.fixture
    def middleware(self):
        return ArtifactMiddleware(
            conversation_id="conv_harden_123",
            message_id="msg_harden_456",
        )

    def test_extract_artifact_id_reads_opening_tag_only(self, middleware):
        # Pristine es/main searched the whole fragment, so an inner
        # ``<div id="...">`` in the body was mis-extracted as the artifact id
        # and a later update silently overwrote the wrong artifact.
        xml = '<report id="art_outer"><content><div id="inner_div">x</div></content></report>'
        assert middleware._extract_artifact_id(xml) == "art_outer"

        # No id on the opening tag → None, even though the body has an id.
        xml_no_id = '<report><content><span id="heading">Title</span></content></report>'
        assert middleware._extract_artifact_id(xml_no_id) is None

        # Attribute names that merely end in ``id`` are not the artifact id contract.
        assert middleware._extract_artifact_id('<report data-id="art_data_123">') is None
        assert middleware._extract_artifact_id('<report artifact_id="art_attr_123">') is None

        with pytest.raises(ValueError, match="Malformed artifact id"):
            middleware._extract_artifact_id('<report id="art_bad/../id">')

    @pytest.mark.asyncio
    async def test_malformed_streaming_artifact_id_does_not_leak_raw_xml(self, middleware):
        result = await middleware.process_chunk(
            'Before <report id="art_bad/../id"><title>x</title><content>Body</content></report>'
        )

        assert result == "Before "
        assert "<report" not in result
        assert middleware.in_tag is False

    def test_render_meta_treats_parse_error_payload_as_unrenderable(self, middleware):
        # ``{"raw_xml": ..., "parse_error": ...}`` has two non-empty fields, so
        # generic render-meta would falsely report it renderable without the guard.
        renderable, count = middleware._compute_artifact_render_meta(
            {"raw_xml": "<report>", "parse_error": "boom"},
        )
        assert renderable is False
        assert count == 0

    def test_raise_if_parse_error_raises_on_parse_error_marker(self, middleware):
        with pytest.raises(ValueError, match="Failed to parse"):
            middleware._raise_if_parse_error("report", {"parse_error": "no element found"})
        # Clean content must pass through untouched.
        middleware._raise_if_parse_error("report", {"content": "# ok"})

    async def test_unparseable_artifact_close_returns_private_repair_feedback_not_raw_xml(
        self, middleware, monkeypatch
    ):
        # Parse failures must end the partial row and go back to the agent privately.
        captured = _streaming_artifact_fakes(monkeypatch, artifact_id="art_bad_parse")

        def _explode(artifact_type, xml, *, partial=False):
            return {"raw_xml": xml, "parse_error": "no element found"}

        monkeypatch.setattr("framework.streaming.artifact_middleware.parse_artifact_xml", _explode)

        full = "<report><content>broken</content></report>"
        out = "".join([await middleware.process_chunk(c) for c in full]) + await middleware.flush()

        assert middleware.in_tag is False
        assert out == (
            '<artifact-marker type="report" id="art_bad_parse" '
            'stream_status="in_progress" has_renderable_payload="false" />'
        )
        assert middleware.generation_feedback is not None
        assert "Failed to parse report artifact" in middleware.generation_feedback
        assert any(s["state"].get("stream_status") == "error" for s in captured["state_updates"])

    async def test_partial_open_with_attrs_inside_code_fence_is_not_buffered(self, middleware):
        # A buffered-tag partial-open (``<cite type="web" id="...``) appearing
        # inside an open markdown code fence must be emitted as prose, not
        # buffered. Pristine es/main's ``partial_open_with_attrs`` branch had
        # no in-code-context guard, so it withheld the fence body and the
        # incomplete tag from the stream.
        chunk = 'Look:\n\n```\n<cite type="web" id="src'
        out = await middleware.process_chunk(chunk)

        assert out == chunk
        assert middleware.buffer == ""
        assert middleware.in_tag is False


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [False, True])
async def test_nonstreaming_persistence_value_error_is_not_model_repair_feedback(monkeypatch, closed):
    failure = ValueError("private storage policy failure")
    save = AsyncMock(side_effect=failure)
    monkeypatch.setattr(ArtifactService, "create_artifact_with_context", save)
    middleware = ArtifactMiddleware("conv_failure", "msg_failure", allowed_artifact_types={"draft_artifact_renderer"})
    source = '@surface draft catalog=basic\n@root\n<Text id="title">Example</Text>'
    content = {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": {}}

    closing = "</draft_artifact_renderer>" if closed else ""
    with pytest.raises(ValueError) as caught:
        await middleware.process_chunk(f"<draft_artifact_renderer>{json.dumps(content)}{closing}")
        await middleware.flush()

    assert caught.value is failure
    assert middleware.generation_feedback is None
    save.assert_awaited_once()
