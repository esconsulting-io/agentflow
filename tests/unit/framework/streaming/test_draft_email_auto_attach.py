"""Tests for the draft_email ``{art_id: ...}`` auto-materializer.

The artifact middleware splices in ``file_id``/``name``/``size``/``content_type``
when the agent passes a bare ``art_id`` reference. This frees the LLM from having
to chain ``save_as_file`` → ``draft_email``: the middleware does it on its behalf
and falls through gracefully when the artifact can't be resolved so the
send-time path can surface a real error to the user.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from framework.context.tool_context import set_tenant_context
from framework.database.base import ArtifactData
from framework.streaming.artifact_middleware import ArtifactMiddleware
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
    """The middleware's second enrichment step queries existing conversation
    uploads — stub it out so tests don't need the attachment DB."""

    async def _empty_search(**_kwargs: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(
        "framework.streaming.artifact_middleware.search_attachment_files",
        _empty_search,
    )


@pytest.fixture
def capture_warnings():
    """Capture EnhancedLogger warnings (propagation is disabled — see resolver tests)."""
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


async def test_auto_materializes_bare_art_id_attachment(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
) -> None:
    """``attachments=[{art_id: art_xxx}]`` (no file_id) is materialized inline."""
    artifact = _artifact(artifact_id="art_magazine_auto", artifact_type="magazine")

    async def _fake_materialize(**_kwargs: Any) -> dict[str, Any]:
        return {
            "file_id": "file-auto-1",
            "name": "Spring-Magazine.html",
            "size": 4321,
            "content_type": "text/html",
        }

    with (
        patch.object(
            save_as_file_module, "materialize_artifact_attachment", new=AsyncMock(side_effect=_fake_materialize)
        ),
        patch(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
    ):
        enriched = await middleware._enrich_attachment_carrying_content(
            "draft_email", {"attachments": [{"art_id": "art_magazine_auto"}]}
        )

    [att] = enriched["attachments"]
    assert att["file_id"] == "file-auto-1"
    assert att["name"] == "Spring-Magazine.html"
    assert att["size"] == 4321
    assert att["content_type"] == "text/html"
    assert "art_id" not in att
    assert "format" not in att


async def test_auto_materialize_respects_caller_supplied_format(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
) -> None:
    """When the agent specifies ``format``, the inference DB lookup is skipped."""
    spy = AsyncMock(
        return_value={
            "file_id": "file-pdf",
            "name": "Report.pdf",
            "size": 12,
            "content_type": "application/pdf",
        }
    )
    lookup_spy = AsyncMock(side_effect=AssertionError("artifact lookup must not run when format is supplied"))

    with (
        patch.object(save_as_file_module, "materialize_artifact_attachment", new=spy),
        patch("framework.streaming.artifact_middleware.ArtifactService.get_artifact", new=lookup_spy),
    ):
        await middleware._enrich_attachment_carrying_content(
            "draft_email", {"attachments": [{"art_id": "art_report_auto", "format": "pdf"}]}
        )

    spy.assert_awaited_once()
    awaited_kwargs = spy.await_args.kwargs
    assert awaited_kwargs["artifact_id"] == "art_report_auto"
    assert awaited_kwargs["fmt"] == "pdf"
    assert awaited_kwargs["tenant"] == "tenant-auto-attach"


async def test_auto_materialize_skips_when_file_id_already_present(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
) -> None:
    """If the agent already exported the artifact, leave the attachment alone."""
    untouched = AsyncMock(side_effect=AssertionError("materializer must not run when file_id is set"))
    lookup = AsyncMock(side_effect=AssertionError("artifact lookup must not run when file_id is set"))

    with (
        patch.object(save_as_file_module, "materialize_artifact_attachment", new=untouched),
        patch("framework.streaming.artifact_middleware.ArtifactService.get_artifact", new=lookup),
    ):
        enriched = await middleware._enrich_attachment_carrying_content(
            "draft_email",
            {"attachments": [{"art_id": "art_x", "file_id": "file-already", "name": "Done.html"}]},
        )

    [att] = enriched["attachments"]
    assert att["file_id"] == "file-already"
    # art_id stays — only successful materialization strips it.
    assert att["art_id"] == "art_x"


async def test_auto_materialize_falls_through_on_failure(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
    capture_warnings: list[logging.LogRecord],
) -> None:
    """Materializer failure logs loudly and strips ``art_id``/``format``.

    The send-time path surfaces the missing ``file_id`` to the user, but
    ``art_id`` is internal-only debris — downstream send paths don't consume
    it, so we never persist it onto the draft.
    """
    artifact = _artifact(artifact_id="art_dead", artifact_type="magazine")
    boom = AsyncMock(side_effect=RuntimeError("S3 down"))

    with (
        patch.object(save_as_file_module, "materialize_artifact_attachment", new=boom),
        patch(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
    ):
        enriched = await middleware._enrich_attachment_carrying_content(
            "draft_email", {"attachments": [{"art_id": "art_dead"}]}
        )

    [att] = enriched["attachments"]
    assert "file_id" not in att or att.get("file_id") is None
    assert "art_id" not in att
    assert "format" not in att
    failure_events = [r for r in capture_warnings if getattr(r, "event", None) == "draft_email.auto_attach.failed"]
    assert failure_events, "expected a draft_email.auto_attach.failed warning"


async def test_auto_materialize_warns_when_format_unresolvable(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
    capture_warnings: list[logging.LogRecord],
) -> None:
    """Unknown artifact_type with no caller-supplied format → warn + strip art_id."""
    artifact = _artifact(artifact_id="art_unknown", artifact_type="something_new")
    materialize_spy = AsyncMock(side_effect=AssertionError("must not materialize when format is unknown"))

    with (
        patch.object(save_as_file_module, "materialize_artifact_attachment", new=materialize_spy),
        patch(
            "framework.streaming.artifact_middleware.ArtifactService.get_artifact",
            new=AsyncMock(return_value=artifact),
        ),
    ):
        enriched = await middleware._enrich_attachment_carrying_content(
            "draft_email", {"attachments": [{"art_id": "art_unknown"}]}
        )

    [att] = enriched["attachments"]
    assert att == {}
    format_events = [
        r for r in capture_warnings if getattr(r, "event", None) == "draft_email.auto_attach.format_unresolved"
    ]
    assert format_events, "expected a draft_email.auto_attach.format_unresolved warning"


async def test_auto_materialize_caches_artifact_lookup_across_drafts(
    middleware: ArtifactMiddleware,
    _patch_search_attachments: None,
) -> None:
    """Two draft_email artifacts referencing the same art_id should only hit
    ``ArtifactService.get_artifact`` once for format inference."""
    artifact = _artifact(artifact_id="art_shared", artifact_type="magazine")
    materialize = AsyncMock(
        return_value={
            "file_id": "file-shared",
            "name": "Shared.html",
            "size": 1,
            "content_type": "text/html",
        }
    )
    lookup = AsyncMock(return_value=artifact)

    with (
        patch.object(save_as_file_module, "materialize_artifact_attachment", new=materialize),
        patch("framework.streaming.artifact_middleware.ArtifactService.get_artifact", new=lookup),
    ):
        await middleware._enrich_attachment_carrying_content("draft_email", {"attachments": [{"art_id": "art_shared"}]})
        await middleware._enrich_attachment_carrying_content("draft_email", {"attachments": [{"art_id": "art_shared"}]})

    assert lookup.await_count == 1
    assert materialize.await_count == 2
