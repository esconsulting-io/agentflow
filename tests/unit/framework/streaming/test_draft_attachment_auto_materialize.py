"""Tests for the generalized draft-attachment auto-materializer.

The artifact middleware applies the same ``{art_id: ...}`` resolution + metadata
enrichment to every draft type that carries an ``attachments`` field
(``draft_email``, ``draft_slack_message``, ``draft_meeting_invite``). The
``draft_email``-specific behavior is exercised in
``test_draft_email_auto_attach.py``; this file covers the slack + meeting variants
plus the carrier-set gate that lets non-attachment drafts pass through untouched.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from framework.context.tool_context import set_tenant_context
from framework.database.base import ArtifactData
from framework.streaming.artifact_middleware import (
    _ATTACHMENT_CARRIER_TYPES,
    ArtifactMiddleware,
)
from tools.attachments import save_as_file as save_as_file_module

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _artifact(
    *,
    artifact_id: str,
    artifact_type: str,
    conversation_id: str = "conv_auto_attach",
    content: dict[str, Any] | None = None,
) -> ArtifactData:
    now = datetime.now(timezone.utc)
    return ArtifactData(
        id=artifact_id,
        conversation_id=conversation_id,
        artifact_type=artifact_type,
        content=content or {},
        state={},
        created_by_part_id="part_test",
        updated_by_part_id=None,
        created_at=now,
        updated_at=now,
    )


@pytest.fixture
def middleware() -> ArtifactMiddleware:
    return ArtifactMiddleware(
        conversation_id="conv_auto_attach",
        message_id="msg_auto_attach",
    )


@pytest.fixture(autouse=True)
def _tenant_ctx() -> None:
    """Drive the middleware through the same context var stack production uses."""
    set_tenant_context(tenant_id="tenant-auto-attach", user_id=None)


@pytest.fixture
def _patch_search_attachments(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the conversation-attachments DB lookup so tests stay offline."""

    async def _empty_search(**_kwargs: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.search_attachment_files",
        _empty_search,
    )


@pytest.fixture
def capture_warnings():
    """Capture EnhancedLogger warnings (propagation is disabled by default)."""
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


async def test_attachment_carrier_set_contains_all_three_draft_types() -> None:
    """The carrier-set is the single gate the middleware checks; keep it explicit."""
    assert frozenset({"draft_email", "draft_slack_message", "draft_meeting_invite"}) == _ATTACHMENT_CARRIER_TYPES


