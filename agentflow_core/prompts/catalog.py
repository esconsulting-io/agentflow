"""Canonical Prompt Builder catalog projection."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import hashlib
import json
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from agentflow_core.agent_catalog.definitions import agent_definitions
from agentflow_core.catalog_scope_policy import can_manage_catalog_owner
from agentflow_core.installation.contributions import extension_contribution_registry
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.prompts.block_registry import (
    PromptBlockRegistration,
    PromptBlockRegistry,
    prompt_block_registry,
    registration_placement,
)
from agentflow_core.prompts.block_selection import filter_db_prompt_blocks_for_agent, registered_prompt_block_overrides
from agentflow_core.prompts.metadata_overrides import (
    UNORDERED_PROMPT_BLOCK_ORDER,
    prompt_block_registrations_with_overrides,
)
from agentflow_core.prompts.user_templates import USER_PROMPT_TEMPLATE_INPUTS, validate_user_prompt_template
from agentflow_core.utils.prompt_errors import PromptBlockContractError
from agentflow_core.utils.prompt_validation import validate_prompt_block_ids

if TYPE_CHECKING:
    from agentflow_core.database.base import PromptBlockDefinition
    from agentflow_core.database.prompt_store import PromptBlockSnapshot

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
    # Direct-only output grammar: last of the behaviour blocks, before the tenant-static catalogs.
    "ui_core",
    "available_artifacts",
    "available_skills",
    "available_wiki",
    "available_knowledge_bases",
    "memory_guidance",
    "current_conversation",
)


class PromptBlockCapabilities(BaseModel):
    model_config = ConfigDict(extra="forbid")

    can_edit: bool
    can_remove: bool
    can_reorder: bool
    can_duplicate: bool
    can_change_placement: bool


class PromptBlockCatalogItem(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_serialization_defaults_required=True)

    id: str
    label: str
    description: str
    category: str
    block_type: Literal["static", "dynamic"]
    source_kind: Literal["literal", "template", "managed_runtime"]
    owner_scope: dict[str, str] | None = None
    can_manage: bool = False
    ownership: Literal["framework", "tenant", "agent"]
    lane: PromptBlockLane
    body: str | None
    message: Literal["system", "user"]
    mode: Literal["cached", "real_time"]
    scope: Literal["conversation", "turn"]
    tags: list[str]
    order: int | None
    ttl: int | None
    available: bool
    revision: int | None = Field(default=None, ge=1)
    owner_agent_id: str | None
    # True when a code registration or an active shared (non-agent-owned) row
    # backs this block, so an agent-owned shadow can be reset to that baseline.
    has_shared_baseline: bool
    slot_id: str
    slot_index: int = Field(ge=0)
    used_inputs: list[str]
    capabilities: PromptBlockCapabilities
    # Effective ``agents=`` targeting: a shared row's retarget wins over the
    # registration. Internal to default composition, so it stays out of the
    # API projection and the catalog revision.
    target_agents: list[str] = Field(exclude=True)


def prompt_block_lane(*, block_type: str, message: str, tags: list[str]) -> PromptBlockLane:
    if message == "system" and block_type == "static":
        return "agent_instructions"
    if message == "system":
        return "conversation_context"
    if "reminder" in tags:
        return "reminders"
    return "user_turn_context"


def _source_kind(*, block_type: str, body: str | None) -> Literal["literal", "template", "managed_runtime"]:
    if block_type == "static":
        return "literal"
    if body is not None:
        return "template"
    return "managed_runtime"


def prompt_block_catalog_item(
    *,
    registration: PromptBlockRegistration | None,
    row: PromptBlockDefinition | None,
    shared_block_available: Mapping[str, bool] | None = None,
) -> PromptBlockCatalogItem:
    """Project one block: a DB row's fields replace its code registration's."""
    if row is not None:
        name = row.name
        block_type = row.type
        body = row.body
        description = row.description
        message = row.message
        mode = row.mode
        scope = row.scope
        tags = list(row.tags)
        order = row.order
        ttl = row.ttl
        available = row.available
        owner_agent_id = row.owner_agent_id
        # Agent-owned rows always store ``agents=[]`` (``ck_prompt_blocks_owner_agents_exclusive``);
        # only a shared row carries targeting.
        target_agents = (
            list(row.agents) if owner_agent_id is None else list(registration.agents if registration else [])
        )
    elif registration is not None:
        name = registration.name
        block_type = registration.block_type
        body = registration.content
        description = registration.description
        placement = registration_placement(registration, None)
        message = placement.message
        mode = placement.mode
        scope = placement.scope
        tags = list(registration.tags)
        order = registration.order
        ttl = registration.ttl
        available = True
        owner_agent_id = None
        target_agents = list(registration.agents)
    else:
        raise ValueError("A prompt catalog item requires a registration or DB row")
    configurable = registration.configurable if registration is not None else True
    ownership = "agent" if owner_agent_id is not None else ("tenant" if row is not None else "framework")
    managed_runtime = block_type == "dynamic" and body is None
    # A persisted runtime snapshot contains metadata only. Its builder must still be installed.
    if managed_runtime and (registration is None or registration.builder is None):
        available = False
    source_kind = _source_kind(block_type=block_type, body=body)
    used_names = validate_user_prompt_template(body) if source_kind == "template" and isinstance(body, str) else set()
    if owner_agent_id is None:
        has_shared_baseline = True
    elif shared_block_available is not None:
        has_shared_baseline = shared_block_available.get(name, False)
    else:
        has_shared_baseline = registration is not None
    return PromptBlockCatalogItem(
        id=name,
        label=name.replace("_", " ").replace("-", " ").title(),
        description=description,
        category=registration.category if registration is not None else "custom",
        block_type=block_type,
        source_kind=source_kind,
        ownership=ownership,
        owner_scope=row.owner_scope if row is not None else None,
        can_manage=can_manage_catalog_owner(row.owner_scope if row is not None else None),
        lane=prompt_block_lane(block_type=block_type, message=message, tags=tags),
        body=body,
        message=message,
        mode=mode,
        scope=scope,
        tags=tags,
        order=order,
        ttl=ttl,
        available=available,
        revision=row.revision if row is not None else None,
        owner_agent_id=owner_agent_id,
        has_shared_baseline=has_shared_baseline,
        slot_id="",
        slot_index=0,
        used_inputs=[item.name for item in USER_PROMPT_TEMPLATE_INPUTS if item.name in used_names],
        capabilities=PromptBlockCapabilities(
            can_edit=configurable and not managed_runtime,
            can_remove=configurable,
            can_reorder=configurable,
            can_duplicate=configurable and not managed_runtime,
            can_change_placement=configurable and not managed_runtime,
        ),
        target_agents=target_agents,
    )


def build_prompt_block_catalog(
    *,
    agent_name: str,
    role: Any = None,
    prompt_block_overrides: Mapping[str, PromptBlockDefinition] | None = None,
    db_prompt_blocks: list[PromptBlockDefinition] | None = None,
    registry: PromptBlockRegistry | None = None,
    shared_block_available: Mapping[str, bool] | None = None,
) -> list[PromptBlockCatalogItem]:
    """Build the canonical catalog projection shared by API, preview, and runtime.

    ``shared_block_available`` carries the state of shared rows that agent-owned
    shadows in ``db_prompt_blocks`` may hide, so
    ``has_shared_baseline`` stays accurate for shadowed blocks.
    """
    registry = registry or prompt_block_registry
    overrides = prompt_block_overrides or {}
    rows_by_name = {row.name: row for row in db_prompt_blocks or []}
    registrations = prompt_block_registrations_with_overrides(
        agent_name=agent_name,
        role=role,
        registrations=registry.list(None if overrides else agent_name, role=role),
        overrides=overrides,
    )
    items = [
        prompt_block_catalog_item(
            registration=registration,
            row=override if overrides else rows_by_name.get(registration.name),
            shared_block_available=shared_block_available,
        )
        for registration, override in registrations
    ]
    registered_names = {item.id for item in items}
    items.extend(
        prompt_block_catalog_item(
            registration=None,
            row=row,
            shared_block_available=shared_block_available,
        )
        for block_id, row in {**overrides, **rows_by_name}.items()
        if block_id not in registered_names
    )
    # Lane is the first-order placement contract. ``order`` only orders blocks
    # within a lane; allowing a global order to move a user-turn block ahead
    # of the system lane makes the API projection disagree with the SPA's
    # lane editor and with runtime message assembly.
    ordered = sorted(
        items,
        key=lambda item: (
            _PROMPT_BLOCK_LANE_RANK[item.lane],
            item.order if item.order is not None else UNORDERED_PROMPT_BLOCK_ORDER,
            item.id,
        ),
    )
    return assign_prompt_block_slots(ordered)


def build_agent_prompt_block_catalog(
    *,
    agent_name: str,
    owner_agent_id: str | None,
    db_prompt_blocks: Sequence[PromptBlockDefinition],
    role: Any = None,
) -> list[PromptBlockCatalogItem]:
    """Project shared rows plus one agent's owned snapshots into its catalog."""

    targeted_shared_rows = filter_db_prompt_blocks_for_agent(
        db_prompt_blocks,
        agent_name,
        include_unavailable=True,
        include_all_dynamic_overrides=False,
    )
    shared_block_available = {
        registration.name: True for registration in prompt_block_registry.list(agent_name, role=role)
    }
    shared_block_available.update(
        {row.name: row.available for row in targeted_shared_rows if row.owner_agent_id is None}
    )
    rows = filter_db_prompt_blocks_for_agent(
        db_prompt_blocks,
        agent_name,
        owner_agent_id=owner_agent_id,
        include_unavailable=True,
    )
    overrides = registered_prompt_block_overrides(rows)
    return build_prompt_block_catalog(
        agent_name=agent_name,
        role=role,
        prompt_block_overrides=overrides,
        db_prompt_blocks=rows,
        shared_block_available=shared_block_available,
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
        "available_inputs": [item.model_dump() for item in USER_PROMPT_TEMPLATE_INPUTS],
    }
    return hashlib.sha256(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def unavailable_runtime_ids(items: list[PromptBlockCatalogItem], selected: list[str]) -> set[str]:
    """Identify saved runtime selections requiring explicit repair in Prompt Builder."""
    return {
        item.id
        for item in items
        if not item.available and item.source_kind == "managed_runtime" and item.id in selected
    }


def project_prompt_block_ids(
    items: list[PromptBlockCatalogItem],
    selected_block_ids: list[str],
) -> list[str]:
    """Validate a persisted selection and insert locked blocks at their canonical anchors.

    Any stale, managed, unavailable, or misordered selection raises ``PromptBlockContractError``.
    """
    selected = validate_prompt_block_ids(selected_block_ids, field_name="selected_block_ids")
    by_id = {item.id: item for item in items}
    if len(by_id) != len(items):
        raise PromptBlockContractError("Prompt composition entries contain duplicate ids")
    unavailable = [block_id for block_id in selected if block_id not in by_id]
    if unavailable:
        raise PromptBlockContractError(f"block_ids reference unavailable blocks: {unavailable}")
    locked = [block_id for block_id in selected if not by_id[block_id].capabilities.can_remove]
    if locked:
        raise PromptBlockContractError(f"block_ids cannot include managed blocks: {locked}")
    unavailable_ids = [block_id for block_id in selected if not by_id[block_id].available]
    if unavailable_ids:
        raise PromptBlockContractError(f"block_ids cannot include disabled blocks: {unavailable_ids}")
    slot_rank: dict[str, int] = {}
    for item in items:
        if item.capabilities.can_remove and item.slot_id not in slot_rank:
            slot_rank[item.slot_id] = len(slot_rank)
    selected_slots = [by_id[block_id].slot_id for block_id in selected]
    if selected_slots != sorted(selected_slots, key=slot_rank.__getitem__):
        raise PromptBlockContractError("block_ids cannot reorder blocks across locked slots")
    selected_by_slot: dict[str, list[str]] = {}
    for block_id in selected:
        selected_by_slot.setdefault(by_id[block_id].slot_id, []).append(block_id)
    projected: list[str] = []
    emitted_slots: set[str] = set()
    for item in items:
        if not item.available:
            continue
        if not item.capabilities.can_remove:
            projected.append(item.id)
            continue
        if item.slot_id not in emitted_slots:
            projected.extend(selected_by_slot.get(item.slot_id, []))
            emitted_slots.add(item.slot_id)
    return projected


def append_prompt_block_ids(items: list[PromptBlockCatalogItem], block_ids: list[str], added: set[str]) -> list[str]:
    """Add blocks to a saved composition after the selected blocks of their slot, keeping the saved order.

    A run places request-supplied blocks after the agent's configured ones, so a saved addition renders where it
    was tested. Several additions follow catalog order. ``project_prompt_block_ids`` refuses ids outside the catalog.
    """
    slot_start: dict[str, int] = {}
    for index, item in enumerate(items):
        slot_start.setdefault(item.slot_id, index)
    starts = {item.id: slot_start[item.slot_id] for item in items}
    composed = list(block_ids)
    for item in items:
        if item.id in added:
            insert_at = max(
                (
                    position + 1
                    for position, block_id in enumerate(composed)
                    if starts.get(block_id, len(items)) <= starts[item.id]
                ),
                default=0,
            )
            composed.insert(insert_at, item.id)
    return composed


def default_prompt_block_ids(items: list[PromptBlockCatalogItem], *, agent_name: str) -> list[str]:
    """Return the neutral composition plus the registered blocks meant for this agent.

    A registered block joins when its effective ``agents=`` targeting (a shared
    row's retarget, else the registration) names ``agent_name`` (the agent's
    own block, e.g. ``research_role``), when an extension contribution adds it
    for this agent (e.g. ``register_agent_team_wiki``; skipped when the block is
    not in the catalog), or when it is a static block with no targeting (a
    global block, e.g. ``soul``).
    Each joins at its catalog position so the composition never reorders
    blocks across locked slots.

    Registered blocks with ``default_enabled=False`` are excluded here — they
    stay catalog-visible and explicitly enableable, but never join a default
    composition. A default whose registration names explicit ``agents`` joins
    only the compositions of agents it targets (those whose catalog carries it).
    Code-defined sub-agent exclusions are applied after agent-targeted defaults
    have been inserted; saved compositions remain authoritative.
    """
    by_id = {item.id: item for item in items}
    default_ids = [
        block_id
        for block_id in DEFAULT_AGENT_PROMPT_BLOCK_IDS
        if (reg := prompt_block_registry.get_block(block_id)) is None
        or (reg.default_enabled and (not reg.agents or block_id in by_id))
    ]
    unavailable = [block_id for block_id in default_ids if block_id not in by_id or not by_id[block_id].available]
    if unavailable:
        raise PromptBlockContractError(f"Default prompt blocks are unavailable: {', '.join(unavailable)}")
    catalog_index = {item.id: index for index, item in enumerate(items)}
    contributed = extension_contribution_registry.agent_prompt_block_defaults(agent_name)
    for item in items:
        reg = prompt_block_registry.get_block(item.id)
        targeted = agent_name in item.target_agents or item.id in contributed
        if (
            reg is None
            or not (targeted or (not item.target_agents and item.block_type == "static"))
            or not reg.default_enabled
            or not item.available
            or not item.capabilities.can_remove
            or item.id in default_ids
        ):
            continue
        if targeted:
            # Fixed defaults are intentionally not sorted by catalog position.
            # Targeted additions follow every earlier entry without reordering them.
            insert_at = max(
                (
                    position + 1
                    for position, block_id in enumerate(default_ids)
                    if catalog_index[block_id] < catalog_index[item.id]
                ),
                default=0,
            )
        else:
            # Global static blocks retain their established neutral-composition anchors.
            insert_at = next(
                (
                    position
                    for position, block_id in enumerate(default_ids)
                    if catalog_index[block_id] > catalog_index[item.id]
                ),
                len(default_ids),
            )
        default_ids.insert(insert_at, item.id)

    definitions = agent_definitions.get()
    definitions.ensure_implementations_registered()
    implementation = definitions.list_implementations().get(agent_name)
    if implementation is None:
        return default_ids
    agent_config = getattr(implementation, "_agent_config", None)
    if agent_config is None:
        raise PromptBlockContractError(f"Agent {agent_name!r} has no registered AgentConfig")
    excluded = agent_config.exclude_prompt_block_ids
    unavailable = [block_id for block_id in excluded if block_id not in by_id]
    if unavailable:
        raise PromptBlockContractError(
            f"Agent {agent_name!r} excludes prompt blocks that are not in its catalog: {', '.join(unavailable)}"
        )
    managed = [block_id for block_id in excluded if not by_id[block_id].capabilities.can_remove]
    if managed:
        raise PromptBlockContractError(
            f"Agent {agent_name!r} cannot exclude managed prompt blocks: {', '.join(managed)}"
        )
    return [block_id for block_id in default_ids if block_id not in excluded]


def prompt_block_snapshots(
    items: list[PromptBlockCatalogItem],
    selected_block_ids: list[str],
) -> list[PromptBlockSnapshot]:
    """Materialize the effective authored configuration as agent-owned rows.

    Managed runtime blocks intentionally keep ``body=None`` so their generated
    request data remains live while their assignment and placement are frozen.
    """
    by_id = {item.id: item for item in items}
    snapshots: list[PromptBlockSnapshot] = []
    for block_id in project_prompt_block_ids(items, selected_block_ids):
        item = by_id[block_id]
        snapshot: PromptBlockSnapshot = {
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
        }
        if item.owner_scope is not None:
            snapshot["owner_scope"] = item.owner_scope
        snapshots.append(snapshot)
    return snapshots


__all__ = [
    "PromptBlockCapabilities",
    "PromptBlockCatalogItem",
    "PromptBlockLane",
    "PROMPT_BLOCK_LANE_ORDER",
    "assign_prompt_block_slots",
    "build_agent_prompt_block_catalog",
    "build_prompt_block_catalog",
    "append_prompt_block_ids",
    "default_prompt_block_ids",
    "project_prompt_block_ids",
    "prompt_block_snapshots",
    "prompt_catalog_revision",
    "prompt_block_catalog_item",
    "prompt_block_lane",
]


def managed_system_block_names(
    *,
    agent_name: str,
    role: Any,
    prompt_config: Mapping[str, Any] | None,
    overrides: Mapping[str, PromptBlockDefinition],
    db_blocks: list[PromptBlockDefinition],
    candidates: frozenset[str],
) -> list[str]:
    """Selected Core-owned system blocks eligible for framework live-update protocols."""
    catalog = build_prompt_block_catalog(
        agent_name=agent_name,
        role=role,
        prompt_block_overrides=overrides,
        db_prompt_blocks=db_blocks,
    )
    selected = (
        project_prompt_block_ids(catalog, prompt_config["block_ids"])
        if prompt_config is not None and "block_ids" in prompt_config
        else default_prompt_block_ids(catalog, agent_name=agent_name)
    )
    items = {item.id: item for item in catalog}
    result = []
    for name in selected:
        if name not in candidates:
            continue
        item = items[name]
        registration = prompt_block_registry.get_block(name)
        origin = registration._content_source if registration is not None else None
        if (
            item.available
            and item.message == "system"
            and item.source_kind == "managed_runtime"
            and item.body is None
            and origin is not None
            and origin.layer == "framework"
        ):
            result.append(name)
    return result
