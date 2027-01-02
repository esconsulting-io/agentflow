from typing import Any

from pydantic import ValidationError

from agentflow_core.artifacts import EditableContentView, artifact, authored_content
from agentflow_core.artifacts.generation_errors import AuthoredArtifactValidationError
from agentflow_core.bundled.artifacts.deck.content import DeckContent, Figure, Source, read_preview, references, render
from agentflow_core.database import connection
from agentflow_core.database.artifact_read_store import ArtifactReadStore

_MANAGED = ("snapshots",)


async def prepare_deck(
    content: dict[str, Any], previous: dict[str, Any] | None, author: authored_content.AuthoredArtifactContent
) -> dict[str, Any]:
    saved = (previous or {}).get("snapshots") or {}
    if any(k in content and content[k] != (previous or {}).get(k) for k in _MANAGED):
        raise AuthoredArtifactValidationError("Figure snapshots are supplied by the server")
    try:
        doc = content.get("document")
        if isinstance(doc, dict) and doc.keys() == {"preview_id"} and isinstance(doc["preview_id"], str):
            draft = await read_preview(author.conversation_id, doc["preview_id"])
            return DeckContent.model_validate(
                {**editable(content), "document": draft["document"], "snapshots": draft["snapshots"]}
            ).model_dump()
        source = Source.model_validate(editable(content))
        if previous and source.document == previous.get("document"):
            return {**previous, "title": source.title}
        await render(source.document)
        refs = references(source.document)
        figures = {ref: saved[ref] for ref in refs if ref in saved}
        files = {ref for ref in refs - figures.keys() if not ref.startswith("art_")}
        if files:
            uploads = await authored_content.search_attachment_files(conversation_id=author.conversation_id, limit=100)
            for upload in uploads:
                if upload["file_id"] in files and upload.get("file_type") in {".png", ".jpg", ".jpeg"}:
                    figures[upload["file_id"]] = {
                        "type": "generated_image",
                        "content": {"image_file_id": upload["file_id"], "title": upload["original_name"]},
                    }
        missing = sorted(refs - figures.keys() - files)
        if missing:
            store = ArtifactReadStore(await connection.get_database())
            rows = await store.get_artifacts_by_ids(author.conversation_id, missing)
            for row in rows:
                if row.state.get("stream_status") not in (None, "complete", "completed") or row.state.get("discarded"):
                    raise AuthoredArtifactValidationError("Use completed figures only")
                figures[row.id] = Figure.model_validate(
                    {"type": row.artifact_type, "content": row.content}
                ).model_dump()
        if refs != figures.keys():
            raise AuthoredArtifactValidationError("Use only saved figures from this conversation")
        return DeckContent(**source.model_dump(), snapshots=figures or None).model_dump()
    except ValidationError as exc:
        raise AuthoredArtifactValidationError(
            str(exc.errors(include_input=False, include_context=False, include_url=False)[:3])
        ) from exc


def editable(content: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in content.items() if key not in _MANAGED}


@artifact(
    authored_content_preparer=prepare_deck,
    server_managed_content_keys=_MANAGED,
    editable_content_view=EditableContentView(
        project=editable, restore=lambda saved, edited: {**edited, **{k: saved.get(k) for k in _MANAGED}}
    ),
    name="deck",
    label="Presentation",
    icon="presentation_chart_bar",
    default_status="Ready",
    in_progress_status="Designing",
    supports_streaming=False,
    display_mode="panel",
    content_schema=DeckContent,
    agent=["MainAgent"],
    authoring_skill="slides",
    description="Create a presentation with navigable slides, speaker notes and editable PowerPoint download. Load the deck spec for design and brand guidance.",
)
def summarize(content: dict[str, Any]) -> dict[str, Any]:
    if not content:
        return {"title": "Presentation"}
    return {"title": content["title"], "slide_count": len(content["document"]["slides"])}
