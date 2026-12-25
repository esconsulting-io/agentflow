"""Validate A2MDX attachment metadata in one tenant-scoped read before saving."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.artifacts.custom_renderer import A2mdxAssetReference
from agentflow_core.artifacts.specs import ArtifactContentValidationError
from agentflow_core.attachment_metadata import attachment_belongs_to_conversation
from agentflow_core.database.migration_models import Attachment
from agentflow_core.models.enums import FileType

_ASSET_TYPES = {
    "Image": FileType.image_types(),
    "Audio": frozenset({FileType.MP3.value, FileType.WAV.value, FileType.OGG.value, FileType.M4A.value}),
    "Video": frozenset({FileType.MP4.value, FileType.WEBM.value}),
    "Caption": frozenset({FileType.VTT.value}),
    "Document": frozenset(
        file.value
        for file in (
            FileType.PDF,
            FileType.DOCX,
            FileType.XLSX,
            FileType.CSV,
            FileType.TXT,
            FileType.MD,
            FileType.JSON,
            FileType.HTML,
        )
    ),
    "File": frozenset(file.value for file in FileType),
}


async def validate_a2mdx_assets(
    session: AsyncSession,
    references: list[A2mdxAssetReference],
    *,
    artifact_type: str,
    conversation_id: str | None,
    path_prefix: str = "content",
) -> None:
    """Runtime files belong to their chat; reusable examples check tenant existence/type."""
    if not references:
        return
    rows = await session.execute(
        select(
            Attachment.id,
            Attachment.conversation_id,
            Attachment.file_type,
            Attachment.extra_metadata["conversation_id"].label("metadata_conversation_id"),
        ).where(Attachment.id.in_({reference.file_id for reference in references}))
    )
    metadata = {row.id: row for row in rows}
    errors = []
    for reference in references:
        attachment = metadata.get(reference.file_id)
        if attachment is None or (
            conversation_id is not None
            and not attachment_belongs_to_conversation(
                conversation_id,
                row_conversation_id=attachment.conversation_id,
                metadata_conversation_id=attachment.metadata_conversation_id,
            )
        ):
            errors.append(
                {
                    "loc": (path_prefix, *reference.path),
                    "msg": (
                        "Attachment is unavailable in this chat. Use a file uploaded or generated in this chat."
                        if conversation_id is not None
                        else "Attachment does not exist. Use an existing uploaded or generated file."
                    ),
                    "type": "value_error.artifact_attachment_unavailable",
                }
            )
        elif attachment.file_type not in _ASSET_TYPES[reference.component]:
            allowed = ", ".join(sorted(_ASSET_TYPES[reference.component]))
            errors.append(
                {
                    "loc": (path_prefix, *reference.path),
                    "msg": f"{reference.component} requires a file of type: {allowed}.",
                    "type": "value_error.artifact_attachment_type",
                }
            )
    if errors:
        raise ArtifactContentValidationError(artifact_type, errors)
