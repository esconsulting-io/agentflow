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
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from framework.artifacts.defaults import load_artifact_defaults
from framework.artifacts.specs import normalize_artifact_content
from framework.context.tool_context import set_tenant_context
from framework.database.base import ArtifactData
from framework.streaming.artifact_middleware import (
    _ATTACHMENT_CARRIER_TYPES,
    ArtifactMiddleware,
)
from framework.streaming.artifact_parsers import parse_artifact_xml
from tools.attachments import save_as_file as save_as_file_module

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

load_artifact_defaults()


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
    set_tenant_context(tenant_id="tenant-auto-attach")


@pytest.fixture
def _patch_search_attachments(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the conversation-attachments DB lookup so tests stay offline."""

    async def _empty_search(**_kwargs: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.search_attachment_files",
        _empty_search,
    )


async def test_attachment_carrier_set_contains_all_three_draft_types() -> None:
    """The carrier-set is the single gate the middleware checks; keep it explicit."""
    assert frozenset({"draft_email", "draft_slack_message", "draft_meeting_invite"}) == _ATTACHMENT_CARRIER_TYPES


@pytest.mark.parametrize(
    ("artifact_type", "xml_content"),
    [
        (
            "draft_email",
            "<draft_email><to>a@example.com</to><subject>Hi</subject><body>Hello</body>"
            '<attachments>[{"file_id":"file-1","name":"brief.pdf"}]</attachments></draft_email>',
        ),
        (
            "draft_slack_message",
            "<draft_slack_message><channel>C123</channel><text>Hello</text>"
            '<attachments>[{"file_id":"file-1","name":"brief.pdf"}]</attachments></draft_slack_message>',
        ),
    ],
)
async def test_structured_attachment_xml_reaches_canonical_content_validation(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
    artifact_type: str,
    xml_content: str,
) -> None:
    parsed = parse_artifact_xml(artifact_type, xml_content)

    enriched = await middleware._enrich_attachment_carrying_content(artifact_type, parsed)
    normalized = normalize_artifact_content(artifact_type, enriched)

    assert normalized["attachments"][0]["file_id"] == "file-1"
    assert normalized["attachments"][0]["name"] == "brief.pdf"


@pytest.mark.parametrize(
    ("artifact_type", "content"),
    [
        (
            "draft_email",
            {"to": "a@example.com", "subject": "Hi", "body": "Hello", "attachments": "missing.pdf"},
        ),
        (
            "draft_slack_message",
            {"channel": "C123", "text": "Hello", "attachments": "missing.pdf"},
        ),
    ],
)
async def test_unresolved_filename_fallback_remains_a_valid_draft_attachment(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
    artifact_type: str,
    content: dict[str, Any],
) -> None:
    enriched = await middleware._enrich_attachment_carrying_content(artifact_type, content)

    normalized = normalize_artifact_content(artifact_type, enriched)

    assert normalized["attachments"][0]["file_id"] is None
    assert normalized["attachments"][0]["name"] == "missing.pdf"


@pytest.mark.parametrize(
    ("artifact_type", "content"),
    [
        (
            "draft_email",
            {
                "to": "a@example.com",
                "subject": "Hi",
                "body": "Hello",
                "attachments": [{"file_id": None, "name": "missing.pdf"}],
            },
        ),
        (
            "draft_slack_message",
            {
                "channel": "C123",
                "text": "Hello",
                "attachments": [{"file_id": None, "name": "missing.pdf"}],
            },
        ),
    ],
)
async def test_structured_unresolved_attachment_reaches_content_validation(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
    artifact_type: str,
    content: dict[str, Any],
) -> None:
    enriched = await middleware._enrich_attachment_carrying_content(artifact_type, content)

    normalized = normalize_artifact_content(artifact_type, enriched)

    assert normalized["attachments"][0]["file_id"] is None
    assert normalized["attachments"][0]["name"] == "missing.pdf"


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


async def test_draft_slack_message_fails_on_materialization_failure(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
) -> None:
    """Materializer failure for a slack draft aborts the artifact save."""
    artifact = _artifact(artifact_id="art_dead_slack", artifact_type="report")
    boom = AsyncMock(side_effect=RuntimeError("S3 down"))

    with (
        patch.object(save_as_file_module, "materialize_artifact_attachment", new=boom),
        patch(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
        pytest.raises(RuntimeError, match="S3 down"),
    ):
        await middleware._enrich_attachment_carrying_content(
            "draft_slack_message",
            {"attachments": [{"art_id": "art_dead_slack"}]},
        )


async def test_draft_meeting_invite_fails_on_materialization_failure(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
) -> None:
    """Materializer failure for a meeting draft aborts the artifact save."""
    artifact = _artifact(artifact_id="art_dead_meeting", artifact_type="magazine")
    boom = AsyncMock(side_effect=RuntimeError("S3 down"))

    with (
        patch.object(save_as_file_module, "materialize_artifact_attachment", new=boom),
        patch(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
        pytest.raises(RuntimeError, match="S3 down"),
    ):
        await middleware._enrich_attachment_carrying_content(
            "draft_meeting_invite",
            {"attachments": [{"art_id": "art_dead_meeting"}]},
        )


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
    carrier_type: str,
) -> None:
    """Artifact lookup failures are not silently converted into dropped attachments."""
    boom = AsyncMock(side_effect=RuntimeError("DB blip"))

    with (
        patch(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            new=boom,
        ),
        pytest.raises(RuntimeError, match="DB blip"),
    ):
        await middleware._enrich_attachment_carrying_content(
            carrier_type,
            {"attachments": [{"art_id": f"art_lookup_{carrier_type}"}]},
        )


@pytest.mark.parametrize(
    "carrier_type",
    ["draft_email", "draft_slack_message", "draft_meeting_invite"],
)
async def test_cross_conversation_art_id_attachment_fails_before_materialization(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
    carrier_type: str,
) -> None:
    """Resolved artifacts from another conversation are not valid attachment refs."""
    artifact = _artifact(
        artifact_id=f"art_cross_conversation_{carrier_type}",
        artifact_type="report",
        conversation_id="conv_other",
    )
    materialize = AsyncMock()

    with (
        patch.object(save_as_file_module, "materialize_artifact_attachment", new=materialize),
        patch(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
        pytest.raises(ValueError, match="no resolvable format"),
    ):
        await middleware._enrich_attachment_carrying_content(
            carrier_type,
            {"attachments": [{"art_id": f"art_cross_conversation_{carrier_type}"}]},
        )

    materialize.assert_not_awaited()


async def test_malformed_art_id_attachment_fails_before_lookup(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
) -> None:
    get_artifact = AsyncMock()

    with (
        patch(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            new=get_artifact,
        ),
        pytest.raises(ValueError, match="invalid format"),
    ):
        await middleware._enrich_attachment_carrying_content(
            "draft_email",
            {"attachments": [{"art_id": "not an artifact id"}]},
        )

    get_artifact.assert_not_awaited()


async def test_non_attachment_carrying_artifact_is_not_routed_through_middleware() -> None:
    """A draft type without ``attachments`` (e.g. ``draft_task``) is excluded from the carrier set,
    so the streaming pipeline never invokes the enrichment helper at all.

    The carrier-set gate is the single source of truth for which drafts get
    enriched. ``draft_task`` / ``draft_plan`` / ``automation`` are
    intentionally absent so their content is never mutated by the attachment
    pipeline.
    """
    assert "draft_task" not in _ATTACHMENT_CARRIER_TYPES
    assert "draft_plan" not in _ATTACHMENT_CARRIER_TYPES
    assert "automation" not in _ATTACHMENT_CARRIER_TYPES
