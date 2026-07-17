from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
import uuid

import pytest

from framework.services import custom_artifact_service

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _Transaction:
    async def __aenter__(self):
        return None

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return False


class _Session:
    def __init__(self, *scalars):
        self.scalars = list(scalars)
        self.added = []
        self.executed = []
        self.catalog_row = None

    def begin(self):
        return _Transaction()

    async def scalar(self, _query):
        return self.scalars.pop(0)

    async def get(self, _model, _row_id):
        return self.catalog_row

    def add(self, row):
        self.added.append(row)

    async def execute(self, statement):
        self.executed.append(statement)


def _patch_session(monkeypatch: pytest.MonkeyPatch, session: _Session) -> None:
    @asynccontextmanager
    async def _get_async_session():
        yield session

    monkeypatch.setattr(custom_artifact_service, "get_async_session", _get_async_session)


@pytest.mark.asyncio
async def test_finalize_uses_authoritative_conversation_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draft = SimpleNamespace(
        id="draft-1",
        artifact_type="draft_artifact_renderer",
        conversation_id="conversation-1",
        content={
            "render_spec": {
                "version": 1,
                "sections": [
                    {
                        "key": "overview",
                        "title": "Overview",
                        "fields": [
                            {
                                "key": "health",
                                "label": "Health",
                                "kind": "status",
                                "options": [
                                    {"value": "healthy", "label": "Healthy", "tone": "positive"},
                                    {"value": "at_risk", "label": "At risk", "tone": "warning"},
                                ],
                            },
                            {
                                "key": "priority",
                                "label": "Priority",
                                "kind": "select",
                                "options": [
                                    {"value": "high", "label": "High"},
                                    {"value": "low", "label": "Low"},
                                ],
                            },
                        ],
                    }
                ],
            },
            "example_content": {"health": "healthy", "priority": "high"},
        },
        state={},
        updated_at=None,
    )
    conversation = SimpleNamespace(
        origin_metadata={
            "surface": "artifacts_settings",
            "custom_artifact_authoring": {
                "label": "Account snapshot",
                "description": "Summarize account health.",
                "available": False,
            },
        },
        updated_at=None,
        replay_version=3,
    )
    session = _Session(draft, conversation)
    _patch_session(monkeypatch, session)

    artifact_id = await custom_artifact_service.finalize_custom_artifact_draft(
        "draft-1",
        user_id="auth0|user",
    )

    catalog = session.added[0]
    assert catalog.id == artifact_id
    assert catalog.name == f"custom_artifact_{artifact_id.hex}"
    assert catalog.label == "Account snapshot"
    assert catalog.description == "Summarize account health."
    assert catalog.available is False
    assert catalog.supports_streaming is False
    assert catalog.render_spec["version"] == 1
    assert catalog.render_spec["sections"][0]["fields"][0]["key"] == "health"
    assert catalog.actions == {}
    assert "<custom_artifact_" in catalog.body
    assert draft.state["saved"] is True
    assert draft.state["saved_artifact_id"] == str(artifact_id)
    assert conversation.replay_version == 4
    assert len(session.executed) == 1


@pytest.mark.asyncio
async def test_finalize_retry_returns_existing_catalog_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_id = uuid.uuid4()
    draft = SimpleNamespace(
        id="draft-1",
        artifact_type="draft_artifact_renderer",
        conversation_id="conversation-1",
        content={},
        state={
            "saved": True,
            "saved_at": "2026-07-16T12:00:00+00:00",
            "saved_artifact_id": str(artifact_id),
        },
    )
    session = _Session(draft)
    session.catalog_row = SimpleNamespace(is_active=True)
    _patch_session(monkeypatch, session)

    result = await custom_artifact_service.finalize_custom_artifact_draft(
        "draft-1",
        user_id="auth0|user",
    )

    assert result == artifact_id
    assert session.added == []
    assert session.executed == []


@pytest.mark.asyncio
async def test_finalize_rejects_drafts_outside_artifact_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draft = SimpleNamespace(
        id="draft-1",
        artifact_type="draft_artifact_renderer",
        conversation_id="conversation-1",
        content={},
        state={},
    )
    conversation = SimpleNamespace(origin_metadata={"surface": "playground"})
    _patch_session(monkeypatch, _Session(draft, conversation))

    with pytest.raises(
        custom_artifact_service.CustomArtifactDraftInvalidError,
        match="not created from Artifacts settings",
    ):
        await custom_artifact_service.finalize_custom_artifact_draft(
            "draft-1",
            user_id="auth0|user",
        )
