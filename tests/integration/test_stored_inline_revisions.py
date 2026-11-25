"""Conversations saved while inline ``supersedes=`` and ``id=`` revisions existed keep reading, replaying and rendering.

Inline revisions are no longer produced, but stored rows keep their shapes: a predecessor review marker resolved by a
supersede carries ``superseded_by_artifact_ids``, and a failed in-place revision left its saved content under
``failure_reason="revision_failed"``. Assistant text stored only ``<artifact-marker>`` references, never the raw tags.
"""

from __future__ import annotations

from collections.abc import Iterator
import json
from typing import Any

import pytest
from sqlalchemy import text

from app.endpoints.conversations import _build_timeline_from_parts
from framework.agents import history_rebuilder
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.database.base import ConversationPartData
from framework.database.connection import get_async_session, get_database
from framework.services.artifact_service import ArtifactService
from framework.services.conversation_service import ConversationService
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.shared_cache import SharedCache
from scripts.sync_system_catalog import register_runtime_catalog_modules
from tests.fixtures.conversation_history import insert_historical_conversation_parts

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]


@pytest.fixture
def _isolated_history_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        history_rebuilder, "_history_cache", SharedCache(cache_name="stored_revision_replay_test", ttl_sec=60)
    )


def _marker(artifact_id: str, stream_status: str, failure_reason: str | None = None) -> str:
    reason = f' failure_reason="{failure_reason}"' if failure_reason else ""
    return (
        f'<artifact-marker type="draft_email" id="{artifact_id}" stream_status="{stream_status}" '
        f'has_renderable_payload="true"{reason} />'
    )


def _strings(node: Any) -> Iterator[str]:
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _strings(value)
    elif isinstance(node, list):
        for item in node:
            yield from _strings(item)


async def _review_markers(conversation_id: str) -> dict[str, Any]:
    return {
        marker.source_id: marker
        for marker in await (await get_database()).list_conversation_markers(conversation_id)
        if marker.kind == "needs_review"
    }


async def test_stored_supersede_and_failed_in_place_revisions_replay_render_and_stay_resolved(
    bootstrapped_tenant: str,  # noqa: ARG001 - binds the tenant
    _isolated_history_cache: None,
) -> None:
    """Fails when a conversation holding pre-removal revision data stops rebuilding into history or rendering as a
    timeline, when its saved artifacts stop reading, or when an interaction reopens a review a supersede retired."""
    register_runtime_catalog_modules()
    await bootstrap_tenant(await get_database())
    conversation = await ConversationService.create_conversation(title="stored inline revisions")
    original = await ArtifactService.create_artifact_with_context(
        conversation_id=conversation.id,
        artifact_type="draft_email",
        content={"to": "dana@example.com", "subject": "Renewal", "body": "First draft."},
        created_by_part_id="msg_stored_original",
    )
    replacement = await ArtifactService.create_artifact_with_context(
        conversation_id=conversation.id,
        artifact_type="draft_email",
        content={"to": "dana@example.com", "subject": "Renewal", "body": "Revised draft."},
        created_by_part_id="msg_stored_replacement",
    )
    failed_revision = await ArtifactService.create_artifact_with_context(
        conversation_id=conversation.id,
        artifact_type="draft_email",
        content={"to": "lee@example.com", "subject": "Agenda", "body": "Saved before the revision failed."},
        created_by_part_id="msg_stored_failed",
    )
    async with get_async_session() as session, session.begin():
        await session.execute(
            text("""
                UPDATE conversation_markers SET state = 'resolved', resolved_at = now(),
                    value = value || jsonb_build_object(
                        'superseded_by_artifact_ids', jsonb_build_array(CAST(:replacement AS text)),
                        'superseded_review_was_active', true)
                WHERE conversation_id = :conversation_id AND kind = 'needs_review' AND source_id = :original
            """),
            {"conversation_id": conversation.id, "original": original.id, "replacement": replacement.id},
        )
        await session.execute(
            text("UPDATE artifact_instances SET state = state || CAST(:state AS jsonb) WHERE id = :id"),
            {
                "id": failed_revision.id,
                "state": json.dumps(
                    {
                        "stream_status": "error",
                        "failure_reason": "revision_failed",
                        "revision_failure_reason": "stream_end_with_incomplete_tag",
                    }
                ),
            },
        )

    started_at = utc_now_naive()
    texts = {
        "agent-original": f"Here is the draft.\n\n{_marker(original.id, 'complete')}",
        "agent-replacement": f"Revised.\n\n{_marker(replacement.id, 'complete')}",
        "agent-failed": f"Revising the agenda.\n\n{_marker(failed_revision.id, 'error', 'revision_failed')}",
    }
    parts = []
    for index, (suffix, content) in enumerate(texts.items()):
        parts.append(
            ConversationPartData(
                id=f"{conversation.id}-user-{index}",
                conversation_id=conversation.id,
                part_type="user",
                seq=100 + index * 2,
                content=f"Request {index}",
                started_at=started_at,
            )
        )
        parts.append(
            ConversationPartData(
                id=f"{conversation.id}-{suffix}",
                conversation_id=conversation.id,
                part_type="agent_text",
                seq=101 + index * 2,
                call_id=f"root_{index}",
                content=content,
                started_at=started_at,
            )
        )
    await insert_historical_conversation_parts(*parts)

    history = await history_rebuilder.rebuild(conversation.id)
    assistant_text = "\n".join(str(message.get("content")) for message in history if message.get("role") == "assistant")
    for artifact in (original, replacement, failed_revision):
        assert artifact.id in assistant_text

    timeline = _build_timeline_from_parts(
        parts=await ConversationService.get_conversation_parts(conversation.id, limit=None), metrics=[]
    )
    rendered = "\n".join(_strings(timeline))
    for artifact in (original, replacement, failed_revision):
        assert artifact.id in rendered

    kept = await ArtifactService.get_artifact(failed_revision.id)
    assert kept is not None
    assert (kept.content["body"], kept.state["failure_reason"]) == (
        "Saved before the revision failed.",
        "revision_failed",
    )

    await ArtifactService.update_artifact_state(original.id, {"viewed": True})
    markers = await _review_markers(conversation.id)
    assert markers[original.id].state == "resolved"
    assert markers[original.id].value["superseded_by_artifact_ids"] == [replacement.id]
    assert markers[replacement.id].state == "active"
