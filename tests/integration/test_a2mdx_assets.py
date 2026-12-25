"""Authoring rejects unusable file references before writes, with bounded metadata reads."""

import copy
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.app.artifacts.custom_artifact_service import (
    CustomArtifactDraftInvalidError,
    finalize_custom_artifact_draft,
)
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.assets import validate_a2mdx_assets
from agentflow_core.artifacts.custom_renderer import (
    CustomArtifactDefinition,
    a2mdx_asset_references,
)
from agentflow_core.artifacts.specs import ArtifactContentValidationError
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import (
    ArtifactModel,
    Attachment,
    Conversation,
    ConversationGrant,
)

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


@pytest.fixture
async def asset_world():
    db = await get_database()
    suffix = uuid.uuid4().hex
    conversation_id, other_id, authoring_id = (f"conv_{kind}_{suffix}" for kind in ("asset", "other", "author"))
    owner, type_name = f"writer_{suffix}", f"custom_artifact_{suffix}"
    files = {
        kind: str(uuid.uuid4())
        for kind in ("image", "audio", "video", "caption", "text", "foreign", "orphan", "missing")
    }
    source = (
        '@surface assets catalog=basic\n@root\n<Column id="assets">'
        '<Image id="image" file="{{/image}}" alt="{{/alt}}" />'
        '<Audio id="audio" file="{{/audio}}" label="Recording" />'
        '<Video id="video" file="{{/video}}" label="Review" captions="{{/captions}}" />'
        '<Document id="document" label="Brief" file="{{/document}}" />'
        '<File id="file" label="Supplied captions" file="{{/file}}" />'
        "</Column>"
    )
    content = {
        "image": {"file_id": files["image"]},
        "document": {"file_id": files["text"]},
        "file": {"file_id": files["caption"]},
        "audio": {"file_id": files["audio"]},
        "video": {"file_id": files["video"]},
        "captions": [{"file_id": files["caption"], "language": "en", "label": "English", "default": True}],
        "alt": "Café, Québec & 東京 — supplied evidence",
    }
    async with db.async_session_factory() as session:
        session.add_all(
            [
                Conversation(id=conversation_id, origin_type="user_chat", owner_user_id=owner),
                Conversation(id=other_id, origin_type="user_chat", owner_user_id=owner),
                Conversation(
                    id=authoring_id,
                    origin_type="user_chat",
                    owner_user_id=owner,
                    origin_metadata={
                        "surface": "artifacts_settings",
                        "custom_artifact_authoring": {"label": "Asset review", "description": "Review supplied media."},
                    },
                ),
            ]
        )
        await session.flush()
        session.add(
            ConversationGrant(
                id=f"grant_{suffix}",
                conversation_id=conversation_id,
                grantee_type="user",
                grantee_id=owner,
                access_level="owner",
            )
        )
        for kind, extension in {
            "image": ".png",
            "audio": ".mp3",
            "video": ".mp4",
            "caption": ".vtt",
            "text": ".txt",
            "foreign": ".png",
            "orphan": ".png",
        }.items():
            session.add(
                Attachment(
                    id=files[kind],
                    conversation_id=None if kind == "orphan" else other_id if kind == "foreign" else conversation_id,
                    filename=f"{kind}{extension}",
                    file_type=extension,
                    file_size=10,
                    extra_metadata={"conversation_id": conversation_id},
                )
            )
        session.add(
            ArtifactModel(
                id=uuid.uuid4(),
                name=type_name,
                label="Asset review",
                description="Review supplied media.",
                body="Use the supplied media references.",
                mdx_source=source,
                example_data=content,
                supports_streaming=False,
                available=True,
            )
        )
        await session.commit()
    return db, conversation_id, authoring_id, owner, type_name, files, source, content


