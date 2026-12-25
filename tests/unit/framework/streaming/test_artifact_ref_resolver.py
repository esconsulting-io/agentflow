"""Tests for the ``<artifact ref="art_xxx" />`` resolver in ``ArtifactMiddleware``.

The resolver lives inside the existing XML-buffering middleware: when the LLM
emits a ref tag, the middleware looks the artifact up in the DB and splices
the wire-format ``<artifact-marker .../>`` tag into the outbound stream in
place of the tag. The marker schema is identical to the one the streaming
pipeline emits when it persists a fresh artifact, so the SPA renders both
paths the same way.

Tests use the real ``@artifact``-registered types (loaded via
``load_artifact_defaults()``) so the marker fields are derived from the same
contract production uses. ``ArtifactService.get_artifact`` is the only seam
exercised via monkeypatch — every other call site inside the resolver is the
real implementation.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any

import pytest

from agentflow_core.artifacts.defaults import load_artifact_defaults
from agentflow_core.artifacts.markers import artifact_marker_ids
from agentflow_core.artifacts.writer import ArtifactPresentationContractError
from agentflow_core.database.base import ArtifactData
from agentflow_core.streaming.artifact_middleware import (
    ARTIFACT_REF_TAG_PATTERN,
    ArtifactMiddleware,
)

# Prime the artifact type registry once for the module so the resolver can
# resolve real artifact types (draft_email, magazine, etc.) below.
load_artifact_defaults()


def _artifact(
    *,
    artifact_id: str,
    artifact_type: str,
    conversation_id: str = "conv_resolver_test",
    content: dict[str, Any] | None = None,
    state: dict[str, Any] | None = None,
) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id=artifact_id,
        conversation_id=conversation_id,
        artifact_type=artifact_type,
        content=content or {},
        state=state or {},
        created_by_part_id="part_test",
        updated_by_part_id=None,
        created_at=now,
        updated_at=now,
    )


def _expected_marker(
    *,
    artifact_type: str,
    artifact_id: str,
    stream_status: str,
    has_renderable_payload: bool,
    failure_reason: str | None = None,
) -> str:
    """Build the ``<artifact-marker .../>`` the resolver should splice into the stream."""
    failure_attribute = f' failure_reason="{failure_reason}"' if failure_reason else ""
    return (
        f'<artifact-marker type="{artifact_type}" id="{artifact_id}"'
        f' stream_status="{stream_status}"'
        f' has_renderable_payload="{str(has_renderable_payload).lower()}"'
        f"{failure_attribute} />"
    )


def _install_artifact_lookup(monkeypatch, store: dict[str, ArtifactData]) -> dict[str, list[str]]:
    """Replace ``ArtifactService.get_artifact`` with an in-memory store.

    Returns a capture dict that tracks each id the resolver looked up so tests
    can assert on memoisation.
    """
    captured: dict[str, list[str]] = {"lookups": []}

    async def fake_get_artifact(artifact_id: str) -> ArtifactData | None:
        captured["lookups"].append(artifact_id)
        return store.get(artifact_id)

    monkeypatch.setattr(
        "agentflow_core.streaming.artifact_middleware.ArtifactWriter.get_artifact",
        fake_get_artifact,
    )
    return captured


@pytest.fixture
def resolver_middleware() -> ArtifactMiddleware:
    return ArtifactMiddleware(
        conversation_id="conv_resolver_test",
        message_id="msg_resolver_test",
        allowed_artifact_types=frozenset({"draft_email", "magazine", "report"}),
    )


@pytest.fixture
def capture_warnings():
    """Capture WARNING records from the project's ``agent_framework`` logger.

    ``EnhancedLogger`` disables propagation to the root handler so pytest's
    built-in ``caplog`` (which attaches at the root) never sees these records.
    Attach a list-collecting handler directly to the right logger instead.
    """
    records: list[logging.LogRecord] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    handler = _ListHandler(level=logging.WARNING)
    target = logging.getLogger("agent_framework")
    prior_level = target.level
    target.addHandler(handler)
    target.setLevel(logging.WARNING)
    try:
        yield records
    finally:
        target.removeHandler(handler)
        target.setLevel(prior_level)


class TestPattern:
    """The regex must match the LLM-facing form and ignore look-alike tags."""

    def test_rejects_ref_tag_with_extra_attrs(self):
        match = ARTIFACT_REF_TAG_PATTERN.search('<artifact title="hi" ref="art_abc123" />')
        assert match is None

    def test_does_not_match_artifact_summary(self):
        # ``<artifact_summary>`` is runtime-injected context, not an LLM-emitted
        # ref tag — the resolver must never strip it from the buffer.
        match = ARTIFACT_REF_TAG_PATTERN.search('<artifact_summary id="art_abc">x</artifact_summary>')
        assert match is None

    def test_does_not_match_overlong_artifact_ref_id(self):
        match = ARTIFACT_REF_TAG_PATTERN.search(f'<artifact ref="art_{"a" * 129}" />')
        assert match is None

    def test_does_not_match_open_tag(self):
        # An opening ``<artifact>`` (no slash) is malformed under the contract;
        # the resolver only handles self-closing.
        match = ARTIFACT_REF_TAG_PATTERN.search('<artifact ref="art_abc">x</artifact>')
        assert match is None


class TestHappyPath:
    @pytest.mark.asyncio
    async def test_resolves_to_complete_marker_with_content(self, resolver_middleware, monkeypatch):
        """A ref tag for a complete artifact resolves to the wire-format marker.

        ``draft_email`` is a real registered artifact type, so the resolver
        derives ``has_renderable_payload`` from the same logic the streaming
        pipeline uses on close — the SPA receives an indistinguishable marker.
        """
        artifact = _artifact(
            artifact_id="art_known001",
            artifact_type="draft_email",
            content={
                "to": "team@example.com",
                "subject": "Quarterly update",
                "body": "Hi team",
            },
            state={"stream_status": "complete"},
        )
        captured = _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        result = await resolver_middleware.process_chunk(
            f'Here is the draft: <artifact ref="{artifact.id}" /> Let me know what you think.'
        )

        assert "<artifact " not in result
        expected = _expected_marker(
            artifact_type="draft_email",
            artifact_id=artifact.id,
            stream_status="complete",
            has_renderable_payload=True,
        )
        assert expected in result
        # Surrounding prose is preserved.
        assert result.startswith("Here is the draft: ")
        assert result.endswith(" Let me know what you think.")
        assert captured["lookups"] == [artifact.id]

    @pytest.mark.asyncio
    async def test_rejects_ref_to_artifact_from_another_conversation(self, resolver_middleware, monkeypatch):
        artifact = _artifact(
            artifact_id="art_foreign001",
            artifact_type="draft_email",
            conversation_id="conv_other",
            content={"subject": "Other conversation"},
            state={"stream_status": "complete"},
        )
        captured = _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        with pytest.raises(ArtifactPresentationContractError, match="not reusable in this conversation"):
            await resolver_middleware.process_chunk(f'Foreign draft: <artifact ref="{artifact.id}" /> done.')

        assert captured["lookups"] == [artifact.id]

    @pytest.mark.asyncio
    async def test_memoises_repeat_refs(self, resolver_middleware, monkeypatch):
        """The same ref id used twice in one stream costs one DB round-trip."""
        artifact = _artifact(
            artifact_id="art_repeat001",
            artifact_type="draft_email",
            content={
                "to": "team@example.com",
                "subject": "Hello",
                "body": "Hi team",
            },
            state={"stream_status": "complete"},
        )
        captured = _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        first = await resolver_middleware.process_chunk(f'First mention: <artifact ref="{artifact.id}" />.')
        second = await resolver_middleware.process_chunk(f'Second mention: <artifact ref="{artifact.id}" />.')

        expected = _expected_marker(
            artifact_type="draft_email",
            artifact_id=artifact.id,
            stream_status="complete",
            has_renderable_payload=True,
        )
        assert expected in first
        assert expected in second
        assert captured["lookups"] == [artifact.id]


class TestInvalidRef:
    @pytest.mark.asyncio
    async def test_unknown_ref_surfaces_contract_error(self, resolver_middleware, monkeypatch):
        captured = _install_artifact_lookup(monkeypatch, store={})

        with pytest.raises(ArtifactPresentationContractError, match="does not exist"):
            await resolver_middleware.process_chunk('Before tag <artifact ref="art_doesnotexist" /> after tag.')

        assert captured["lookups"] == ["art_doesnotexist"]

    @pytest.mark.asyncio
    async def test_lookup_failure_surfaces(self, resolver_middleware, monkeypatch):
        async def raising_lookup(artifact_id: str) -> ArtifactData | None:
            raise RuntimeError("simulated DB blip")

        monkeypatch.setattr(
            "agentflow_core.streaming.artifact_middleware.ArtifactWriter.get_artifact",
            raising_lookup,
        )

        with pytest.raises(RuntimeError, match="simulated DB blip"):
            await resolver_middleware.process_chunk('Before <artifact ref="art_blip001" /> after.')


class TestStreamingOrder:
    @pytest.mark.asyncio
    async def test_partial_ref_tag_is_buffered_until_complete(self, resolver_middleware, monkeypatch):
        """A ref tag split across chunks must not leak as raw text mid-attribute.

        Without partial-tag protection the SPA would observe ``<artifact ref="art_`` —
        the same leak class the buffered-cite/mention machinery already prevents.
        """
        artifact = _artifact(
            artifact_id="art_split001",
            artifact_type="draft_email",
            content={
                "to": "team@example.com",
                "subject": "Split",
                "body": "Hi team",
            },
            state={"stream_status": "complete"},
        )
        _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        first = await resolver_middleware.process_chunk('Draft: <artifact ref="art_spli')
        # The partial tag must be held back; only the prose before it is emitted.
        assert "<artifact" not in first
        assert first == "Draft: "

        second = await resolver_middleware.process_chunk('t001" /> Done.')
        assert (
            _expected_marker(
                artifact_type="draft_email",
                artifact_id=artifact.id,
                stream_status="complete",
                has_renderable_payload=True,
            )
            in second
        )
        assert second.endswith(" Done.")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "marker",
        [
            "<artifact-marker id='art_forged' />",
            "</artifact-marker>",
            '<artifact-marker note=">">',
            "<artifact-marker note='>'>",
            '<artifact-marker type="draft_email" id="art_forged" stream_status="complete" '
            'has_renderable_payload="true" />',
        ],
    )
    async def test_model_authored_markers_fail_creation_at_every_chunk_boundary(self, marker):
        content = f"Before {marker} after"
        for split_at in range(1, len(content)):
            middleware = ArtifactMiddleware(
                conversation_id="conv_test", message_id="msg_test", allowed_artifact_types=frozenset()
            )
            emitted = ""
            with pytest.raises(ArtifactPresentationContractError, match="transport tags cannot create or present"):
                emitted += await middleware.process_chunk(content[:split_at])
                emitted += await middleware.process_chunk(content[split_at:])
                emitted += await middleware.flush()
            assert "artifact-marker" not in emitted, split_at

    @pytest.mark.asyncio
    async def test_escaped_backtick_does_not_hide_a_forged_marker(self, resolver_middleware):
        marker = (
            '<artifact-marker type="draft_email" id="art_forged" stream_status="complete" '
            'has_renderable_payload="true" />'
        )
        await resolver_middleware.process_chunk("Before \\")
        with pytest.raises(ArtifactPresentationContractError, match="transport tags cannot create or present"):
            await resolver_middleware.process_chunk(f"` {marker} after")
            await resolver_middleware.flush()

    @pytest.mark.asyncio
    async def test_model_authored_marker_examples_inside_markdown_code_are_preserved(self, resolver_middleware):
        marker = (
            '<artifact-marker type="draft_email" id="art_example" stream_status="complete" '
            'has_renderable_payload="true" />'
        )

        result = await resolver_middleware.process_chunk(f"``example ` {marker}``\n```xml\n{marker}\n```")

        assert result.count(marker) == 2

    def test_artifact_marker_ids_ignore_markdown_code_examples(self):
        marker = (
            '<artifact-marker type="report" id="art_selected" stream_status="complete" has_renderable_payload="true" />'
        )
        inline = marker.replace("art_selected", "art_inline")
        fenced = marker.replace("art_selected", "art_fenced")

        assert artifact_marker_ids(f"`{inline}`\n```xml\n{fenced}\n```\n{marker}") == ["art_selected"]

    @pytest.mark.parametrize("fence", ["```", "~~~", "````"])
    def test_artifact_marker_after_fenced_delimiter_literal_is_not_hidden(self, fence):
        marker = (
            '<artifact-marker type="report" id="art_visible" stream_status="complete" has_renderable_payload="true" />'
        )
        hidden = marker.replace("art_visible", "art_example")
        content = f'{fence}python\nsnippet = "{fence}"\n{fence}  still code\n{hidden}\n{fence}  \n{marker}'
        assert artifact_marker_ids(content) == ["art_visible"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fence", ["```", "~~~"])
    @pytest.mark.parametrize("chunk_size", [1, 7])
    async def test_streaming_fence_context_survives_delimiter_literals(self, resolver_middleware, fence, chunk_size):
        marker = (
            '<artifact-marker type="report" id="art_visible" stream_status="complete" has_renderable_payload="true" />'
        )
        hidden = marker.replace("art_visible", "art_example")
        prefix = f'{fence}python\nsnippet = "{fence}"\n{fence}  still code\n{hidden}\n{fence}  \n'
        output = ""
        for offset in range(0, len(prefix), chunk_size):
            output += await resolver_middleware.process_chunk(prefix[offset : offset + chunk_size])
        assert hidden in output
        with pytest.raises(ArtifactPresentationContractError, match="transport tags cannot create or present"):
            await resolver_middleware.process_chunk(marker)
            await resolver_middleware.flush()

    def test_artifact_marker_ids_ignore_tilde_fenced_code_examples(self):
        hidden = (
            '<artifact-marker type="report" id="art_hidden" stream_status="complete" has_renderable_payload="true" />'
        )
        visible = hidden.replace("art_hidden", "art_visible")

        assert artifact_marker_ids(f"~~~xml\n{hidden}\n~~~\n{visible}") == ["art_visible"]

    def test_artifact_marker_ids_honor_escaped_backticks(self):
        marker = (
            '<artifact-marker type="report" id="art_selected" stream_status="complete" has_renderable_payload="true" />'
        )

        assert artifact_marker_ids(f"Escaped \\` {marker}") == ["art_selected"]

    def test_artifact_marker_ids_honor_matching_inline_delimiter_lengths(self):
        hidden = (
            '<artifact-marker type="report" id="art_hidden" stream_status="complete" has_renderable_payload="true" />'
        )
        visible = hidden.replace("art_hidden", "art_visible")

        assert artifact_marker_ids(f"``example ` {hidden}`` {visible}") == ["art_visible"]

    def test_artifact_marker_ids_accept_persistence_failure_reason(self):
        marker = _expected_marker(
            artifact_type="report",
            artifact_id="art_failed",
            stream_status="error",
            has_renderable_payload=False,
            failure_reason="artifact_persistence_failed",
        )

        assert artifact_marker_ids(marker) == ["art_failed"]

    @pytest.mark.asyncio
    async def test_ref_tag_split_inside_tag_name_is_buffered(self, resolver_middleware, monkeypatch):
        artifact = _artifact(
            artifact_id="art_name_split",
            artifact_type="draft_email",
            content={
                "to": "team@example.com",
                "subject": "Split name",
                "body": "Hi team",
            },
            state={"stream_status": "complete"},
        )
        _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        first = await resolver_middleware.process_chunk("Draft: <art")
        assert first == "Draft: "

        second = await resolver_middleware.process_chunk(f'ifact ref="{artifact.id}" /> done.')
        assert (
            _expected_marker(
                artifact_type="draft_email",
                artifact_id=artifact.id,
                stream_status="complete",
                has_renderable_payload=True,
            )
            in second
        )
        assert second.endswith(" done.")

    @pytest.mark.asyncio
    async def test_partial_artifact_underscore_tag_flushes_once_disambiguated(self, resolver_middleware, monkeypatch):
        """A partial ``<artifact_*>`` tag is held only until the name is known."""
        _install_artifact_lookup(monkeypatch, store={})

        result = await resolver_middleware.process_chunk("Some prose <art")
        assert result == "Some prose "

        rest = await resolver_middleware.process_chunk("ifact_summary>body</artifact_summary> done.")
        assert rest == "<artifact_summary>body</artifact_summary> done."

    @pytest.mark.parametrize(
        "tag",
        [
            "<artifact>",
            '<artifact ref="art_bad/../id" />',
            f'<artifact ref="art_{"a" * 129}" />',
        ],
    )
    @pytest.mark.asyncio
    async def test_malformed_artifact_ref_tag_fails_without_lookup(self, resolver_middleware, monkeypatch, tag):
        captured = _install_artifact_lookup(monkeypatch, store={})

        with pytest.raises(ArtifactPresentationContractError, match="must exactly match"):
            await resolver_middleware.process_chunk(f"Before {tag} after.")

        assert captured["lookups"] == []

    @pytest.mark.asyncio
    async def test_in_progress_state_passes_through_to_marker(self, resolver_middleware, monkeypatch):
        """When the artifact's persisted state is ``executing``, the resolver mirrors it.

        The DB is the single source of truth for stream_status — the resolver
        does not invent ``complete`` if the artifact is still streaming.
        """
        artifact = _artifact(
            artifact_id="art_inflight001",
            artifact_type="draft_email",
            content={
                "to": "team@example.com",
                "subject": "Still going",
                "body": "Hi team",
            },
            state={"stream_status": "executing"},
        )
        _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        result = await resolver_middleware.process_chunk(f'In progress: <artifact ref="{artifact.id}" />.')

        assert (
            _expected_marker(
                artifact_type="draft_email",
                artifact_id=artifact.id,
                stream_status="executing",
                has_renderable_payload=True,
            )
            in result
        )


class TestTypeDefaults:
    @pytest.mark.asyncio
    async def test_magazine_artifact_with_html_emits_marker(self, resolver_middleware, monkeypatch):
        """Magazine artifacts have non-trivial generic-render rules.

        Confirms the resolver runs the same render-meta pipeline production
        uses, not a stub — generic rendering treats any non-empty field as
        renderable, so a magazine with title + html reports
        ``has_renderable_payload=true``.
        """
        artifact = _artifact(
            artifact_id="art_mag001",
            artifact_type="magazine",
            content={
                "title": "Customer Onboarding",
                "html": "<html><body>...</body></html>",
            },
            state={"stream_status": "complete"},
        )
        _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        result = await resolver_middleware.process_chunk(f'<artifact ref="{artifact.id}" />')

        assert (
            _expected_marker(
                artifact_type="magazine",
                artifact_id=artifact.id,
                stream_status="complete",
                has_renderable_payload=True,
            )
            in result
        )

    @pytest.mark.asyncio
    async def test_artifact_without_explicit_stream_status_defaults_to_complete(self, resolver_middleware, monkeypatch):
        """Artifacts persisted without an explicit ``stream_status`` resolve as ``complete``.

        Reuse path: an old artifact created via a non-streaming tool may have
        an empty state dict. The resolver must still produce a valid marker.
        """
        artifact = _artifact(
            artifact_id="art_nostatus001",
            artifact_type="draft_email",
            content={
                "to": "team@example.com",
                "subject": "No status persisted",
                "body": "Hi team",
            },
            state={},
        )
        _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        result = await resolver_middleware.process_chunk(f'<artifact ref="{artifact.id}" />')

        assert (
            _expected_marker(
                artifact_type="draft_email",
                artifact_id=artifact.id,
                stream_status="complete",
                has_renderable_payload=True,
            )
            in result
        )

    @pytest.mark.asyncio
    async def test_empty_content_emits_no_renderable_payload(self, resolver_middleware, monkeypatch):
        """An artifact with empty content reports no renderable payload.

        Mirrors the streaming pipeline's behaviour for early in-progress
        markers, so the SPA's loading state is identical regardless of which
        path emitted the marker.
        """
        artifact = _artifact(
            artifact_id="art_empty001",
            artifact_type="draft_email",
            content={},
            state={"stream_status": "in_progress"},
        )
        _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        result = await resolver_middleware.process_chunk(f'<artifact ref="{artifact.id}" />')

        assert (
            _expected_marker(
                artifact_type="draft_email",
                artifact_id=artifact.id,
                stream_status="in_progress",
                has_renderable_payload=False,
            )
            in result
        )

    @pytest.mark.asyncio
    async def test_cancelled_state_passes_through_to_marker(self, resolver_middleware, monkeypatch):
        """Cancelled is a terminal stream status, not a status to coerce to complete."""
        artifact = _artifact(
            artifact_id="art_cancelled001",
            artifact_type="draft_email",
            content={},
            state={"stream_status": "cancelled"},
        )
        _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        result = await resolver_middleware.process_chunk(f'<artifact ref="{artifact.id}" />')

        assert (
            _expected_marker(
                artifact_type="draft_email",
                artifact_id=artifact.id,
                stream_status="cancelled",
                has_renderable_payload=False,
            )
            in result
        )


class TestMarkdownCodeContext:
    @pytest.mark.asyncio
    async def test_ref_tag_inside_inline_code_is_left_literal(self, resolver_middleware, monkeypatch):
        """A literal ref tag inside inline code must not trigger DB lookup.

        Mirrors the existing literal-tag-in-fenced-code guard for buffered
        artifact tags so docs/help text written by the LLM stays intact.
        """
        captured = _install_artifact_lookup(monkeypatch, store={})

        content = 'Use the `<artifact ref="art_xxx" />` tag to surface an existing artifact.'
        result = await resolver_middleware.process_chunk(content)

        # The literal tag survives; no lookup happened.
        assert "<artifact" in result
        assert captured["lookups"] == []
