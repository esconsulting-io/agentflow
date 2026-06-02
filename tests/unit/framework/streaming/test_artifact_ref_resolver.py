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

from framework.artifacts.defaults import load_artifact_defaults
from framework.database.base import ArtifactData
from framework.streaming.artifact_middleware import (
    ARTIFACT_REF_TAG_NAME,
    ARTIFACT_REF_TAG_PATTERN,
    ArtifactMiddleware,
)

# Prime the artifact type registry once for the module so the resolver can
# resolve real artifact types (draft_email, magazine, etc.) below.
load_artifact_defaults()

pytestmark = [pytest.mark.unit, pytest.mark.fast]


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
) -> str:
    """Build the ``<artifact-marker .../>`` the resolver should splice into the stream."""
    return (
        f'<artifact-marker type="{artifact_type}" id="{artifact_id}"'
        f' stream_status="{stream_status}"'
        f' has_renderable_payload="{str(has_renderable_payload).lower()}" />'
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
        "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
        fake_get_artifact,
    )
    return captured


@pytest.fixture
def middleware() -> ArtifactMiddleware:
    return ArtifactMiddleware(
        conversation_id="conv_resolver_test",
        message_id="msg_resolver_test",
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

    def test_matches_basic_ref_tag(self):
        match = ARTIFACT_REF_TAG_PATTERN.search('<artifact ref="art_abc123" />')
        assert match is not None
        assert match.group(2) == "art_abc123"

    def test_matches_ref_tag_with_extra_attrs(self):
        match = ARTIFACT_REF_TAG_PATTERN.search('<artifact title="hi" ref="art_abc123" />')
        assert match is not None
        assert match.group(2) == "art_abc123"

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

    def test_artifact_ref_tag_name_constant(self):
        assert ARTIFACT_REF_TAG_NAME == "artifact"


class TestHappyPath:
    @pytest.mark.asyncio
    async def test_resolves_to_complete_marker_with_content(self, middleware, monkeypatch):
        """A ref tag for a complete artifact resolves to the wire-format marker.

        ``draft_email`` is a real registered artifact type, so the resolver
        derives ``has_renderable_payload`` from the same logic the streaming
        pipeline uses on close — the SPA receives an indistinguishable marker.
        """
        artifact = _artifact(
            artifact_id="art_known001",
            artifact_type="draft_email",
            content={"subject": "Quarterly update", "body": "Hi team"},
            state={"stream_status": "complete"},
        )
        captured = _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        result = await middleware.process_chunk(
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
    async def test_drops_ref_to_artifact_from_another_conversation(self, middleware, monkeypatch):
        """Artifact refs must not surface markers for artifacts outside this conversation."""
        artifact = _artifact(
            artifact_id="art_foreign001",
            artifact_type="draft_email",
            conversation_id="conv_other",
            content={"subject": "Other conversation"},
            state={"stream_status": "complete"},
        )
        captured = _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        result = await middleware.process_chunk(f'Foreign draft: <artifact ref="{artifact.id}" /> done.')

        assert result == "Foreign draft:  done."
        assert "<artifact-marker" not in result
        assert captured["lookups"] == [artifact.id]

    @pytest.mark.asyncio
    async def test_memoises_repeat_refs(self, middleware, monkeypatch):
        """The same ref id used twice in one stream costs one DB round-trip."""
        artifact = _artifact(
            artifact_id="art_repeat001",
            artifact_type="draft_email",
            content={"subject": "Hello"},
            state={"stream_status": "complete"},
        )
        captured = _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        first = await middleware.process_chunk(f'First mention: <artifact ref="{artifact.id}" />.')
        second = await middleware.process_chunk(f'Second mention: <artifact ref="{artifact.id}" />.')

        expected = _expected_marker(
            artifact_type="draft_email",
            artifact_id=artifact.id,
            stream_status="complete",
            has_renderable_payload=True,
        )
        assert expected in first
        assert expected in second
        assert captured["lookups"] == [artifact.id]


class TestUnknownRef:
    @pytest.mark.asyncio
    async def test_unknown_ref_is_dropped_silently(self, middleware, monkeypatch, capture_warnings):
        """An unknown ref logs a warning and is dropped — no exception, prose preserved.

        A throw here would kill rendering for the whole message, which is the
        exact failure mode the ref-tag refactor is meant to eliminate.
        """
        captured = _install_artifact_lookup(monkeypatch, store={})

        result = await middleware.process_chunk('Before tag <artifact ref="art_doesnotexist" /> after tag.')

        assert "<artifact " not in result
        assert "<artifact-marker" not in result
        assert result == "Before tag  after tag."
        assert captured["lookups"] == ["art_doesnotexist"]
        # The warning message includes the bad id so operators can grep it.
        not_found_records = [
            r for r in capture_warnings if r.levelname == "WARNING" and "art_doesnotexist" in r.getMessage()
        ]
        assert not_found_records, "expected a warning naming the missing id"
        assert getattr(not_found_records[0], "event", None) == "artifact.ref.not_found"


class TestTransientFailure:
    """``ArtifactService.get_artifact`` raising must not double-warn or poison retries."""

    @pytest.mark.asyncio
    async def test_lookup_exception_logs_once_and_drops_tag(self, middleware, monkeypatch, capture_warnings):
        """A raising lookup logs ``artifact.ref.lookup_failed`` once and drops the tag.

        The reconstruction loop must not also emit ``artifact.ref.not_found`` —
        the artifact may exist; we just couldn't fetch it. Double-warning hides
        the real cause from operators reading the stream.
        """

        async def raising_lookup(artifact_id: str) -> ArtifactData | None:
            raise RuntimeError("simulated DB blip")

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            raising_lookup,
        )

        result = await middleware.process_chunk('Before <artifact ref="art_blip001" /> after.')

        assert "<artifact " not in result
        assert "<artifact-marker" not in result
        assert result == "Before  after."

        events = [getattr(r, "event", None) for r in capture_warnings if r.levelname == "WARNING"]
        assert events.count("artifact.ref.lookup_failed") == 1
        assert "artifact.ref.not_found" not in events

    @pytest.mark.asyncio
    async def test_transient_failure_is_retried_on_next_chunk(self, middleware, monkeypatch):
        """A transient lookup failure must not memoise a permanent ``None``.

        If the first chunk's DB call raises but the second chunk succeeds, the
        ref must resolve normally on the second pass — caching the failure as
        ``not_found`` would silently drop refs for the rest of the stream.
        """
        artifact = _artifact(
            artifact_id="art_retry001",
            artifact_type="draft_email",
            content={"subject": "Retry"},
            state={"stream_status": "complete"},
        )
        attempts = {"count": 0}

        async def flaky_lookup(artifact_id: str) -> ArtifactData | None:
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise RuntimeError("simulated transient blip")
            return artifact

        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            flaky_lookup,
        )

        first = await middleware.process_chunk(f'First: <artifact ref="{artifact.id}" />.')
        second = await middleware.process_chunk(f'Second: <artifact ref="{artifact.id}" />.')

        assert "<artifact " not in first
        assert "<artifact-marker" not in first
        expected = _expected_marker(
            artifact_type="draft_email",
            artifact_id=artifact.id,
            stream_status="complete",
            has_renderable_payload=True,
        )
        assert expected in second
        assert attempts["count"] == 2


