#!/usr/bin/env python3
"""Partial-artifact rescue tests for ``ArtifactMiddleware``.

Covers the failure path where the XML stream is interrupted before the
closing tag arrives. In every case the rescue path must:

1. Preserve the saved content of revisions; keep partial content for new drafts.
2. Emit a terminal error marker so clients leave the loading state.
3. Avoid replaying raw artifact XML after the artifact has failed validation
   or rescue.
"""

import asyncio
from copy import deepcopy
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))))

import pytest

from framework.database.base import ArtifactData
from framework.streaming.artifact_middleware import MAX_BUFFER_SIZE, ArtifactMiddleware, ArtifactService
from framework.streaming.artifact_parsers import get_artifact_types

pytestmark = [
    pytest.mark.core,
    pytest.mark.unit,
]


def _known_artifact_types() -> frozenset[str]:
    """Allow every artifact type registered at construction time, as an agent assigned all of them."""
    return frozenset(get_artifact_types())


def _install_saved_artifact(monkeypatch, artifact_type, original):
    artifact = ArtifactData(
        id="art_saved",
        conversation_id="conv_revision",
        artifact_type=artifact_type,
        content=deepcopy(original),
        state={
            "stream_status": "complete",
            "viewed": True,
            "failure_reason": "previous_failure",
            "revision_failure_reason": "Previous revision stopped",
        },
    )
    writes = []

    async def get_artifact(_artifact_id):
        return artifact

    async def update_state(*, artifact_id, state):
        assert artifact_id == artifact.id
        artifact.state.update(state)
        return artifact

    async def update_content(**kwargs):
        writes.append(deepcopy(kwargs["content"]))
        artifact.content = deepcopy(kwargs["content"])
        if "state" in kwargs:
            artifact.state.update(kwargs["state"])
        return artifact

    monkeypatch.setattr("framework.streaming.artifact_middleware.ArtifactService.get_artifact", get_artifact)
    monkeypatch.setattr("framework.streaming.artifact_middleware.ArtifactService.update_artifact_state", update_state)
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content", update_content
    )
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content_state_with_context",
        update_content,
    )

    # This root-only store has no delegated revisions; writes resolve to its saved row.
    async def get_artifact_for_write(artifact_id):
        return await ArtifactService.get_artifact(artifact_id)

    monkeypatch.setattr(ArtifactService, "get_artifact_for_write", get_artifact_for_write)
    return artifact, writes


@pytest.mark.parametrize("artifact_type", ["report", "magazine", "draft_email"])
@pytest.mark.parametrize("ending", ["flush", "exception", "cancelled", "complete"])
@pytest.mark.asyncio
async def test_revision_keeps_saved_content_until_completion_and_restores_live_content_on_failure(
    monkeypatch, artifact_type, ending
):
    original = {
        "report": {"title": "Saved report", "content": "Original complete report"},
        "magazine": {"title": "Saved magazine", "html": "<html><body>Original complete magazine</body></html>"},
        "draft_email": {"to": ["qa@example.test"], "subject": "Saved subject", "body": "Original complete email"},
    }[artifact_type]
    artifact, writes = _install_saved_artifact(monkeypatch, artifact_type, original)
    middleware = ArtifactMiddleware(
        conversation_id=artifact.conversation_id,
        message_id="msg_revision",
        allowed_artifact_types=_known_artifact_types(),
    )
    await middleware.process_chunk(f'<{artifact_type} id="{artifact.id}">')
    body = {
        "report": "<title>New report</title><content>Replacement report</content>",
        "magazine": "<html><head><title>New magazine</title></head><body>Replacement magazine</body></html>",
        "draft_email": "<to>qa@example.test</to><subject>New subject</subject><body>Replacement email</body>",
    }[artifact_type]
    await middleware.process_chunk(body)
    await middleware._await_partial_artifact_write()
    assert writes == []
    assert artifact.content == original
    middleware.drain_live_stream_payloads()
    if ending == "complete":
        closing = f"</{artifact_type}>"
        result = await middleware.process_chunk(closing)
        assert result == artifact_marker(artifact_type, artifact.id, "complete", True)
        assert len(writes) == 1
        field, expected = {
            "report": ("content", "Replacement report"),
            "magazine": (
                "html",
                "<html><head><title>New magazine</title></head><body>Replacement magazine</body></html>",
            ),
            "draft_email": ("subject", "New subject"),
        }[artifact_type]
        assert artifact.content[field] == expected
        assert artifact.state["stream_status"] == "complete"
        assert artifact.state["failure_reason"] is None
        assert artifact.state["revision_failure_reason"] is None
    else:
        if ending == "flush":
            result = await middleware.flush()
        else:
            error = asyncio.CancelledError() if ending == "cancelled" else RuntimeError("connection lost")
            result = await middleware.rescue_on_exception(error)
        state = "cancelled" if ending == "cancelled" else "error"
        assert result == artifact_marker(artifact_type, artifact.id, state, True, "revision_failed")
        assert writes == []
        assert artifact.content == original
        assert artifact.state["stream_status"] == state
        assert artifact.state["failure_reason"] == "revision_failed"
        assert artifact.state["revision_failure_reason"] == (
            "stream_end_with_incomplete_tag"
            if ending == "flush"
            else "stream_exception: CancelledError: "
            if ending == "cancelled"
            else "stream_exception: RuntimeError: connection lost"
        )
        restored = middleware.drain_live_stream_payloads()
        if artifact_type != "magazine":
            assert restored[-1]["content"] == original
            assert restored[-1]["state"]["stream_status"] == state
        else:
            assert not any("content" in payload for payload in restored)
    assert artifact.state["viewed"] is True
    assert middleware.active_artifact_id is None


