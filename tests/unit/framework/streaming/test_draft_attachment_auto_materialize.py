"""Tests for the generalized draft-attachment auto-materializer.

The artifact preparer applies the same ``{art_id: ...}`` resolution + metadata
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

from framework.artifacts.authored_content import AuthoredArtifactContent, AuthoredArtifactValidationError
from framework.artifacts.defaults import load_artifact_defaults
from framework.artifacts.specs import normalize_artifact_content
from framework.context.tool_context import set_tenant_context
from framework.database.base import ArtifactData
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
def preparer() -> AuthoredArtifactContent:
    return AuthoredArtifactContent(
        conversation_id="conv_auto_attach",
    )


@pytest.fixture(autouse=True)
def _tenant_ctx() -> None:
    """Drive the preparer through the same context var stack production uses."""
    set_tenant_context(tenant_id="tenant-auto-attach")


@pytest.fixture
def _patch_search_attachments(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub the conversation-attachments DB lookup so tests stay offline."""

    async def _empty_search(**_kwargs: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(
        "framework.artifacts.authored_content.search_attachment_files",
        _empty_search,
    )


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
    preparer: AuthoredArtifactContent,
    _patch_search_attachments: None,
    artifact_type: str,
    xml_content: str,
) -> None:
    parsed = parse_artifact_xml(artifact_type, xml_content)

    enriched = await preparer.prepare(artifact_type, parsed)
    normalized = normalize_artifact_content(artifact_type, enriched)

    assert normalized["attachments"][0]["file_id"] == "file-1"
    assert normalized["attachments"][0]["name"] == "brief.pdf"


@pytest.mark.parametrize("artifact_type", ["draft_email", "draft_slack_message", "draft_meeting_invite"])
@pytest.mark.parametrize(
    "attachments",
    [
        "missing.pdf",
        "brief.pdf, notes.pdf",
        "",
        '{"file_id": "file-1", "name": "brief.pdf"}',
        {"file_id": "file-1", "name": "brief.pdf"},
        ["brief.pdf"],
        '["brief.pdf"]',
    ],
    ids=["filename", "filename-list", "empty-text", "json-object", "object", "filename-entry", "json-filename-entry"],
)
async def test_only_a_structured_attachment_list_is_accepted(
    preparer: AuthoredArtifactContent,
    _patch_search_attachments: None,
    artifact_type: str,
    attachments: Any,
) -> None:
    with pytest.raises(AuthoredArtifactValidationError, match="attachments must be a JSON array of attachment objects"):
        await preparer.prepare(artifact_type, {"attachments": attachments})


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
    preparer: AuthoredArtifactContent,
    _patch_search_attachments: None,
    artifact_type: str,
    content: dict[str, Any],
) -> None:
    enriched = await preparer.prepare(artifact_type, content)

    normalized = normalize_artifact_content(artifact_type, enriched)

    assert normalized["attachments"][0]["file_id"] is None
    assert normalized["attachments"][0]["name"] == "missing.pdf"


async def test_draft_slack_message_auto_materializes_art_id(
    preparer: AuthoredArtifactContent,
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
            "framework.artifacts.authored_content.ArtifactService.get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
    ):
        enriched = await preparer.prepare(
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
    preparer: AuthoredArtifactContent,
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
            "framework.artifacts.authored_content.ArtifactService.get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
    ):
        enriched = await preparer.prepare(
            "draft_meeting_invite",
            {"attachments": [{"art_id": "art_magazine_meeting"}]},
        )

    [att] = enriched["attachments"]
    assert att["file_id"] == "file-meeting-1"
    assert att["name"] == "Kickoff-Brief.html"
    assert att["size"] == 2048
    assert "art_id" not in att
    assert "format" not in att


@pytest.mark.parametrize("carrier_type", ["draft_email", "draft_slack_message", "draft_meeting_invite"])
async def test_materializer_failure_aborts_every_attachment_carrier(preparer, carrier_type):
    artifact = _artifact(artifact_id="art_failed_export", artifact_type="report")
    boom = RuntimeError("S3 down")
    with (
        patch.object(save_as_file_module, "materialize_artifact_attachment", new=AsyncMock(side_effect=boom)),
        patch(
            "framework.artifacts.authored_content.ArtifactService.get_artifact", new=AsyncMock(return_value=artifact)
        ),
        pytest.raises(RuntimeError) as caught,
    ):
        await preparer.prepare(carrier_type, {"attachments": [{"art_id": artifact.id}]})
    assert caught.value is boom


