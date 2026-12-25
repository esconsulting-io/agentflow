"""Stored prompt definitions, independent of current assignments, availability, and owner identity."""

from datetime import datetime
import hashlib
import json
from typing import Any, TypedDict

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.base import DefinitionDocumentData
from agentflow_core.database.migration_models import PromptBlockDefinitionVersion
from agentflow_core.utils.json_types import JsonObject

PROMPT_DEFINITION_FIELDS = ("description", "message", "type", "mode", "scope", "tags", "order", "ttl", "body")


class PromptBlockVersionValues(TypedDict):
    """Insert values for the revision a prompt-block write supersedes."""

    prompt_block_id: str
    revision: int
    document: DefinitionDocumentData
    superseded_by_user_id: str | None


class PriorPromptBlockVersionValues(PromptBlockVersionValues):
    """Insert values for the already-superseded revision kept in ``previous``."""

    superseded_at: datetime | None


def prompt_definition_document(name: str, definition: JsonObject) -> DefinitionDocumentData:
    source = {"name": name, **{key: definition[key] for key in PROMPT_DEFINITION_FIELDS if key in definition}}
    return {
        "definition": source,
        "sha256": hashlib.sha256(
            json.dumps(source, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        ).hexdigest(),
    }


def capture_prompt_block_history(
    row: Any, actor_user_id: str | None
) -> tuple[PromptBlockVersionValues, PriorPromptBlockVersionValues | None]:
    values = {
        key: getattr(row, {"type": "block_type", "order": "order_index"}.get(key, key))
        for key in PROMPT_DEFINITION_FIELDS
    }
    current: PromptBlockVersionValues = {
        "prompt_block_id": row.id,
        "revision": row.revision,
        "document": prompt_definition_document(row.name, values),
        "superseded_by_user_id": actor_user_id,
    }
    previous: PriorPromptBlockVersionValues | None = None
    if row.revision > 1 and isinstance(row.previous, dict):
        previous = {
            "prompt_block_id": row.id,
            "revision": row.revision - 1,
            "document": prompt_definition_document(row.name, row.previous),
            "superseded_by_user_id": None,
            "superseded_at": row.updated_at,
        }
    return current, previous


async def persist_prompt_block_history(
    session: AsyncSession, captures: list[tuple[PromptBlockVersionValues, PriorPromptBlockVersionValues | None]]
) -> None:
    if not captures:
        return
    previous = [prior for _current, prior in captures if prior is not None]
    if previous:
        # The one-step snapshot can overlap an already retained historical revision.
        await session.execute(
            insert(PromptBlockDefinitionVersion)
            .values(previous)
            .on_conflict_do_nothing(index_elements=["prompt_block_id", "revision"])
        )
    # A collision for a newly superseded revision is a writer-integrity error, never an upsert.
    await session.execute(insert(PromptBlockDefinitionVersion).values([current for current, _prior in captures]))
