from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from agentflow_core.mentions.defaults import (
    get_builtin_mention_by_id,
    get_builtin_mention_by_key,
    get_builtin_mention_definitions,
)
from agentflow_core.mentions.models import MentionDefinition, MentionTrigger
from agentflow_core.mentions.store import MentionTypeStore

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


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


def _with_availability(definition: MentionDefinition, available: bool | None) -> MentionDefinition:
    return definition if available is None else definition.model_copy(update={"available": available})


async def read_mention_type_rows(
    db, *, session: AsyncSession | None = None
) -> tuple[list[dict[str, Any]], dict[str, bool]]:
    custom_rows = await MentionTypeStore(db).list_db_mention_types(session=session)
    availability_by_key = await MentionTypeStore(db).list_db_mention_type_availability(session=session)
    return custom_rows, availability_by_key


def mention_types_from_rows(
    custom_rows: list[dict[str, Any]], availability_by_key: dict[str, bool], *, include_unavailable: bool
) -> list[MentionDefinition]:
    """Validate and project detached catalog rows after the caller releases its lease."""
    definitions = [*get_builtin_mention_definitions(), *(_row_to_definition(row) for row in custom_rows)]
    definitions = [
        _with_availability(definition, availability_by_key.get(definition.key)) for definition in definitions
    ]
    if not include_unavailable:
        definitions = [definition for definition in definitions if definition.available]
    return sorted(definitions, key=lambda definition: (definition.trigger, definition.label.lower(), definition.key))


async def list_mention_types(
    db, *, include_unavailable: bool, session: AsyncSession | None = None
) -> list[MentionDefinition]:
    rows, availability = await read_mention_type_rows(db, session=session)
    return mention_types_from_rows(rows, availability, include_unavailable=include_unavailable)


def _get_builtin_mention(id_or_key: str) -> MentionDefinition | None:
    # System IDs use "system:<key>" and tenant row IDs are UUIDs; neither is a valid mention key
    # ("system:" contains ":"), so system lookups never collide with tenant rows.
    return get_builtin_mention_by_id().get(id_or_key) or get_builtin_mention_by_key().get(id_or_key)


def _get_tenant_row_id(id_or_key: str) -> str | None:
    """Canonical UUID text when ``id_or_key`` parses as a tenant row id, else ``None``."""
    try:
        return str(UUID(id_or_key))
    except ValueError:
        return None


def find_mention_type_by_id(
    custom_rows: list[dict[str, Any]], availability_by_key: dict[str, bool], mention_type_id: str
) -> MentionDefinition | None:
    """``get_mention_type_by_id`` over already-read catalog rows; only the matched row is validated."""
    definition = get_builtin_mention_by_id().get(mention_type_id)
    if definition is None:
        tenant_id = _get_tenant_row_id(mention_type_id)
        row = next((row for row in custom_rows if tenant_id is not None and row["id"] == tenant_id), None)
        if row is None:
            return None
        definition = _row_to_definition(row)
    return _with_availability(definition, availability_by_key.get(definition.key))


async def get_mention_type_by_id(db, mention_type_id: str) -> MentionDefinition | None:
    """Look up a mention type by its canonical id: ``system:<key>`` for system types, the row UUID otherwise."""
    definition = get_builtin_mention_by_id().get(mention_type_id)
    if definition is None:
        tenant_id = _get_tenant_row_id(mention_type_id)
        row = None if tenant_id is None else await MentionTypeStore(db).get_db_mention_type(id=tenant_id)
        if row is None:
            return None
        definition = _row_to_definition(row)
    return _with_availability(definition, await MentionTypeStore(db).get_db_mention_type_availability(definition.key))


async def get_mention_type(db, id_or_key: str) -> MentionDefinition | None:
    """Look up a mention reference's type by system id, system key, tenant row id, then tenant row key.

    Mention references in message content carry a type key or id; catalog routes use ``get_mention_type_by_id``.
    """
    definition = _get_builtin_mention(id_or_key)
    if definition is not None:
        return _with_availability(
            definition, await MentionTypeStore(db).get_db_mention_type_availability(definition.key)
        )
    tenant_id = _get_tenant_row_id(id_or_key)
    row = None if tenant_id is None else await MentionTypeStore(db).get_db_mention_type(id=tenant_id)
    if row is None:
        row = await MentionTypeStore(db).get_db_mention_type(key=id_or_key)
    if row is None:
        return None
    definition = _row_to_definition(row)
    return _with_availability(definition, await MentionTypeStore(db).get_db_mention_type_availability(definition.key))
