from __future__ import annotations

from typing import Any, cast
from uuid import UUID

from framework.mentions.defaults import (
    get_builtin_mention_by_id,
    get_builtin_mention_by_key,
    get_builtin_mention_definitions,
)
from framework.mentions.models import MentionDefinition, MentionTrigger


def _custom_ref_config(definition_id: str, key: str) -> dict[str, str]:
    return {"system": "dynamic", "type": key, "mention_type_id": definition_id}


def _row_string(row: dict[str, Any], key: str) -> str:
    value = row.get(key)
    if not isinstance(value, str):
        raise ValueError(f"mention_types.{key} must be a string")
    return value


def _row_json_object(row: dict[str, Any], key: str) -> dict[str, Any]:
    value = row.get(key)
    if not isinstance(value, dict):
        raise ValueError(f"mention_types.{key} must be an object")
    return value


def _row_to_definition(row: dict[str, Any]) -> MentionDefinition:
    definition_id = _row_string(row, "id")
    key = _row_string(row, "key")
    return MentionDefinition(
        id=definition_id,
        key=key,
        label=_row_string(row, "label"),
        description=_row_string(row, "description"),
        trigger=cast(MentionTrigger, _row_string(row, "trigger")),
        icon=_row_string(row, "icon"),
        icon_color=_row_string(row, "icon_color"),
        provider_key=_row_string(row, "provider_key"),
        source_config=_row_json_object(row, "source_config"),
        display_config=_row_json_object(row, "display_config"),
        drawer_config=_row_json_object(row, "drawer_config"),
        hover_config=_row_json_object(row, "hover_config"),
        enrichment_config=_row_json_object(row, "enrichment_config"),
        ref_config=_custom_ref_config(definition_id, key),
        is_system=False,
        created_by_user_id=row.get("created_by_user_id"),
        created_at=row.get("created_at"),
        updated_at=row.get("updated_at"),
    )


def mention_type_to_dict(definition: MentionDefinition, *, include_source_config: bool = True) -> dict[str, Any]:
    data = definition.model_dump(mode="json")
    if not include_source_config:
        data.pop("source_config", None)
    user_created = bool(definition.created_by_user_id)
    data["locked"] = not user_created
    data["source"] = "system" if definition.is_system else "tenant"
    data["origin"] = "user" if user_created else "system"
    return data


def _with_availability(definition: MentionDefinition, enabled: bool | None) -> MentionDefinition:
    return definition if enabled is None else definition.model_copy(update={"is_enabled": enabled})


async def list_mention_types(db, *, enabled_only: bool = False, session=None) -> list[MentionDefinition]:
    custom_rows = await db.list_db_mention_types(session=session)
    definitions = [*get_builtin_mention_definitions(), *(_row_to_definition(row) for row in custom_rows)]
    availability_by_key = await db.list_db_mention_type_availability(session=session)
    definitions = [
        _with_availability(definition, availability_by_key.get(definition.key)) for definition in definitions
    ]
    if enabled_only:
        definitions = [definition for definition in definitions if definition.is_enabled]
    return sorted(definitions, key=lambda definition: (definition.trigger, definition.label.lower(), definition.key))


async def get_mention_type(db, id_or_key: str) -> MentionDefinition | None:
    # System IDs use "system:<key>" and tenant row IDs are UUIDs. Mention keys cannot contain ":" or "-",
    # so this preserves direct ID lookups without creating a valid key/ID ambiguity.
    definition = get_builtin_mention_by_id().get(id_or_key) or get_builtin_mention_by_key().get(id_or_key)
    if definition is not None:
        enabled = await db.get_db_mention_type_availability(definition.key)
        return _with_availability(definition, enabled)
    try:
        UUID(id_or_key)
        row = await db.get_db_mention_type(id=id_or_key)
    except ValueError:
        row = None
    if row is None:
        row = await db.get_db_mention_type(key=id_or_key)
    if row is None:
        return None
    definition = _row_to_definition(row)
    enabled = await db.get_db_mention_type_availability(definition.key)
    return _with_availability(definition, enabled)
