#!/usr/bin/env python3
"""Partial-artifact rescue tests for ``ArtifactMiddleware``.

Covers the failure path where the XML stream is interrupted before the
closing tag arrives. In every case the rescue path must:

1. Persist whatever partial content has been buffered so the draft is
   not silently lost.
2. Emit a terminal error marker so clients leave the loading state.
3. Avoid replaying raw artifact XML after the artifact has failed validation
   or rescue.
"""

import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

import pytest

from framework.streaming.artifact_middleware import MAX_BUFFER_SIZE, ArtifactMiddleware

pytestmark = [
    pytest.mark.core,
    pytest.mark.unit,
]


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


def _install_artifact_fakes(
    monkeypatch,
    *,
    artifact_id: str,
) -> dict:
    """Replace ArtifactService with in-memory fakes and return the capture dict."""
    captured: dict = {"created": [], "content_updates": [], "state_updates": []}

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
        captured["created"].append(
            {
                "conversation_id": conversation_id,
                "artifact_type": artifact_type,
                "content": content,
                "state": state or {},
            }
        )
        return SimpleNamespace(id=artifact_id or captured["artifact_id"], content=content, state=state or {})

    async def fake_update_artifact_state(artifact_id: str, state: dict):
        captured["state_updates"].append({"artifact_id": artifact_id, "state": state})
        return SimpleNamespace(id=artifact_id)

    async def fake_update_artifact_content(
        *,
        artifact_id: str,
        content: dict,
        updated_by_part_id: str,
        validate_content: bool = True,
        bump_conversation_activity: bool = True,
    ):
        captured["content_updates"].append(
            {"artifact_id": artifact_id, "content": content, "updated_by_part_id": updated_by_part_id}
        )
        return SimpleNamespace(id=artifact_id, content=content, state={})

    captured["artifact_id"] = artifact_id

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
    return captured