@pytest.mark.asyncio
async def test_interrupted_revision_of_empty_artifact_does_not_claim_saved_content(monkeypatch):
    artifact, writes = _install_saved_artifact(monkeypatch, "report", {})
    middleware = ArtifactMiddleware(
        conversation_id=artifact.conversation_id,
        message_id="msg_revision",
        allowed_artifact_types=_known_artifact_types(),
    )
    await middleware.process_chunk(f'<report id="{artifact.id}"><title>Unfinished</title><content>Partial')
    marker = await middleware.flush()
    assert marker == artifact_marker("report", artifact.id, "error", False)
    assert artifact.content == {}
    assert writes == []
    assert artifact.state["failure_reason"] == "stream_end_with_incomplete_tag"
    assert artifact.state["revision_failure_reason"] == "stream_end_with_incomplete_tag"


def artifact_marker(
    artifact_type: str,
    artifact_id: str,
    stream_status: str,
    has_renderable_payload: bool,
    failure_reason: str | None = None,
) -> str:
    return (
        f'<artifact-marker type="{artifact_type}" id="{artifact_id}"'
        f' stream_status="{stream_status}"'
        f' has_renderable_payload="{str(has_renderable_payload).lower()}"'
        + (f' failure_reason="{failure_reason}"' if failure_reason else "")
        + " />"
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

    async def fake_update_artifact_content_state_with_context(
        *,
        artifact_id,
        content,
        state,
        updated_by_part_id,
        validate_content=True,
        write_context=True,
        supersedes_artifact_id=None,
    ):
        captured["supersedes_artifact_id"] = supersedes_artifact_id
        artifact = await fake_update_artifact_content(
            artifact_id=artifact_id,
            content=content,
            updated_by_part_id=updated_by_part_id,
            validate_content=validate_content,
        )
        await fake_update_artifact_state(artifact_id, state)
        artifact.state = state
        return artifact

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
    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.ArtifactService.update_artifact_content_state_with_context",
        fake_update_artifact_content_state_with_context,
    )
    return captured


@pytest.mark.parametrize("closed", [True, False])
async def test_ready_revision_carries_its_explicit_predecessor_through_stream_and_rescue(monkeypatch, closed):
    captured = _install_artifact_fakes(monkeypatch, artifact_id="art_revision")
    middleware = ArtifactMiddleware(
        conversation_id="conv_revision", message_id="part_revision", allowed_artifact_types=_known_artifact_types()
    )
    xml = (
        '<draft_email supersedes="art_original"><to>alex@example.com</to>'
        "<subject>Revised coverage plan</subject><body>Could you cover Saturday?</body>"
    )
    if closed:
        xml += "</draft_email>"

    output = await middleware.process_chunk(xml)
    output += await middleware.flush()

    assert artifact_marker("draft_email", "art_revision", "complete", True) in output
    assert captured["supersedes_artifact_id"] == "art_original"
    assert captured["content_updates"][-1]["content"]["subject"] == "Revised coverage plan"


