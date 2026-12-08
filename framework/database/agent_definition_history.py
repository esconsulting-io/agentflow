"""Authored agent settings history, excluding live grants and execution state."""

from copy import deepcopy
import hashlib
import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.base import DefinitionDocumentData
from framework.database.migration_models import AgentDefinitionVersion

AGENT_DEFINITION_FIELDS = (
    "name",
    "description",
    "icon",
    "llm_config",
    "memory_policy",
    "retrieval_mode",
    "additional_context",
    "max_turns",
    "voice",
    "style",
    "verbosity",
    "prompt_chips",
    "kb_retrieval_options",
)
AGENT_PRESENTATION_FIELDS = ("label", "icon_color", "animation_type")
AGENT_NULLABLE_DEFINITION_FIELDS = frozenset({"description", "icon", "additional_context", *AGENT_PRESENTATION_FIELDS})


class AgentDefinitionRevisionConflict(Exception):
    def __init__(self, current_revision: int):
        self.current_revision = current_revision
        super().__init__("Agent definition revision changed")


def agent_definition_document(row: Any) -> DefinitionDocumentData:
    metadata = row.extra_metadata or {}
    definition = {
        **{key: getattr(row, key) for key in AGENT_DEFINITION_FIELDS},
        **{key: metadata.get(key) for key in AGENT_PRESENTATION_FIELDS},
    }
    return {
        "definition": deepcopy(definition),
        "sha256": hashlib.sha256(
            json.dumps(definition, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        ).hexdigest(),
    }


def retain_agent_definition_change(
    session: AsyncSession, row: Any, before: DefinitionDocumentData, actor_user_id: str | None
) -> None:
    if row.is_system_agent or before == agent_definition_document(row):
        return
    session.add(
        AgentDefinitionVersion(
            agent_id=row.id, revision=row.revision, document=before, superseded_by_user_id=actor_user_id
        )
    )
    row.revision += 1