class TestRescueOnException:
    """The middleware exposes ``rescue_on_exception`` so a caller that hits a
    mid-stream error can still persist the partial artifact and emit a terminal
    marker before disabling the middleware."""

    @pytest.fixture
    def middleware(self):
        return ArtifactMiddleware(
            conversation_id="conv_rescue_exception",
            message_id="msg_rescue_exception",
        )

    @pytest.mark.asyncio
    async def test_rescue_on_exception_persists_partial_and_emits_error_marker(
        self,
        middleware,
        monkeypatch,
    ):
        captured = _install_artifact_fakes(monkeypatch, artifact_id="art_rescue_exc_001")

        # Open the artifact and stream half of the content.
        opening = await middleware.process_chunk("Here is a draft: <draft_email>")
        assert opening == (
            "Here is a draft: "
            + artifact_marker(
                artifact_type="draft_email",
                artifact_id="art_rescue_exc_001",
                stream_status="in_progress",
                has_renderable_payload=False,
            )
        )

        # First parseable field: closed <subject>. The progress-marker path
        # already persists this, so the draft is not lost purely by progress.
        # The progress write is fire-and-forget; drain it before asserting.
        await middleware.process_chunk("<subject>Quarterly update</subject>")
        await middleware._await_partial_artifact_write()
        assert middleware.in_tag is True
        assert captured["content_updates"], "progress marker should have persisted <subject>"
        assert captured["content_updates"][-1]["content"].get("subject") == "Quarterly update"

        # More content arrives but the <body> field is left unclosed, then the
        # caller hits an error before the close tag of <draft_email> arrives.
        await middleware.process_chunk("<body>Partial body text")
        exc = RuntimeError(
            "upstream connection dropped api_key=provider-secret-value Authorization: Bearer raw-provider-token"
        )
        rescued = await middleware.rescue_on_exception(exc)

        expected_error_marker = artifact_marker(
            artifact_type="draft_email",
            artifact_id="art_rescue_exc_001",
            stream_status="error",
            has_renderable_payload=False,
        )

        assert rescued == expected_error_marker
        assert "<draft_email>" not in rescued
        assert "<subject>Quarterly update</subject>" not in rescued
        assert "<body>Partial body text" not in rescued

        # Whatever the partial parser could recover (here: the closed <subject>
        # field) is persisted again during rescue so the draft survives even
        # when an upstream exception preempts the normal finalize path.
        assert captured["content_updates"], "rescue should persist partial fields"
        last_update = captured["content_updates"][-1]
        assert last_update["artifact_id"] == "art_rescue_exc_001"
        assert last_update["content"].get("subject") == "Quarterly update"

        # State transitions to error and records the failure reason.
        error_states = [u for u in captured["state_updates"] if u["state"].get("stream_status") == "error"]
        assert error_states, "expected stream_status=error update after rescue"
        failure_reason = error_states[-1]["state"].get("failure_reason", "")
        assert "stream_exception" in failure_reason
        assert "RuntimeError" in failure_reason
        assert "upstream connection dropped" in failure_reason
        assert "api_key=[REDACTED]" in failure_reason
        assert "Authorization: [REDACTED]" in failure_reason
        assert "provider-secret-value" not in failure_reason
        assert "raw-provider-token" not in failure_reason

        # Internal state is reset so a subsequent chunk is treated as top-level.
        assert middleware.in_tag is False
        assert middleware.buffer == ""
        assert middleware.tag_type is None
        assert middleware.active_artifact_id is None

    @pytest.mark.asyncio
    async def test_rescue_on_exception_noop_when_not_in_tag(self, middleware, monkeypatch):
        captured = _install_artifact_fakes(monkeypatch, artifact_id="art_rescue_exc_002")

        await middleware.process_chunk("Just some prose, no artifact open.")
        assert middleware.in_tag is False

        rescued = await middleware.rescue_on_exception(RuntimeError("boom"))
        # Nothing to rescue — no error marker, no synthetic close — just drain the buffer.
        assert rescued == ""
        assert captured["state_updates"] == []
        assert captured["content_updates"] == []

    @pytest.mark.asyncio
    async def test_rescue_on_exception_drops_held_back_partial_tag_prefix(self, middleware, monkeypatch):
        captured = _install_artifact_fakes(monkeypatch, artifact_id="art_rescue_exc_003")

        visible = await middleware.process_chunk('Visible prose <artifact ref="art_')
        assert visible == "Visible prose "
        assert middleware.in_tag is False
        assert middleware.buffer == '<artifact ref="art_'

        rescued = await middleware.rescue_on_exception(RuntimeError("boom"))

        assert rescued == ""
        assert middleware.buffer == ""
        assert captured["state_updates"] == []
        assert captured["content_updates"] == []


class TestRescueOnStreamEnd:
    """``flush()`` must rescue partial artifacts when the upstream stream ends
    mid-tag rather than silently dropping recoverable content."""

    @pytest.fixture
    def middleware(self):
        return ArtifactMiddleware(
            conversation_id="conv_rescue_stream_end",
            message_id="msg_rescue_stream_end",
        )

    @pytest.mark.asyncio
    async def test_flush_mid_tag_persists_partial_and_emits_error_marker(
        self,
        middleware,
        monkeypatch,
    ):
        captured = _install_artifact_fakes(monkeypatch, artifact_id="art_rescue_flush_001")

        await middleware.process_chunk("Draft begins: <draft_email>")
        # Closed <subject> field followed by an unclosed <body> — mirrors a
        # real stream that dies between two fields.
        await middleware.process_chunk("<subject>Finalized subject</subject>")
        await middleware.process_chunk("<body>Partially written body")
        assert middleware.in_tag is True

        flushed = await middleware.flush()

        expected_error_marker = artifact_marker(
            artifact_type="draft_email",
            artifact_id="art_rescue_flush_001",
            stream_status="error",
            has_renderable_payload=False,
        )

        assert flushed == expected_error_marker
        assert "<draft_email>" not in flushed
        assert "<body>Partially written body" not in flushed

        # The draft was persisted with the parseable subject field so the user
        # can recover it from the artifact record.
        assert captured["content_updates"], "partial content should be persisted on flush"
        last_update = captured["content_updates"][-1]
        assert last_update["content"].get("subject") == "Finalized subject"

        # Error state records the flush-specific failure reason.
        error_states = [u for u in captured["state_updates"] if u["state"].get("stream_status") == "error"]
        assert error_states
        assert error_states[-1]["state"].get("failure_reason") == "stream_end_with_incomplete_tag"

        # Middleware is fully reset.
        assert middleware.in_tag is False
        assert middleware.buffer == ""

    @pytest.mark.asyncio
    async def test_flush_drops_held_back_partial_tag_prefix(self, middleware, monkeypatch):
        """A buffered, never-completed opener must not leak on clean stream end.

        ``flush`` shares the exception path's holdback rule, so a held-back
        partial opening tag is dropped rather than emitted as visible markup.
        """
        captured = _install_artifact_fakes(monkeypatch, artifact_id="art_flush_holdback_001")

        visible = await middleware.process_chunk('Visible prose <artifact ref="art_')
        assert visible == "Visible prose "
        assert middleware.in_tag is False
        assert middleware.buffer == '<artifact ref="art_'

        flushed = await middleware.flush()

        assert flushed == ""
        assert middleware.buffer == ""
        assert captured["state_updates"] == []
        assert captured["content_updates"] == []