@pytest.mark.parametrize("format_value", [None, False, 0, "", " pdf", "pdf "])
async def test_invalid_explicit_format_cannot_silently_export_the_default(preparer, format_value):
    artifact = _artifact(artifact_id="art_explicit_format", artifact_type="report")
    materialize = AsyncMock(return_value={"file_id": "file-1", "name": "Evidence.pdf"})
    with (
        patch.object(save_as_file_module, "materialize_artifact_attachment", new=materialize),
        patch(
            "framework.artifacts.authored_content.ArtifactService.get_artifact", new=AsyncMock(return_value=artifact)
        ),
        patch("framework.artifacts.authored_content.search_attachment_files", new=AsyncMock(return_value=[])),
        pytest.raises(AuthoredArtifactValidationError, match="format must be a non-empty string without whitespace"),
    ):
        await preparer.prepare("draft_email", {"attachments": [{"art_id": artifact.id, "format": format_value}]})
    materialize.assert_not_awaited()


@pytest.mark.parametrize(
    "carrier_type",
    ["draft_email", "draft_slack_message", "draft_meeting_invite"],
)
async def test_lookup_failed_event_uses_carrier_type(
    preparer: AuthoredArtifactContent,
    _patch_search_attachments: None,
    carrier_type: str,
) -> None:
    """Artifact lookup failures are not silently converted into dropped attachments."""
    boom = AsyncMock(side_effect=RuntimeError("DB blip"))

    with (
        patch(
            "framework.artifacts.authored_content.ArtifactService.get_artifact",
            new=boom,
        ),
        pytest.raises(RuntimeError, match="DB blip"),
    ):
        await preparer.prepare(
            carrier_type,
            {"attachments": [{"art_id": f"art_lookup_{carrier_type}"}]},
        )


@pytest.mark.parametrize(
    "carrier_type",
    ["draft_email", "draft_slack_message", "draft_meeting_invite"],
)
async def test_cross_conversation_art_id_attachment_fails_before_materialization(
    preparer: AuthoredArtifactContent,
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
            "framework.artifacts.authored_content.ArtifactService.get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
        pytest.raises(ValueError, match="no resolvable format"),
    ):
        await preparer.prepare(
            carrier_type,
            {"attachments": [{"art_id": f"art_cross_conversation_{carrier_type}"}]},
        )

    materialize.assert_not_awaited()


async def test_malformed_art_id_attachment_fails_before_lookup(
    preparer: AuthoredArtifactContent,
    _patch_search_attachments: None,
) -> None:
    get_artifact = AsyncMock()

    with (
        patch(
            "framework.artifacts.authored_content.ArtifactService.get_artifact",
            new=get_artifact,
        ),
        pytest.raises(ValueError, match="invalid format"),
    ):
        await preparer.prepare(
            "draft_email",
            {"attachments": [{"art_id": "not an artifact id"}]},
        )

    get_artifact.assert_not_awaited()


@pytest.mark.parametrize("count", [100, 101])
async def test_attachment_limit_is_checked_before_lookup_or_materialization(preparer, count):
    content = {"attachments": [{"file_id": f"file-{i}", "name": f"evidence-{i}.pdf"} for i in range(count)]}
    with patch(
        "framework.artifacts.authored_content.search_attachment_files", new=AsyncMock(return_value=[])
    ) as search:
        if count == 101:
            with pytest.raises(ValueError, match="at most 100 attachments"):
                await preparer.prepare("draft_email", content)
            search.assert_not_awaited()
        else:
            prepared = await preparer.prepare("draft_email", content)
            assert len(prepared["attachments"]) == 100
            search.assert_awaited_once_with(conversation_id="conv_auto_attach", limit=100)


@pytest.mark.parametrize("artifact_type", ["report", "draft_plan", "custom_qa_type"])
async def test_non_carrier_fields_are_preserved_without_attachment_io(preparer, artifact_type):
    content = {"attachments": [{"art_id": "art_literal_data"}]}
    with patch("framework.artifacts.authored_content.search_attachment_files", new=AsyncMock()) as search:
        assert await preparer.prepare(artifact_type, content) == content
        search.assert_not_awaited()