class TestStreamingOrder:
    @pytest.mark.asyncio
    async def test_partial_ref_tag_is_buffered_until_complete(self, middleware, monkeypatch):
        """A ref tag split across chunks must not leak as raw text mid-attribute.

        Without partial-tag protection the SPA would observe ``<artifact ref="art_`` —
        the same leak class the buffered-cite/mention machinery already prevents.
        """
        artifact = _artifact(
            artifact_id="art_split001",
            artifact_type="draft_email",
            content={"subject": "Split"},
            state={"stream_status": "complete"},
        )
        _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        first = await middleware.process_chunk('Draft: <artifact ref="art_spli')
        # The partial tag must be held back; only the prose before it is emitted.
        assert "<artifact" not in first
        assert first == "Draft: "

        second = await middleware.process_chunk('t001" /> Done.')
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
    async def test_ref_tag_split_inside_tag_name_is_buffered(self, middleware, monkeypatch):
        artifact = _artifact(
            artifact_id="art_name_split",
            artifact_type="draft_email",
            content={"subject": "Split name"},
            state={"stream_status": "complete"},
        )
        _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        first = await middleware.process_chunk("Draft: <art")
        assert first == "Draft: "

        second = await middleware.process_chunk(f'ifact ref="{artifact.id}" /> done.')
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
    async def test_partial_artifact_underscore_tag_flushes_once_disambiguated(self, middleware, monkeypatch):
        """A partial ``<artifact_*>`` tag is held only until the name is known."""
        _install_artifact_lookup(monkeypatch, store={})

        result = await middleware.process_chunk("Some prose <art")
        assert result == "Some prose "

        rest = await middleware.process_chunk("ifact_summary>body</artifact_summary> done.")
        assert rest == "<artifact_summary>body</artifact_summary> done."

    @pytest.mark.asyncio
    async def test_malformed_artifact_ref_tag_is_dropped_without_lookup(self, middleware, monkeypatch):
        captured = _install_artifact_lookup(monkeypatch, store={})

        result = await middleware.process_chunk('Before <artifact ref="art_bad/../id" /> after.')

        assert result == "Before  after."
        assert captured["lookups"] == []

    @pytest.mark.asyncio
    async def test_overlong_artifact_ref_tag_is_dropped_without_lookup(self, middleware, monkeypatch):
        captured = _install_artifact_lookup(monkeypatch, store={})
        overlong_id = f"art_{'a' * 129}"

        result = await middleware.process_chunk(f'Before <artifact ref="{overlong_id}" /> after.')

        assert result == "Before  after."
        assert captured["lookups"] == []

    @pytest.mark.asyncio
    async def test_in_progress_state_passes_through_to_marker(self, middleware, monkeypatch):
        """When the artifact's persisted state is ``executing``, the resolver mirrors it.

        The DB is the single source of truth for stream_status — the resolver
        does not invent ``complete`` if the artifact is still streaming.
        """
        artifact = _artifact(
            artifact_id="art_inflight001",
            artifact_type="draft_email",
            content={"subject": "Still going"},
            state={"stream_status": "executing"},
        )
        _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        result = await middleware.process_chunk(f'In progress: <artifact ref="{artifact.id}" />.')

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
    async def test_magazine_artifact_with_html_emits_marker(self, middleware, monkeypatch):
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

        result = await middleware.process_chunk(f'<artifact ref="{artifact.id}" />')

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
    async def test_artifact_without_explicit_stream_status_defaults_to_complete(self, middleware, monkeypatch):
        """Artifacts persisted without an explicit ``stream_status`` resolve as ``complete``.

        Reuse path: an old artifact created via a non-streaming tool may have
        an empty state dict. The resolver must still produce a valid marker.
        """
        artifact = _artifact(
            artifact_id="art_nostatus001",
            artifact_type="draft_email",
            content={"subject": "No status persisted"},
            state={},
        )
        _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        result = await middleware.process_chunk(f'<artifact ref="{artifact.id}" />')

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
    async def test_empty_content_emits_no_renderable_payload(self, middleware, monkeypatch):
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

        result = await middleware.process_chunk(f'<artifact ref="{artifact.id}" />')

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
    async def test_cancelled_state_passes_through_to_marker(self, middleware, monkeypatch):
        """Cancelled is a terminal stream status, not a status to coerce to complete."""
        artifact = _artifact(
            artifact_id="art_cancelled001",
            artifact_type="draft_email",
            content={},
            state={"stream_status": "cancelled"},
        )
        _install_artifact_lookup(monkeypatch, {artifact.id: artifact})

        result = await middleware.process_chunk(f'<artifact ref="{artifact.id}" />')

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
    async def test_ref_tag_inside_inline_code_is_left_literal(self, middleware, monkeypatch):
        """A literal ref tag inside inline code must not trigger DB lookup.

        Mirrors the existing literal-tag-in-fenced-code guard for buffered
        artifact tags so docs/help text written by the LLM stays intact.
        """
        captured = _install_artifact_lookup(monkeypatch, store={})

        content = 'Use the `<artifact ref="art_xxx" />` tag to surface an existing artifact.'
        result = await middleware.process_chunk(content)

        # The literal tag survives; no lookup happened.
        assert "<artifact" in result
        assert captured["lookups"] == []
