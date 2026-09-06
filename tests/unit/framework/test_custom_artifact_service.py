from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
import uuid

import pytest

from framework.artifacts.custom_renderer import CustomArtifactAuthoringContext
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
            "mdx": {
                "catalog_id": "basic",
                "source": (
                    "@surface account-snapshot catalog=basic\n\n"
                    "@data\n"
                    '{"health":"healthy","priority":"high"}\n\n'
                    "@root\n"
                    '<Column id="root">\n'
                    '  <Text id="health">{{/health}}</Text>\n'
                    '  <Text id="priority">{{/priority}}</Text>\n'
                    "</Column>"
                ),
            },
            "example_data": {"health": "healthy", "priority": "high"},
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
    assert catalog.available is True
    assert catalog.supports_streaming is False
    assert catalog.default_status == "Ready"
    assert catalog.in_progress_status == "Composing"
    assert catalog.mdx_source == draft.content["mdx"]["source"]
    assert catalog.example_data == {"health": "healthy", "priority": "high"}
    assert catalog.actions == {}
    assert "<custom_artifact_" in catalog.body
    assert draft.state["saved"] is True
    assert draft.state["saved_artifact_id"] == str(artifact_id)
    assert conversation.replay_version == 4
    assert len(session.executed) == 1


def test_custom_artifact_authoring_context_defaults_to_available() -> None:
    context = CustomArtifactAuthoringContext.model_validate(
        {
            "label": "Account snapshot",
            "description": "Summarize account health.",
        }
    )

    assert context.available is True


@pytest.mark.asyncio
async def test_finalize_rejects_legacy_renderer_drafts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    draft = SimpleNamespace(
        id="draft-legacy",
        artifact_type="draft_artifact_renderer",
        conversation_id="conversation-legacy",
        content={
            "render_spec": {
                "version": 1,
                "sections": [
                    {
                        "key": "summary",
                        "title": "Summary",
                        "fields": [
                            {"key": "title", "label": "Title", "kind": "text"},
                            {
                                "key": "amount",
                                "label": "Amount",
                                "kind": "currency",
                                "currency": "USD",
                            },
                        ],
                    }
                ],
            },
            "example_content": {"title": "Renewal", "amount": 240000},
        },
        state={},
        updated_at=None,
    )
    conversation = SimpleNamespace(
        origin_metadata={
            "surface": "artifacts_settings",
            "custom_artifact_authoring": {
                "label": "Renewal summary",
                "description": "Summarize a renewal.",
            },
        },
        updated_at=None,
        replay_version=1,
    )
    session = _Session(draft, conversation)
    _patch_session(monkeypatch, session)

    with pytest.raises(custom_artifact_service.CustomArtifactDraftInvalidError, match="definition is invalid"):
        await custom_artifact_service.finalize_custom_artifact_draft(
            "draft-legacy",
            user_id="auth0|user",
        )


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
    session.catalog_row = SimpleNamespace(is_active=False)
    _patch_session(monkeypatch, session)

    result = await custom_artifact_service.finalize_custom_artifact_draft(
        "draft-1",
        user_id="auth0|user",
    )

    assert result == artifact_id
    assert session.added == []
    assert session.executed == []


@pytest.mark.asyncio
async def test_finalize_retry_returns_existing_catalog_row_normalizes_uuid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_id = uuid.UUID("999a21a0-eb39-4a8a-b5bc-fac2e55ce730")
    draft = SimpleNamespace(
        id="draft-1",
        artifact_type="draft_artifact_renderer",
        conversation_id="conversation-1",
        content={},
        state={
            "saved": True,
            "saved_at": "2026-07-16T12:00:00+00:00",
            "saved_artifact_id": "999a21a0-eb39-4a8a-b5bc-fac2e55ce730",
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