class TestRescueOnBufferOverflow:
    """Buffer overflow also goes through the shared rescue helper so the
    terminal error marker + partial persistence apply uniformly."""

    @pytest.fixture
    def middleware(self):
        return ArtifactMiddleware(
            conversation_id="conv_rescue_overflow",
            message_id="msg_rescue_overflow",
        )

    @pytest.mark.asyncio
    async def test_buffer_overflow_rescue_emits_error_marker_and_records_reason(
        self,
        middleware,
        monkeypatch,
    ):
        captured = _install_artifact_fakes(monkeypatch, artifact_id="art_rescue_overflow_001")
        # Shrink the buffer limit so we overflow quickly without generating a
        # multi-megabyte payload. MAX_BUFFER_SIZE is a module-level constant
        # read inside _process_tag_buffer.
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.MAX_BUFFER_SIZE",
            64,
        )
        # Sanity check that the module still exposes the symbol (guards against
        # a future rename silently skipping this test).
        assert MAX_BUFFER_SIZE == 512 * 1024

        await middleware.process_chunk("Before <draft_email>")
        overflow_payload = "x" * 128
        overflow = await middleware.process_chunk(overflow_payload)

        expected_error_marker = artifact_marker(
            artifact_type="draft_email",
            artifact_id="art_rescue_overflow_001",
            stream_status="error",
            has_renderable_payload=False,
        )
        assert overflow == expected_error_marker
        assert overflow_payload not in overflow
        assert middleware.in_tag is False
        assert middleware.buffer == ""

        error_states = [u for u in captured["state_updates"] if u["state"].get("stream_status") == "error"]
        assert error_states
        assert error_states[-1]["state"].get("failure_reason") == "buffer_overflow"

    @pytest.mark.asyncio
    async def test_large_buffer_warning_logs_once_per_threshold_crossing(
        self,
        middleware,
        monkeypatch,
    ):
        _install_artifact_fakes(monkeypatch, artifact_id="art_warning_once_001")
        warnings: list[str] = []

        def record_warning(message: str) -> None:
            warnings.append(str(message))

        monkeypatch.setattr("framework.streaming.artifact_middleware.BUFFER_WARNING_SIZE", 20)
        monkeypatch.setattr("framework.streaming.artifact_middleware.MAX_BUFFER_SIZE", 1024)
        monkeypatch.setattr(
            "framework.streaming.artifact_middleware.logger.warning",
            record_warning,
        )

        await middleware.process_chunk("Before <draft_email>")
        await middleware.process_chunk("xxxx")
        await middleware.process_chunk("xxxxx")
        await middleware.process_chunk("xxxxx")

        assert len(warnings) == 1
        assert "Stream buffer is large" in warnings[0]