@pytest.mark.parametrize("count", [0, 1, 32])
async def test_reference_metadata_reads_stay_constant_for_repeated_and_many_images(asset_world, count):
    db, conversation_id, _authoring, _owner, _type, files, _source, _content = asset_world
    file_ids = [files["image"], *(str(uuid.uuid4()) for _ in range(max(0, count - 1)))][:count]
    async with db.async_session_factory() as session:
        session.add_all(
            Attachment(
                id=file_id,
                conversation_id=conversation_id,
                filename="evidence.png",
                file_type=".png",
                file_size=10,
            )
            for file_id in file_ids[1:]
        )
        await session.commit()
    content = {f"photo{index}": {"file_id": file_id} for index, file_id in enumerate(file_ids)}
    if count:
        content["repeated"] = {"file_id": file_ids[0]}
    keys = list(content)
    source = (
        '@surface images catalog=basic\n@root\n<Column id="images">'
        + "".join(f'<Image id="{key}" file="{{{{/{key}}}}}" alt="Evidence" />' for key in keys)
        + "</Column>"
    )
    if not count:
        source = '@surface images catalog=basic\n@root\n<Text id="empty">No images</Text>'
    definition = CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": content}
    )
    references = a2mdx_asset_references(definition.mdx.source, dict(definition.example_data))
    assert len(references) == (count + 1 if count else 0)
    statements = []

    def record(_connection, _cursor, statement, parameters, _context, _executemany):
        statements.append((statement, parameters))

    sa.event.listen(db.engine.sync_engine, "before_cursor_execute", record)
    try:
        async with db.async_session_factory() as session:
            await validate_a2mdx_assets(session, references, artifact_type="images", conversation_id=conversation_id)
    finally:
        sa.event.remove(db.engine.sync_engine, "before_cursor_execute", record)
    assert len(statements) == (1 if count else 0)
    if count:
        assert len([value for value in statements[0][1] if value in file_ids]) == count


async def test_invalid_runtime_references_cannot_create_or_replace_saved_content(asset_world):
    db, conversation_id, _authoring, owner, type_name, files, _source, content = asset_world
    artifact = await ArtifactService.create_artifact_with_context(conversation_id, type_name, content, "part_assets")
    failures = [
        ("image", files["missing"], "value_error.artifact_attachment_unavailable"),
        ("image", files["foreign"], "value_error.artifact_attachment_unavailable"),
        ("image", files["text"], "value_error.artifact_attachment_type"),
        ("audio", files["video"], "value_error.artifact_attachment_type"),
        ("video", files["audio"], "value_error.artifact_attachment_type"),
        ("captions", files["text"], "value_error.artifact_attachment_type"),
        ("document", files["video"], "value_error.artifact_attachment_type"),
        ("file", files["missing"], "value_error.artifact_attachment_unavailable"),
        ("file", files["foreign"], "value_error.artifact_attachment_unavailable"),
    ]
    for field, file_id, error_type in failures:
        invalid = copy.deepcopy(content)
        if field == "captions":
            invalid[field][0]["file_id"] = file_id
        else:
            invalid[field]["file_id"] = file_id
        for writer in ("create", "create_context", "replace", "replace_context", "user_edit"):
            with pytest.raises(ArtifactContentValidationError) as error:
                if writer == "create":
                    await ArtifactService.create_artifact(conversation_id, type_name, invalid, "part_rejected")
                elif writer == "create_context":
                    await ArtifactService.create_artifact_with_context(
                        conversation_id, type_name, invalid, "part_rejected"
                    )
                elif writer == "replace":
                    await ArtifactService.update_artifact_content(artifact.id, invalid, "part_rejected")
                elif writer == "replace_context":
                    await ArtifactService.update_artifact_content_state_with_context(
                        artifact.id, invalid, {"stream_status": "complete"}, "part_rejected"
                    )
                else:
                    await ArtifactService.update_artifact_content_for_user(artifact.id, invalid, "part_rejected", owner)
            expected_path = ("content", field, 0, "file_id") if field == "captions" else ("content", field, "file_id")
            expected_message = (
                "Attachment is unavailable in this chat. Use a file uploaded or generated in this chat."
                if error_type == "value_error.artifact_attachment_unavailable"
                else {
                    "image": "Image requires a file of type: .jpeg, .jpg, .png, .webp.",
                    "audio": "Audio requires a file of type: .m4a, .mp3, .ogg, .wav.",
                    "video": "Video requires a file of type: .mp4, .webm.",
                    "captions": "Caption requires a file of type: .vtt.",
                    "document": "Document requires a file of type: .csv, .docx, .html, .json, .md, .pdf, .txt, .xlsx.",
                }[field]
            )
            assert error.value.errors == [{"loc": expected_path, "msg": expected_message, "type": error_type}]
            assert "file_id" in error.value.feedback
            unchanged = await ArtifactReadStore(db).get_artifact(artifact.id)
            assert unchanged.content == content
            assert unchanged.updated_by_part_id is None
    assert [saved.id for saved in await ArtifactReadStore(db).get_artifacts_by_conversation(conversation_id)] == [
        artifact.id
    ]
    orphan_revision = {**content, "image": {"file_id": files["orphan"]}}
    updated = await ArtifactService.update_artifact_content_state_with_context(
        artifact.id, orphan_revision, {"stream_status": "complete"}, "part_orphan"
    )
    assert updated.content == orphan_revision
    assert updated.updated_by_part_id == "part_orphan"


