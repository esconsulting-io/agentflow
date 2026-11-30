"""Physical authored type history, separate from live grants and artifact instances."""

import hashlib
import json
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ARTIFACT_DEFINITION_FIELDS = (
    "name",
    "description",
    "body",
    "label",
    "icon",
    "default_status",
    "in_progress_status",
    "actions",
    "requires_review",
    "review_resolves_on",
    "supports_streaming",
    "display_mode",
    "summarizer_name",
    "render_spec",
    "example_content",
    "mdx_source",
    "example_data",
)


class ArtifactTypeRevisionConflict(Exception):
    def __init__(self, current_revision: int):
        self.current_revision = current_revision
        super().__init__("Artifact type revision changed")


def artifact_definition_document(row: dict[str, Any]) -> dict[str, Any]:
    definition = {key: row[key] for key in ARTIFACT_DEFINITION_FIELDS}
    return {
        "definition": definition,
        "sha256": hashlib.sha256(
            json.dumps(definition, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        ).hexdigest(),
    }


async def archive_artifact_definition(session: AsyncSession, row: dict[str, Any], actor: str | None) -> None:
    await session.execute(
        text("""
            INSERT INTO artifact_definition_versions (artifact_type_id, revision, document, superseded_by_user_id)
            VALUES (CAST(:id AS uuid), :revision, CAST(:document AS jsonb), :actor)
        """),
        {
            "id": row["id"],
            "revision": row["revision"],
            "document": json.dumps(artifact_definition_document(row)),
            "actor": actor,
        },
    )