@pytest.mark.parametrize(
    "attributes",
    [
        'supersedes=""',
        'supersedes="not-an-artifact"',
        "supersedes=art_original",
        'supersedes="art_one" supersedes="art_two"',
        'supersedes="art_one" supersedes=art_two',
        'id="art_inplace" supersedes="art_original"',
    ],
)
async def test_invalid_revision_reference_is_rejected_before_stream_persistence(monkeypatch, attributes):
    captured = _install_artifact_fakes(monkeypatch, artifact_id="art_revision")
    middleware = ArtifactMiddleware(
        conversation_id="conv_revision", message_id="part_revision", allowed_artifact_types=_known_artifact_types()
    )

    assert await middleware.process_chunk("<draft_email " + attributes + ">") == ""

    assert captured["created"] == []


class TestRescueOnException:
    """The middleware exposes ``rescue_on_exception`` so a caller that hits a
    mid-stream error can still persist the partial artifact and emit a terminal
    marker before disabling the middleware."""

    @pytest.fixture
    def middleware(self):
        return ArtifactMiddleware(
            conversation_id="conv_rescue_exception",
            message_id="msg_rescue_exception",
            allowed_artifact_types=_known_artifact_types(),
        )

    @pytest.mark.asyncio
    async def test_rescue_on_exception_persists_partial_and_emits_error_marker(
        self,
        middleware,
        monkeypatch,
    ):
        captured = _install_artifact_fakes(monkeypatch, artifact_id="art_rescue_exc_001")

        # Open the artifact and stream half of the content.
        opening = await middleware.process_chunk("Here is a report: <report>")
        assert opening == (
            "Here is a report: "
            + artifact_marker(
                artifact_type="report",
                artifact_id="art_rescue_exc_001",
                stream_status="in_progress",
                has_renderable_payload=False,
            )
        )

        # First parseable field: closed <title>. The progress-marker path
        # already persists this, so the draft is not lost purely by progress.
        # The progress write is fire-and-forget; drain it before asserting.
        await middleware.process_chunk("<title>Quarterly update</title>")
        await middleware._await_partial_artifact_write()
        assert middleware.in_tag is True
        assert captured["content_updates"], "progress marker should have persisted <title>"
        assert captured["content_updates"][-1]["content"].get("title") == "Quarterly update"

        # More content arrives but the <content> field is left unclosed, then the
        # caller hits an error before the close tag of <report> arrives.
        await middleware.process_chunk("<content>Partial report text")
        exc = RuntimeError(
            "upstream connection dropped api_key=provider-secret-value Authorization: Bearer raw-provider-token"
        )
        rescued = await middleware.rescue_on_exception(exc)

        expected_error_marker = artifact_marker(
            artifact_type="report",
            artifact_id="art_rescue_exc_001",
            stream_status="error",
            has_renderable_payload=False,
        )

        assert rescued == expected_error_marker
        assert "<report>" not in rescued
        assert "<title>Quarterly update</title>" not in rescued
        assert "<content>Partial report text" not in rescued

        # Whatever the partial parser could recover (here: the closed <title>
        # field) is persisted again during rescue so the draft survives even
        # when an upstream exception preempts the normal finalize path.
        assert captured["content_updates"], "rescue should persist partial fields"
        last_update = captured["content_updates"][-1]
        assert last_update["artifact_id"] == "art_rescue_exc_001"
        assert last_update["content"].get("title") == "Quarterly update"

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
            allowed_artifact_types=_known_artifact_types(),
        )

    @pytest.mark.asyncio
    async def test_flush_mid_tag_persists_partial_and_emits_error_marker(
        self,
        middleware,
        monkeypatch,
    ):
        captured = _install_artifact_fakes(monkeypatch, artifact_id="art_rescue_flush_001")

        await middleware.process_chunk("Report begins: <report>")
        # Closed <title> field followed by an unclosed <content> — mirrors a
        # real stream that dies between two fields.
        await middleware.process_chunk("<title>Finalized title</title>")
        await middleware.process_chunk("<content>Partially written report")
        assert middleware.in_tag is True

        flushed = await middleware.flush()

        expected_error_marker = artifact_marker(
            artifact_type="report",
            artifact_id="art_rescue_flush_001",
            stream_status="error",
            has_renderable_payload=False,
        )

        assert flushed == expected_error_marker
        assert "<report>" not in flushed
        assert "<content>Partially written report" not in flushed

        # The report was persisted with the parseable title field so the user
        # can recover it from the artifact record.
        assert captured["content_updates"], "partial content should be persisted on flush"
        last_update = captured["content_updates"][-1]
        assert last_update["content"].get("title") == "Finalized title"

        # Error state records the flush-specific failure reason.
        error_states = [u for u in captured["state_updates"] if u["state"].get("stream_status") == "error"]
        assert error_states
        assert error_states[-1]["state"].get("failure_reason") == "stream_end_with_incomplete_tag"

        # Middleware is fully reset.
        assert middleware.in_tag is False
        assert middleware.buffer == ""

    @pytest.mark.asyncio
    async def test_flush_completes_deliverable_draft_missing_only_close_tag(
        self,
        monkeypatch,
    ):
        captured = _install_artifact_fakes(monkeypatch, artifact_id="art_rescue_flush_complete_001")
        # draft_email is a tenant/eval artifact, not a code default. Force the
        # streaming path so flush can complete a reviewable draft missing only
        # its closing tag.
        middleware = ArtifactMiddleware(
            conversation_id="conv_rescue_stream_end",
            message_id="msg_rescue_stream_end",
            force_streaming_artifact_types={"draft_email"},
            allowed_artifact_types=_known_artifact_types(),
        )

        await middleware.process_chunk("Draft begins: <draft_email>")
        await middleware.process_chunk(
            "<to>rebecca.martinez@adams-group.example</to>"
            "<subject>Re: Urgent: Please send the SSO configuration guide today</subject>"
            "<body>Hi Rebecca,\n\nConfirmed — I will send the latest SSO guide this afternoon.\n\nBest,\nAlex</body>"
        )
        assert middleware.in_tag is True

        flushed = await middleware.flush()

        expected_complete_marker = artifact_marker(
            artifact_type="draft_email",
            artifact_id="art_rescue_flush_complete_001",
            stream_status="complete",
            has_renderable_payload=True,
        )
        assert flushed == expected_complete_marker
        assert captured["content_updates"]
        assert "Hi Rebecca" in captured["content_updates"][-1]["content"]["body"]
        complete_states = [u for u in captured["state_updates"] if u["state"].get("stream_status") == "complete"]
        assert complete_states
        assert middleware.in_tag is False
        assert middleware.buffer == ""

    @pytest.mark.asyncio
    async def test_draft_email_partial_without_required_fields_stays_non_renderable(
        self,
        monkeypatch,
    ):
        captured = _install_artifact_fakes(monkeypatch, artifact_id="art_rescue_flush_invalid_draft_001")
        middleware = ArtifactMiddleware(
            conversation_id="conv_rescue_stream_end",
            message_id="msg_rescue_stream_end",
            force_streaming_artifact_types={"draft_email"},
            allowed_artifact_types=_known_artifact_types(),
        )

        opening = await middleware.process_chunk("Draft begins: <draft_email>")
        assert opening == (
            "Draft begins: "
            + artifact_marker(
                artifact_type="draft_email",
                artifact_id="art_rescue_flush_invalid_draft_001",
                stream_status="in_progress",
                has_renderable_payload=False,
            )
        )

        # A recipient-only partial is parseable, but it is not a usable draft.
        progress = await middleware.process_chunk("<to>rebecca@example.com</to>")
        assert progress == ""
        queued = middleware.drain_live_stream_payloads()
        assert len(queued) == 1, "recipient-only content must not queue a usable partial result"
        assert queued[0]["content"] == {}
        assert not any(update["state"].get("stream_status") == "executing" for update in captured["state_updates"])

        flushed = await middleware.flush()

        assert flushed == artifact_marker(
            artifact_type="draft_email",
            artifact_id="art_rescue_flush_invalid_draft_001",
            stream_status="error",
            has_renderable_payload=False,
        )
        assert captured["content_updates"][-1]["content"] == {"to": "rebecca@example.com"}
        assert captured["state_updates"][-1]["state"]["stream_status"] == "error"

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
            allowed_artifact_types=_known_artifact_types(),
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

        await middleware.process_chunk("Before <report>")
        overflow_payload = "x" * 128
        overflow = await middleware.process_chunk(overflow_payload)

        expected_error_marker = artifact_marker(
            artifact_type="report",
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

        await middleware.process_chunk("Before <report>")
        await middleware.process_chunk("xxxx")
        await middleware.process_chunk("xxxxx")
        await middleware.process_chunk("xxxxx")

        assert len(warnings) == 1
        assert "Stream buffer is large" in warnings[0]
