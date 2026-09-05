"""Canonical Prompt Builder catalog projection."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json
from typing import Any, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field

from framework.logging.enhanced_logger import get_logger
from framework.prompts.block_registry import PromptBlockRegistration, PromptBlockRegistry, prompt_block_registry
from framework.prompts.configuration import project_prompt_composition
from framework.prompts.errors import PromptBlockContractError
from framework.prompts.metadata_overrides import prompt_block_registrations_with_overrides
from framework.prompts.user_templates import USER_PROMPT_TEMPLATE_INPUTS, validate_user_prompt_template

logger = get_logger()

PromptBlockLane = Literal["agent_instructions", "conversation_context", "user_turn_context", "reminders"]
PROMPT_BLOCK_LANE_ORDER: tuple[PromptBlockLane, ...] = (
    "agent_instructions",
    "conversation_context",
    "user_turn_context",
    "reminders",
)
_PROMPT_BLOCK_LANE_RANK = {lane: index for index, lane in enumerate(PROMPT_BLOCK_LANE_ORDER)}
DEFAULT_AGENT_PROMPT_BLOCK_IDS: tuple[str, ...] = (
    "execution_protocol",
    "communication",
    "answer_format",
    "data_provenance",
    "tool_guidance",
    "artifact_reuse",
    "cached_results",
    "mentions",
    "citations",
    "error_handling",
    "available_artifacts",
    "available_skills",
    "available_wiki",
)


class PromptBlockCapabilities(BaseModel):
    model_config = ConfigDict(extra="forbid")

    can_edit: bool
    can_remove: bool
    can_reorder: bool
    can_duplicate: bool
    can_change_placement: bool


class PromptTemplateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    placeholder: str
    description: str
    availability: Literal["always", "contextual"]
    sensitive: bool


class PromptBlockCatalogItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    label: str
    description: str
    category: str
    block_type: Literal["static", "dynamic"]
    source_kind: Literal["literal", "template", "managed_runtime"]
    ownership: Literal["framework", "tenant", "agent"]
    lane: PromptBlockLane
    body: str | None
    message: Literal["system", "user"]
    mode: Literal["cached", "real_time"]
    scope: Literal["conversation", "turn"]
    tags: list[str]
    order: int | None
    ttl: int | None
    enabled: bool
    revision: int | None = Field(default=None, ge=1)
    owner_agent_id: str | None
    # True when a code registration or an active shared (non-agent-owned) row
    # backs this block, so an agent-owned shadow can be reset to that baseline.
    has_shared_baseline: bool
    slot_id: str
    slot_index: int = Field(ge=0)
    used_inputs: list[str]
    capabilities: PromptBlockCapabilities


class PromptBlockSnapshot(TypedDict):
    block_id: str
    body: str | None
    description: str
    message: str
    type: str
    mode: str
    scope: str
    tags: list[str]
    order: int | None
    ttl: int | None
    enabled: bool


def prompt_block_lane(*, block_type: str, message: str, tags: list[str]) -> PromptBlockLane:
    if message == "system" and block_type == "static":
        return "agent_instructions"
    if message == "system":
        return "conversation_context"
    if "reminder" in tags:
        return "reminders"
    return "user_turn_context"


def _source_kind(*, block_type: str, body: str | None, registration: PromptBlockRegistration | None) -> str:
    if block_type == "static":
        return "literal"
    if body is not None:
        return "template"
    if block_type == "dynamic" or (registration is not None and registration.builder is not None):
        return "managed_runtime"
    return "literal"


def prompt_block_catalog_item(
    *,
    registration: PromptBlockRegistration | None,
    row: Mapping[str, Any] | None,
    shared_block_enabled: Mapping[str, bool] | None = None,
) -> PromptBlockCatalogItem:
    if registration is None and row is None:
        raise ValueError("A prompt catalog item requires a registration or DB row")
    if registration is not None:
        name = registration.name
    else:
        assert row is not None
        name = str(row["name"])

    def row_value(key: str, default: Any) -> Any:
        return row[key] if row is not None and key in row else default

    block_type = str(row_value("type", registration.block_type if registration is not None else "static"))
    body = row_value("body", row_value("content", registration.content if registration is not None else None))
    description = str(row_value("description", registration.description if registration is not None else ""))
    message = str(row_value("message", registration.message if registration is not None else "system"))
    mode = str(row_value("mode", registration.mode if registration is not None else "cached"))
    scope = str(row_value("scope", registration.scope if registration is not None else "conversation"))
    tags = list(row_value("tags", list(registration.tags) if registration is not None else []))
    order = row_value("order", registration.order if registration is not None else None)
    ttl = row_value("ttl", registration.ttl if registration is not None else None)
    enabled = bool(row_value("enabled", registration.enabled if registration is not None else True))
    owner_agent_id = row_value("owner_agent_id", None)
    configurable = registration.configurable if registration is not None else True
    ownership = "agent" if owner_agent_id is not None else ("tenant" if row is not None else "framework")
    managed_runtime = block_type == "dynamic" and body is None
    source_kind = _source_kind(block_type=block_type, body=body, registration=registration)
    used_names = validate_user_prompt_template(body) if source_kind == "template" and isinstance(body, str) else set()
    if owner_agent_id is None:
        has_shared_baseline = True
    elif shared_block_enabled is not None:
        has_shared_baseline = shared_block_enabled.get(name, False)
    else:
        has_shared_baseline = registration is not None and registration.enabled
    return PromptBlockCatalogItem(
        id=name,
        label=name.replace("_", " ").replace("-", " ").title(),
        description=description,
        category=registration.category if registration is not None else "custom",
        block_type=block_type,
        source_kind=source_kind,
        ownership=ownership,
        lane=prompt_block_lane(block_type=block_type, message=message, tags=tags),
        body=body if isinstance(body, str) else None,
        message=message,
        mode=mode,
        scope=scope,
        tags=tags,
        order=order if isinstance(order, int) and not isinstance(order, bool) else None,
        ttl=ttl if isinstance(ttl, int) and not isinstance(ttl, bool) else None,
        enabled=enabled,
        revision=int(row["revision"]) if row is not None and "revision" in row else None,
        owner_agent_id=str(owner_agent_id) if owner_agent_id is not None else None,
        has_shared_baseline=has_shared_baseline,
        slot_id="",
        slot_index=0,
        used_inputs=[item["name"] for item in USER_PROMPT_TEMPLATE_INPUTS if item["name"] in used_names],
        capabilities=PromptBlockCapabilities(
            can_edit=configurable and not managed_runtime,
            can_remove=configurable,
            can_reorder=configurable,
            can_duplicate=configurable and not managed_runtime,
            can_change_placement=configurable and not managed_runtime,
        ),
    )


def build_prompt_block_catalog(
    *,
    agent_name: str,
    role: Any = None,
    prompt_block_overrides: Mapping[str, Mapping[str, Any]] | None = None,
    db_prompt_blocks: list[Mapping[str, Any]] | None = None,
    registry: PromptBlockRegistry | None = None,
    shared_block_enabled: Mapping[str, bool] | None = None,
) -> list[PromptBlockCatalogItem]:
    """Build the canonical catalog projection shared by API, preview, and runtime.

    ``shared_block_enabled`` carries the state of shared rows that agent-owned
    shadows in ``db_prompt_blocks`` may hide, so
    ``has_shared_baseline`` stays accurate for shadowed blocks.
    """
    registry = registry or prompt_block_registry
    overrides = prompt_block_overrides or {}
    rows_by_name = {str(row["name"]): row for row in db_prompt_blocks or []}
    registrations = prompt_block_registrations_with_overrides(
        agent_name=agent_name,
        role=role,
        registrations=registry.list(
            None if overrides else agent_name,
            role=role,
            renderable_only=True,
        ),
        overrides=overrides,
    )
    items = [
        prompt_block_catalog_item(
            registration=registration,
            row=override if overrides else rows_by_name.get(registration.name),
            shared_block_enabled=shared_block_enabled,
        )
        for registration, override in registrations
    ]
    registered_names = {item.id for item in items}
    items.extend(
        prompt_block_catalog_item(
            registration=None,
            row=row,
            shared_block_enabled=shared_block_enabled,
        )
        for block_id, row in {**overrides, **rows_by_name}.items()
        if block_id not in registered_names and isinstance(row, Mapping) and "name" in row
    )
    # Lane is the first-order placement contract. ``order`` only orders blocks
    # within a lane; allowing a global order to move a user-turn block ahead
    # of the system lane makes the API projection disagree with the SPA's
    # lane editor and with runtime message assembly.
    ordered = sorted(
        items,
        key=lambda item: (
            _PROMPT_BLOCK_LANE_RANK[item.lane],
            item.order if item.order is not None else 10_000,
            item.id,
        ),
    )
    return assign_prompt_block_slots(ordered)


def build_agent_prompt_block_catalog(
    *,
    agent_name: str,
    owner_agent_id: str | None,
    db_prompt_blocks: list[dict[str, Any]],
    role: Any = None,
) -> list[PromptBlockCatalogItem]:
    """Project shared rows plus one agent's owned snapshots into its catalog."""
    from framework.prompts.db_blocks import filter_db_prompt_blocks_for_agent, registered_prompt_block_overrides

    targeted_shared_rows = filter_db_prompt_blocks_for_agent(
        db_prompt_blocks,
        agent_name,
        include_disabled=True,
        include_all_dynamic_overrides=False,
    )
    shared_block_enabled = {
        registration.name: registration.enabled
        for registration in prompt_block_registry.list(
            agent_name,
            role=role,
            renderable_only=True,
        )
    }
    shared_block_enabled.update(
        {row["name"]: row["enabled"] for row in targeted_shared_rows if row["owner_agent_id"] is None}
    )
    rows = filter_db_prompt_blocks_for_agent(
        db_prompt_blocks,
        agent_name,
        owner_agent_id=owner_agent_id,
        include_disabled=True,
    )
    overrides = registered_prompt_block_overrides(rows)
    return build_prompt_block_catalog(
        agent_name=agent_name,
        role=role,
        prompt_block_overrides=overrides,
        db_prompt_blocks=rows,
        shared_block_enabled=shared_block_enabled,
    )