async def test_draft_slack_message_auto_materializes_art_id(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
) -> None:
    """``draft_slack_message`` resolves a bare ``art_id`` the same way ``draft_email`` does."""
    artifact = _artifact(artifact_id="art_report_slack", artifact_type="report")

    async def _fake_materialize(**_kwargs: Any) -> dict[str, Any]:
        return {
            "file_id": "file-slack-1",
            "name": "Q1-Report.docx",
            "size": 9001,
            "content_type": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        }

    with (
        patch.object(
            save_as_file_module,
            "materialize_artifact_attachment",
            new=AsyncMock(side_effect=_fake_materialize),
        ),
        patch(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
    ):
        enriched = await middleware._enrich_attachment_carrying_content(
            "draft_slack_message",
            {"attachments": [{"art_id": "art_report_slack"}]},
        )

    [att] = enriched["attachments"]
    assert att["file_id"] == "file-slack-1"
    assert att["name"] == "Q1-Report.docx"
    assert att["size"] == 9001
    assert "art_id" not in att
    assert "format" not in att


async def test_draft_meeting_invite_auto_materializes_art_id(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
) -> None:
    """``draft_meeting_invite`` resolves a bare ``art_id`` the same way ``draft_email`` does."""
    artifact = _artifact(artifact_id="art_magazine_meeting", artifact_type="magazine")

    async def _fake_materialize(**_kwargs: Any) -> dict[str, Any]:
        return {
            "file_id": "file-meeting-1",
            "name": "Kickoff-Brief.html",
            "size": 2048,
            "content_type": "text/html",
        }

    with (
        patch.object(
            save_as_file_module,
            "materialize_artifact_attachment",
            new=AsyncMock(side_effect=_fake_materialize),
        ),
        patch(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
    ):
        enriched = await middleware._enrich_attachment_carrying_content(
            "draft_meeting_invite",
            {"attachments": [{"art_id": "art_magazine_meeting"}]},
        )

    [att] = enriched["attachments"]
    assert att["file_id"] == "file-meeting-1"
    assert att["name"] == "Kickoff-Brief.html"
    assert att["size"] == 2048
    assert "art_id" not in att
    assert "format" not in att


async def test_draft_slack_message_strips_art_id_on_failure(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
    capture_warnings: list[logging.LogRecord],
) -> None:
    """Materializer failure for a slack draft logs a warning + strips ``art_id``/``format``."""
    artifact = _artifact(artifact_id="art_dead_slack", artifact_type="report")
    boom = AsyncMock(side_effect=RuntimeError("S3 down"))

    with (
        patch.object(save_as_file_module, "materialize_artifact_attachment", new=boom),
        patch(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
    ):
        enriched = await middleware._enrich_attachment_carrying_content(
            "draft_slack_message",
            {"attachments": [{"art_id": "art_dead_slack"}]},
        )

    [att] = enriched["attachments"]
    assert "art_id" not in att
    assert "format" not in att
    failure_events = [
        r for r in capture_warnings if getattr(r, "event", None) == "draft_slack_message.auto_attach.failed"
    ]
    assert failure_events, "expected a draft_slack_message.auto_attach.failed warning"


async def test_draft_meeting_invite_strips_art_id_on_failure(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
    capture_warnings: list[logging.LogRecord],
) -> None:
    """Materializer failure for a meeting draft logs a warning + strips ``art_id``/``format``."""
    artifact = _artifact(artifact_id="art_dead_meeting", artifact_type="magazine")
    boom = AsyncMock(side_effect=RuntimeError("S3 down"))

    with (
        patch.object(save_as_file_module, "materialize_artifact_attachment", new=boom),
        patch(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
    ):
        enriched = await middleware._enrich_attachment_carrying_content(
            "draft_meeting_invite",
            {"attachments": [{"art_id": "art_dead_meeting"}]},
        )

    [att] = enriched["attachments"]
    assert "art_id" not in att
    assert "format" not in att
    failure_events = [
        r for r in capture_warnings if getattr(r, "event", None) == "draft_meeting_invite.auto_attach.failed"
    ]
    assert failure_events, "expected a draft_meeting_invite.auto_attach.failed warning"


async def test_draft_email_still_works_post_generalization(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
) -> None:
    """Regression: the email path still auto-materializes through the generalized method."""
    artifact = _artifact(artifact_id="art_email_regression", artifact_type="magazine")

    async def _fake_materialize(**_kwargs: Any) -> dict[str, Any]:
        return {
            "file_id": "file-email-regression",
            "name": "Newsletter.html",
            "size": 512,
            "content_type": "text/html",
        }

    with (
        patch.object(
            save_as_file_module,
            "materialize_artifact_attachment",
            new=AsyncMock(side_effect=_fake_materialize),
        ),
        patch(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
    ):
        enriched = await middleware._enrich_attachment_carrying_content(
            "draft_email",
            {"attachments": [{"art_id": "art_email_regression"}]},
        )

    [att] = enriched["attachments"]
    assert att["file_id"] == "file-email-regression"
    assert "art_id" not in att


@pytest.mark.parametrize(
    "carrier_type",
    ["draft_email", "draft_slack_message", "draft_meeting_invite"],
)
async def test_lookup_failed_event_uses_carrier_type(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
    capture_warnings: list[logging.LogRecord],
    carrier_type: str,
) -> None:
    """``_infer_format_from_art_id`` discriminates its lookup-failed event by carrier type.

    Metrics dashboards filter on ``{carrier_type}.auto_attach.*`` per carrier; a
    shared event name would silently miss those filters.
    """
    boom = AsyncMock(side_effect=RuntimeError("DB blip"))

    with patch(
        "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
        new=boom,
    ):
        enriched = await middleware._enrich_attachment_carrying_content(
            carrier_type,
            {"attachments": [{"art_id": f"art_lookup_{carrier_type}"}]},
        )

    [att] = enriched["attachments"]
    assert "art_id" not in att
    assert "format" not in att
    lookup_events = [
        r for r in capture_warnings if getattr(r, "event", None) == f"{carrier_type}.auto_attach.lookup_failed"
    ]
    assert lookup_events, f"expected a {carrier_type}.auto_attach.lookup_failed warning"


async def test_non_attachment_carrying_artifact_is_not_routed_through_middleware() -> None:
    """A draft type without ``attachments`` (e.g. ``draft_task``) is excluded from the carrier set,
    so the streaming pipeline never invokes the enrichment helper at all.

    The carrier-set gate is the single source of truth for which drafts get
    enriched. ``draft_task`` / ``draft_plan`` / ``draft_scheduled_task`` are
    intentionally absent so their content is never mutated by the attachment
    pipeline.
    """
    assert "draft_task" not in _ATTACHMENT_CARRIER_TYPES
    assert "draft_plan" not in _ATTACHMENT_CARRIER_TYPES
    assert "draft_scheduled_task" not in _ATTACHMENT_CARRIER_TYPES
