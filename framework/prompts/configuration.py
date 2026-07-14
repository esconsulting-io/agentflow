"""
Shared validation helpers for prompt configuration payloads.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from framework.prompts.errors import PromptBlockContractError

CUSTOM_INSTRUCTIONS_BLOCK_ID = "custom_instructions"

# Stable semantic identities for blocks materialized from legacy agent prompt
# fields. Rendering and the import service key off these, never off block names.
LEGACY_SYSTEM_PROMPT_ORIGIN_KEY = "legacy.system_prompt"
LEGACY_CUSTOM_INSTRUCTIONS_ORIGIN_KEY = "legacy.custom_instructions"


def validate_prompt_block_ids(
    value: Any,
    *,
    field_name: str = "prompt block IDs",
) -> list[str]:
    if not isinstance(value, list):
        raise PromptBlockContractError(f"{field_name} must be a list")

    validated: list[str] = []
    seen: set[str] = set()
    for index, block_id in enumerate(value):
        if not isinstance(block_id, str):
            raise PromptBlockContractError(f"{field_name} at index {index} must be a string")
        if not block_id:
            raise PromptBlockContractError(f"{field_name} at index {index} cannot be blank")
        if block_id != block_id.strip():
            raise PromptBlockContractError(
                f"{field_name} at index {index} cannot contain leading or trailing whitespace"
            )
        if block_id in seen:
            raise PromptBlockContractError(f"duplicate {field_name} value {block_id!r}")
        validated.append(block_id)
        seen.add(block_id)
    return validated


def validate_prompt_custom_instructions(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise PromptBlockContractError("custom_instructions must be a string")
    if not value:
        raise PromptBlockContractError("custom_instructions cannot be blank")
    if value != value.strip():
        raise PromptBlockContractError("custom_instructions cannot contain leading or trailing whitespace")
    return value


def block_ids_with_custom_instructions(
    block_ids: Any,
    custom_instructions: Any,
) -> list[str]:
    """Validate ordered block IDs and sync the virtual custom-instructions block."""
    validated_block_ids = validate_prompt_block_ids(block_ids, field_name="block_ids")
    if validate_prompt_custom_instructions(custom_instructions) is not None:
        if CUSTOM_INSTRUCTIONS_BLOCK_ID in validated_block_ids:
            return validated_block_ids
        validated_block_ids.append(CUSTOM_INSTRUCTIONS_BLOCK_ID)
        return validated_block_ids
    return [block_id for block_id in validated_block_ids if block_id != CUSTOM_INSTRUCTIONS_BLOCK_ID]


def project_prompt_composition(
    entries: list[Mapping[str, Any]],
    selected_block_ids: list[str],
) -> list[str]:
    """Validate configurable selections and insert enabled managed anchors."""
    selected = validate_prompt_block_ids(selected_block_ids, field_name="selected_block_ids")
    by_id = {entry["id"]: entry for entry in entries}
    if len(by_id) != len(entries):
        raise PromptBlockContractError("Prompt composition entries contain duplicate ids")
    unavailable = [block_id for block_id in selected if block_id not in by_id]
    if unavailable:
        raise PromptBlockContractError(f"block_ids reference unavailable blocks: {unavailable}")
    locked = [block_id for block_id in selected if bool(by_id[block_id]["locked"])]
    if locked:
        raise PromptBlockContractError(f"block_ids cannot include managed blocks: {locked}")
    disabled = [block_id for block_id in selected if not bool(by_id[block_id]["enabled"])]
    if disabled:
        raise PromptBlockContractError(f"block_ids cannot include disabled blocks: {disabled}")
    slot_rank: dict[str, int] = {}
    for entry in entries:
        if not bool(entry["locked"]) and entry["slot_id"] not in slot_rank:
            slot_rank[str(entry["slot_id"])] = len(slot_rank)
    selected_slots = [str(by_id[block_id]["slot_id"]) for block_id in selected]
    if selected_slots != sorted(selected_slots, key=slot_rank.__getitem__):
        raise PromptBlockContractError("block_ids cannot reorder blocks across locked slots")
    selected_by_slot: dict[str, list[str]] = {}
    for block_id in selected:
        selected_by_slot.setdefault(str(by_id[block_id]["slot_id"]), []).append(block_id)
    projected: list[str] = []
    emitted_slots: set[str] = set()
    for entry in entries:
        block_id = str(entry["id"])
        if not bool(entry["enabled"]):
            continue
        if bool(entry["locked"]):
            projected.append(block_id)
            continue
        slot_id = str(entry["slot_id"])
        if slot_id not in emitted_slots:
            projected.extend(selected_by_slot.get(slot_id, []))
            emitted_slots.add(slot_id)
    return projected
