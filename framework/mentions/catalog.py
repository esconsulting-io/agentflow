from __future__ import annotations

from typing import Any
from uuid import UUID

from framework.mentions.defaults import BUILTIN_MENTION_BY_ID, BUILTIN_MENTION_BY_KEY, BUILTIN_MENTION_DEFINITIONS
from framework.mentions.models import MentionDefinition


def _custom_ref_config(definition_id: str, key: str) -> dict[str, str]:
    return {"system": "dynamic", "type": key, "mention_type_id": definition_id}


def _row_to_definition(row: dict[str, Any]) -> MentionDefinition:
    definition_id = str(row["id"])
    key = str(row["key"])
    return MentionDefinition(
        id=definition_id,
        key=key,
        label=row["label"],
        description=row.get("description") or "",
        trigger=row.get("trigger") or "@",
        icon=row.get("icon") or "alternate_email",
        icon_color=row.get("icon_color") or "gray",
        provider_key=row.get("provider_key") or "static",
        source_config=row.get("source_config") or {},
        display_config=row.get("display_config") or {},
        drawer_config=row.get("drawer_config") or {},
        enrichment_config=row.get("enrichment_config") or {},
        ref_config=_custom_ref_config(definition_id, key),
        is_system=False,
        is_enabled=bool(row.get("is_enabled", True)),
        created_by_user_id=row.get("created_by_user_id"),
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
    )


def mention_type_to_dict(definition: MentionDefinition) -> dict[str, Any]:
    data = definition.model_dump(mode="json")
    data["locked"] = definition.is_system
    data["source"] = "system" if definition.is_system else "tenant"
    return data


async def list_mention_types(db, *, enabled_only: bool = False) -> list[MentionDefinition]:
    custom_rows = await db.list_db_mention_types()
    definitions = [*BUILTIN_MENTION_DEFINITIONS, *(_row_to_definition(row) for row in custom_rows)]
    if enabled_only:
        definitions = [definition for definition in definitions if definition.is_enabled]
    return sorted(definitions, key=lambda definition: (definition.trigger, definition.label.lower(), definition.key))


async def get_mention_type(db, id_or_key: str) -> MentionDefinition | None:
    if id_or_key in BUILTIN_MENTION_BY_ID:
        return BUILTIN_MENTION_BY_ID[id_or_key]
    normalized = id_or_key.strip().lower()
    if normalized in BUILTIN_MENTION_BY_KEY:
        return BUILTIN_MENTION_BY_KEY[normalized]
    try:
        UUID(id_or_key)
        row = await db.get_db_mention_type(id=id_or_key)
    except ValueError:
        row = None
    if row is None:
        row = await db.get_db_mention_type(key=normalized)
    return _row_to_definition(row) if row else None