def assign_prompt_block_slots(items: list[PromptBlockCatalogItem]) -> list[PromptBlockCatalogItem]:
    """Assign immutable lane segments separated by locked block anchors."""
    slot_indexes: dict[PromptBlockLane, int] = {}
    projected: list[PromptBlockCatalogItem] = []
    for item in items:
        slot_index = slot_indexes.get(item.lane, 0)
        if item.capabilities.can_reorder:
            slot_id = f"{item.lane}:{slot_index}"
        else:
            slot_id = f"{item.lane}:locked:{item.id}"
            slot_indexes[item.lane] = slot_index + 1
        projected.append(item.model_copy(update={"slot_id": slot_id, "slot_index": slot_index}))
    return projected


def prompt_catalog_revision(items: list[PromptBlockCatalogItem]) -> str:
    payload = {
        "blocks": [item.model_dump(mode="json") for item in items],
        "available_inputs": list(USER_PROMPT_TEMPLATE_INPUTS),
    }
    return hashlib.sha256(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def project_prompt_block_ids(
    items: list[PromptBlockCatalogItem],
    selected_block_ids: list[str],
) -> list[str]:
    """Validate persisted selections and insert locked blocks at canonical anchors."""
    return project_prompt_composition(
        [
            {
                "id": item.id,
                "slot_id": item.slot_id,
                "locked": not item.capabilities.can_remove,
                "enabled": item.enabled,
            }
            for item in items
        ],
        selected_block_ids,
    )


def default_prompt_block_ids(
    items: list[PromptBlockCatalogItem],
    agent_name: str | None = None,
) -> list[str]:
    """Return the exact neutral composition for every new agent.

    Registered blocks with ``default_enabled=False`` are excluded here — they
    stay catalog-visible and explicitly enableable, but never join a default
    composition.

    When ``agent_name`` is given, also folds in every *static* block
    registered with an explicit ``agents=[...]`` that names this agent (e.g.
    a ``recommendations_role`` block scoped to ``RecommendationsAgent``).
    Static blocks are ``configurable`` by default, so
    ``project_prompt_block_ids`` never re-inserts them on its own — a seeded
    composition must list them explicitly or they silently never render for
    that agent. ``DEFAULT_AGENT_PROMPT_BLOCK_IDS`` is a fixed, hand-authored
    sequence whose entries' registered ``order`` values do not themselves
    increase monotonically (``execution_protocol`` is order 50 but leads
    ``communication`` at order 40), so re-sorting the combined list by
    ``order`` would silently reshuffle the global defaults. Instead, the
    global defaults keep their exact fixed sequence, and each agent-scoped
    block is inserted immediately before the first global default (walked in
    that fixed sequence) whose own registered order exceeds it — a tie keeps
    the global default first. A block whose order is not less than any
    global default's lands after all of them. Multiple agent-scoped blocks
    are placed among themselves by that same order. Callers that omit
    ``agent_name`` get exactly the global-only composition, unchanged.
    """
    by_id = {item.id: item for item in items}
    default_ids = [
        block_id
        for block_id in DEFAULT_AGENT_PROMPT_BLOCK_IDS
        if (reg := prompt_block_registry.get_block(block_id)) is None or reg.default_enabled
    ]
    unavailable = [block_id for block_id in default_ids if block_id not in by_id or not by_id[block_id].enabled]
    if unavailable:
        raise PromptBlockContractError(f"Default prompt blocks are unavailable: {', '.join(unavailable)}")
    if agent_name is None:
        return default_ids

    seen = set(default_ids)
    agent_scoped_ids: list[str] = []
    for item in items:
        if item.id in seen or not item.enabled:
            continue
        reg = prompt_block_registry.get_block(item.id)
        if reg is None or reg.block_type != "static" or not reg.default_enabled:
            continue
        if not reg.agents or agent_name not in reg.agents:
            continue
        agent_scoped_ids.append(item.id)
        seen.add(item.id)
    if not agent_scoped_ids:
        return default_ids

    def order_of(block_id: str) -> int:
        reg = prompt_block_registry.get_block(block_id)
        return reg.order if reg is not None and reg.order is not None else 10_000

    pending = sorted(agent_scoped_ids, key=order_of)
    combined: list[str] = []
    pending_index = 0
    for block_id in default_ids:
        block_order = order_of(block_id)
        while pending_index < len(pending) and order_of(pending[pending_index]) < block_order:
            combined.append(pending[pending_index])
            pending_index += 1
        combined.append(block_id)
    combined.extend(pending[pending_index:])
    return combined


def prompt_block_snapshots(
    items: list[PromptBlockCatalogItem],
    selected_block_ids: list[str],
) -> list[PromptBlockSnapshot]:
    """Materialize the effective authored configuration as agent-owned rows.

    Managed runtime blocks intentionally keep ``body=None`` so their generated
    request data remains live while their assignment and placement are frozen.
    """
    by_id = {item.id: item for item in items}
    return [
        {
            "block_id": block_id,
            "body": item.body,
            "description": item.description,
            "message": item.message,
            "type": item.block_type,
            "mode": item.mode,
            "scope": item.scope,
            "tags": list(item.tags),
            "order": item.order,
            "ttl": item.ttl,
            "enabled": item.enabled,
        }
        for block_id in project_prompt_block_ids(items, selected_block_ids)
        if (item := by_id[block_id]).enabled
    ]


def resolve_effective_prompt_block_ids(
    items: list[PromptBlockCatalogItem],
    selected_block_ids: list[str],
) -> list[str]:
    """Project a persisted composition exactly.

    Any stale, managed, disabled, or misordered selection raises
    ``PromptBlockContractError``.
    """
    if not isinstance(selected_block_ids, list):
        raise PromptBlockContractError("block_ids must be a list")
    return project_prompt_block_ids(items, selected_block_ids)


__all__ = [
    "PromptBlockCapabilities",
    "PromptBlockCatalogItem",
    "PromptBlockLane",
    "PromptBlockSnapshot",
    "PromptTemplateInput",
    "PROMPT_BLOCK_LANE_ORDER",
    "assign_prompt_block_slots",
    "build_agent_prompt_block_catalog",
    "build_prompt_block_catalog",
    "default_prompt_block_ids",
    "project_prompt_block_ids",
    "prompt_block_snapshots",
    "resolve_effective_prompt_block_ids",
    "prompt_catalog_revision",
    "prompt_block_catalog_item",
    "prompt_block_lane",
]
