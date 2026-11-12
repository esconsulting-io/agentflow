"""Correcting authoring details must not lose a draft or leave a partial catalog save."""

import copy
import uuid

import pytest
import sqlalchemy as sa

from framework.artifacts.custom_renderer import CustomArtifactAuthoringContext
from framework.database.connection import get_database
from framework.database.migration_models import ArtifactInstance, ArtifactModel, Conversation
from framework.services import custom_artifact_service

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


async def test_corrected_details_roll_back_on_late_failure_and_saved_retry_cannot_overwrite(monkeypatch):
    db = await get_database()
    suffix = uuid.uuid4().hex[:12]
    conversation_id, draft_id, owner = f"conv_{suffix}", f"art_{suffix}", f"author-{suffix}"
    original_metadata = {
        "surface": "artifacts_settings",
        "source_id": "preserve-me",
        "custom_artifact_authoring": {"label": "Release", "description": "x" * 1025},
    }
    content = {
        "mdx": {
            "catalog_id": "basic",
            "source": (
                '@surface review catalog=basic\n@root\n<Column id="root">'
                '<Text id="title">{{/title}}</Text>'
                '<BarChart id="chart" rows="{{/rows}}" />'
                "</Column>"
            ),
        },
        "example_data": {
            "title": "Café, Québec — 東京",
            "rows": [
                {"label": "Café, Québec", "value": 37},
                {"label": "東京", "value": 75},
                {"label": "Lagos", "value": 100},
            ],
        },
    }
    async with db.async_session_factory() as session:
        session.add(
            Conversation(
                id=conversation_id,
                origin_type="user_chat",
                title="Owned draft recovery",
                origin_metadata=original_metadata,
            )
        )
        await session.flush()
        session.add(
            ArtifactInstance(
                id=draft_id,
                conversation_id=conversation_id,
                artifact_type="draft_artifact_renderer",
                content=content,
                state={},
            )
        )
        await session.commit()

    corrected = CustomArtifactAuthoringContext(label="Release", description="Show release readiness.")
    original_marker_id = custom_artifact_service.review_marker_id

    def fail_late(*_args):
        raise RuntimeError("controlled late save failure")

    monkeypatch.setattr(custom_artifact_service, "review_marker_id", fail_late)
    with pytest.raises(RuntimeError, match="controlled late save failure"):
        await custom_artifact_service.finalize_custom_artifact_draft(
            draft_id, user_id=owner, authoring_context=corrected
        )
    async with db.async_session_factory() as session:
        draft = await session.get(ArtifactInstance, draft_id)
        conversation = await session.get(Conversation, conversation_id)
        assert draft.state == {}
        assert draft.content == content
        assert conversation.origin_metadata == original_metadata
        assert (
            await session.scalar(
                sa.select(sa.func.count()).select_from(ArtifactModel).where(ArtifactModel.created_by_user_id == owner)
            )
            == 0
        )

    monkeypatch.setattr(custom_artifact_service, "review_marker_id", original_marker_id)
    catalog_id = await custom_artifact_service.finalize_custom_artifact_draft(
        draft_id, user_id=owner, authoring_context=corrected
    )
    async with db.async_session_factory() as session:
        saved_draft = await session.get(ArtifactInstance, draft_id)
        saved_state = copy.deepcopy(saved_draft.state)
    retried_id = await custom_artifact_service.finalize_custom_artifact_draft(
        draft_id,
        user_id=owner,
        authoring_context=CustomArtifactAuthoringContext(label="Do not overwrite", description="A stale retry."),
    )
    assert retried_id == catalog_id
    async with db.async_session_factory() as session:
        draft = await session.get(ArtifactInstance, draft_id)
        catalog = await session.get(ArtifactModel, catalog_id)
        conversation = await session.get(Conversation, conversation_id)
        assert draft.state == saved_state
        assert draft.state["saved_artifact_id"] == str(catalog_id)
        assert draft.content == content
        assert catalog.label == corrected.label
        assert catalog.description == corrected.description
        assert catalog.example_data == content["example_data"]
        assert catalog.mdx_source == content["mdx"]["source"]
        assert conversation.origin_metadata == {
            **original_metadata,
            "custom_artifact_authoring": corrected.model_dump(mode="json"),
        }
        assert (
            await session.scalar(
                sa.select(sa.func.count()).select_from(ArtifactModel).where(ArtifactModel.created_by_user_id == owner)
            )
            == 1
        )