async def test_reusable_examples_allow_other_chats_but_recheck_deleted_files_at_save(asset_world):
    db, _conversation_id, authoring_id, owner, _type_name, files, source, content = asset_world
    async with db.async_session_factory() as session:
        session.add(
            ArtifactModel(
                id=uuid.uuid4(),
                name="draft_artifact_renderer",
                label="Custom artifact draft",
                description="Review a reusable definition.",
                requires_review=True,
                review_resolves_on=["saved"],
                actions={"saved": "saved_at"},
            )
        )
        await session.commit()
    example = {**content, "image": {"file_id": files["foreign"]}}
    definition = {"mdx": {"catalog_id": "basic", "source": source}, "example_data": example}
    draft = await ArtifactService.create_artifact(authoring_id, "draft_artifact_renderer", definition, "part_author")
    async with db.async_session_factory() as session:
        original_file = (
            (await session.execute(sa.select(Attachment.__table__).where(Attachment.id == files["foreign"])))
            .mappings()
            .one()
        )
        await session.execute(sa.delete(Attachment).where(Attachment.id == files["foreign"]))
        await session.commit()
    with pytest.raises(CustomArtifactDraftInvalidError, match="example_data.image.file_id: Attachment does not exist"):
        await finalize_custom_artifact_draft(draft.id, user_id=owner)
    saved = await ArtifactReadStore(db).get_artifact(draft.id)
    assert saved.content == definition
    assert not saved.state.get("saved", False)
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                sa.select(sa.func.count()).select_from(ArtifactModel).where(ArtifactModel.created_by_user_id == owner)
            )
            == 0
        )
        await session.execute(Attachment.__table__.insert().values(**dict(original_file)))
        await session.commit()
    catalog_id = await finalize_custom_artifact_draft(draft.id, user_id=owner)
    async with db.async_session_factory() as session:
        catalog = await session.get(ArtifactModel, catalog_id)
        assert catalog.example_data == example
        assert catalog.mdx_source == source
        assert catalog.created_by_user_id == owner
    saved = await ArtifactReadStore(db).get_artifact(draft.id)
    assert saved.state["saved"] is True
    assert saved.state["saved_artifact_id"] == str(catalog_id)


async def test_map_detail_images_cannot_bypass_chat_access_on_creation_or_revision(asset_world):
    db, conversation_id, _authoring, _owner, type_name, files, _source, _content = asset_world
    source = (
        '@surface places catalog=basic\n@root\n<Map id="map" markers="{{/places}}">'
        '<Image id="photo" file="{{/point.photo}}" alt="Supplied photo" /></Map>'
    )
    point = {"lat": 45.5, "lng": -73.6, "details": {"photo": {"file_id": files["image"]}}}
    content = {"places": [point]}
    async with db.async_session_factory() as session:
        await session.execute(
            sa.update(ArtifactModel)
            .where(ArtifactModel.name == type_name)
            .values(mdx_source=source, example_data=content)
        )
        await session.commit()
    saved = await ArtifactService.create_artifact_with_context(conversation_id, type_name, content, "part_map")
    invalid = {"places": [point, {**point, "details": {"photo": {"file_id": files["foreign"]}}}]}
    for write in ("create", "revise"):
        with pytest.raises(ArtifactContentValidationError) as error:
            if write == "create":
                await ArtifactService.create_artifact_with_context(conversation_id, type_name, invalid, "part_denied")
            else:
                await ArtifactService.update_artifact_content(saved.id, invalid, "part_denied")
        assert error.value.errors == [
            {
                "loc": ("content", "places", 1, "details", "photo", "file_id"),
                "msg": "Attachment is unavailable in this chat. Use a file uploaded or generated in this chat.",
                "type": "value_error.artifact_attachment_unavailable",
            }
        ]
    assert (await ArtifactReadStore(db).get_artifact(saved.id)).content == content
    assert [artifact.id for artifact in await ArtifactReadStore(db).get_artifacts_by_conversation(conversation_id)] == [
        saved.id
    ]
