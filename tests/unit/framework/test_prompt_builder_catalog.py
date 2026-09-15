from __future__ import annotations

import pytest

from framework.models.enums import ExecutionType
from framework.prompts.block_registry import PromptBlockRegistration, PromptBlockRegistry, prompt_block_registry
from framework.prompts.catalog import (
    assign_prompt_block_slots,
    build_agent_prompt_block_catalog,
    build_prompt_block_catalog,
    default_prompt_block_ids,
    project_prompt_block_ids,
    prompt_block_catalog_item,
    prompt_block_snapshots,
    prompt_catalog_revision,
    resolve_effective_prompt_block_ids,
)
from framework.prompts.errors import PromptBlockContractError

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _item(
    name: str,
    *,
    configurable: bool,
    block_type: str = "static",
    message: str = "system",
    scope: str = "conversation",
    tags: list[str] | None = None,
    enabled: bool = True,
):
    registration = PromptBlockRegistration(
        name=name,
        content=f"{name} body" if block_type == "static" else None,
        builder=(lambda: None) if block_type == "dynamic" else None,
        message=message,
        scope=scope,
        tags=tags or [],
        configurable=configurable,
        enabled=enabled,
    )
    return prompt_block_catalog_item(registration=registration, row=None)


def test_catalog_projects_configurable_ids_around_locked_anchors() -> None:
    catalog = assign_prompt_block_slots(
        [
            _item("first", configurable=True),
            _item("second", configurable=True),
            _item("locked", configurable=False),
            _item("third", configurable=True),
            _item("fourth", configurable=True),
        ]
    )

    assert [item.slot_id for item in catalog] == [
        "agent_instructions:0",
        "agent_instructions:0",
        "agent_instructions:locked:locked",
        "agent_instructions:1",
        "agent_instructions:1",
    ]
    assert [item.slot_index for item in catalog] == [0, 0, 0, 1, 1]
    assert project_prompt_block_ids(catalog, ["second", "first", "fourth", "third"]) == [
        "second",
        "first",
        "locked",
        "fourth",
        "third",
    ]


@pytest.mark.parametrize(
    ("selected", "message"),
    [
        (["missing"], "reference unavailable blocks"),
        (["locked"], "cannot include managed blocks"),
        (["disabled"], "cannot include disabled blocks"),
        (["after", "before"], "cannot reorder blocks across locked slots"),
    ],
)
def test_catalog_rejects_invalid_persisted_compositions(selected: list[str], message: str) -> None:
    catalog = assign_prompt_block_slots(
        [
            _item("before", configurable=True),
            _item("locked", configurable=False),
            _item("after", configurable=True),
            _item("disabled", configurable=True, enabled=False),
        ]
    )

    with pytest.raises(PromptBlockContractError, match=message):
        project_prompt_block_ids(catalog, selected)


def test_catalog_revision_changes_for_authoring_visible_state_only_when_state_changes() -> None:
    catalog = assign_prompt_block_slots(
        [
            _item("literal", configurable=True),
            _item("managed", configurable=False, block_type="dynamic"),
        ]
    )

    revision = prompt_catalog_revision(catalog)

    assert revision == prompt_catalog_revision([item.model_copy(deep=True) for item in catalog])
    changed = [catalog[0].model_copy(update={"body": "edited"}), catalog[1]]
    assert revision != prompt_catalog_revision(changed)


def test_catalog_uses_block_type_and_placement_for_lanes_and_source_kind() -> None:
    static = _item("literal", configurable=True)
    dynamic_system = _item("conversation", configurable=True, block_type="dynamic")
    dynamic_user = _item(
        "turn",
        configurable=True,
        block_type="dynamic",
        message="user",
        scope="turn",
    )
    reminder = _item(
        "reminder",
        configurable=True,
        block_type="dynamic",
        message="user",
        scope="turn",
        tags=["reminder"],
    )

    assert (static.lane, static.source_kind) == ("agent_instructions", "literal")
    assert (dynamic_system.lane, dynamic_system.source_kind) == ("conversation_context", "managed_runtime")
    assert dynamic_user.lane == "user_turn_context"
    assert reminder.lane == "reminders"


def test_agent_owned_dynamic_body_is_an_editable_template() -> None:
    owner_agent_id = "agent-a"
    registration = PromptBlockRegistration(
        name="personalized",
        builder=lambda: None,
        configurable=True,
    )
    row = {
        "name": "personalized",
        "description": "Agent override",
        "message": "system",
        "type": "dynamic",
        "mode": "cached",
        "scope": "conversation",
        "tags": [],
        "order": 10,
        "ttl": 300,
        "enabled": True,
        "revision": 2,
        "owner_agent_id": owner_agent_id,
        "body": "Hello {{ user_name }}",
    }

    item = prompt_block_catalog_item(registration=registration, row=row)

    assert item.source_kind == "template"
    assert item.ownership == "agent"
    assert item.owner_agent_id == owner_agent_id
    assert item.capabilities.can_edit is True
    assert item.used_inputs == ["user_name"]


def test_catalog_projects_mixed_registered_and_db_only_blocks_in_one_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import framework.prompts.catalog as catalog_module

    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(
            name="registered_first",
            content="First",
            agents=["PromptAgent"],
            configurable=True,
            order=10,
        )
    )
    registry._register(
        PromptBlockRegistration(
            name="locked_anchor",
            content="Locked",
            agents=["PromptAgent"],
            configurable=False,
            order=30,
        )
    )
    registry._register(
        PromptBlockRegistration(
            name="registered_dynamic",
            builder=lambda: None,
            agents=["PromptAgent"],
            configurable=True,
            order=50,
        )
    )
    monkeypatch.setattr(catalog_module, "prompt_block_registry", registry)
    rows = [
        {
            "name": "db_static",
            "description": "DB static",
            "message": "system",
            "type": "static",
            "mode": "cached",
            "scope": "conversation",
            "tags": [],
            "order": 20,
            "ttl": None,
            "agents": [],
            "owner_agent_id": "agent-1",
            "enabled": True,
            "revision": 1,
            "body": "DB static body",
        },
        {
            "name": "db_dynamic",
            "description": "DB dynamic template",
            "message": "system",
            "type": "dynamic",
            "mode": "cached",
            "scope": "conversation",
            "tags": [],
            "order": 40,
            "ttl": 300,
            "agents": [],
            "owner_agent_id": "agent-1",
            "enabled": True,
            "revision": 2,
            "body": "Hello {{ user_name }}",
        },
    ]

    built = build_prompt_block_catalog(
        agent_name="PromptAgent",
        role=ExecutionType.AGENT,
        db_prompt_blocks=rows,
    )

    assert [item.id for item in built] == [
        "registered_first",
        "db_static",
        "locked_anchor",
        "db_dynamic",
        "registered_dynamic",
    ]
    assert [item.ownership for item in built] == ["framework", "agent", "framework", "agent", "framework"]
    assert project_prompt_block_ids(
        built,
        ["db_static", "registered_first", "db_dynamic", "registered_dynamic"],
    ) == ["db_static", "registered_first", "locked_anchor", "db_dynamic", "registered_dynamic"]


def test_resolve_effective_prompt_block_ids_raises_on_stale_selection() -> None:
    catalog = assign_prompt_block_slots([_item("first", configurable=True), _item("locked", configurable=False)])

    with pytest.raises(PromptBlockContractError, match="unavailable"):
        resolve_effective_prompt_block_ids(catalog, ["first", "deleted-block"])


def test_catalog_items_carry_shared_baseline_for_registered_shared_and_shadowed_blocks() -> None:
    shadow_row = {
        "name": "shadowed_block",
        "description": "Agent shadow of a shared block",
        "message": "system",
        "type": "static",
        "mode": "cached",
        "scope": "conversation",
        "tags": [],
        "order": 10,
        "ttl": None,
        "agents": [],
        "owner_agent_id": "agent-1",
        "enabled": True,
        "revision": 2,
        "body": "Shadow body",
    }
    orphan_row = {**shadow_row, "name": "orphan_block", "body": "Orphan body"}
    shared_row = {**shadow_row, "name": "shared_block", "owner_agent_id": None, "body": "Shared body"}

    built = build_prompt_block_catalog(
        agent_name="PromptAgent",
        role=ExecutionType.AGENT,
        db_prompt_blocks=[shadow_row, orphan_row, shared_row],
        shared_block_enabled={"shadowed_block": True},
    )
    baselines = {item.id: item.has_shared_baseline for item in built}

    # Registered blocks always have a code baseline.
    assert all(baselines[item.id] for item in built if item.ownership == "framework")
    # A shared row is its own baseline; an agent shadow keeps the baseline of
    # the shared row it hides; an orphan agent row has nothing to reset to.
    assert baselines["shared_block"] is True
    assert baselines["shadowed_block"] is True
    assert baselines["orphan_block"] is False


def test_default_snapshot_freezes_effective_authored_blocks_in_order() -> None:
    catalog = assign_prompt_block_slots(
        [
            _item("first", configurable=True),
            _item("locked", configurable=False),
            _item("live_context", configurable=False, block_type="dynamic"),
            _item("disabled", configurable=True, enabled=False),
        ]
    )

    selected_ids = ["first"]
    snapshots = prompt_block_snapshots(catalog, selected_ids)

    assert selected_ids == ["first"]
    assert [snapshot["block_id"] for snapshot in snapshots] == ["first", "locked", "live_context"]
    assert snapshots[0]["body"] == "first body"
    assert snapshots[1]["body"] == "locked body"
    assert snapshots[2]["body"] is None
    assert all("action" not in snapshot and "expected_revision" not in snapshot for snapshot in snapshots)


def test_named_dynamic_block_is_available_without_inheriting_another_agents_metadata() -> None:
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(
            name="crm_context",
            description="Code description",
            builder=lambda: None,
            agents=["MainAgent", "RecordsAgent"],
            configurable=True,
        )
    )

    custom_catalog = build_prompt_block_catalog(
        agent_name="UserCreatedAgent",
        role=ExecutionType.SUB_AGENT,
        prompt_block_overrides={
            "crm_context": {
                "agents": ["MainAgent"],
                "description": "MainAgent description",
            }
        },
        registry=registry,
    )
    retargeted_catalog = build_prompt_block_catalog(
        agent_name="UserCreatedAgent",
        role=ExecutionType.SUB_AGENT,
        prompt_block_overrides={
            "crm_context": {
                "agents": ["UserCreatedAgent"],
                "description": "Custom agent description",
            }
        },
        registry=registry,
    )

    assert [item.id for item in custom_catalog] == ["crm_context"]
    assert custom_catalog[0].description == "Code description"
    assert retargeted_catalog[0].description == "Custom agent description"


@pytest.mark.parametrize("role", [ExecutionType.AGENT, ExecutionType.SUB_AGENT])
def test_prospective_agent_defaults_include_user_created_agent_context(role: ExecutionType) -> None:
    catalog = build_prompt_block_catalog(
        agent_name="__prospective_agent__",
        role=role,
    )
    available_ids = {item.id for item in catalog}
    optional_context = {"company_context"}

    assert optional_context <= available_ids
    assert "about_user" not in available_ids
    # ``default_enabled: false`` blocks stay catalog-visible but are excluded
    # from the default composition.
    assert "error_handling" in available_ids
    assert next(item.label for item in catalog if item.id == "data_provenance") == "Data Provenance"
    assert default_prompt_block_ids(catalog, agent_name="__prospective_agent__") == [
        "execution_protocol",
        "communication",
        "answer_format",
        "data_provenance",
        "tool_guidance",
        "artifact_reuse",
        "cached_results",
        "mentions",
        "citations",
        "available_artifacts",
        "available_skills",
        "available_wiki",
        "company_context",
    ]
    assert {"role", "instructions", "sub_agent_context", "error_handling"}.isdisjoint(
        default_prompt_block_ids(catalog, agent_name="__prospective_agent__")
    )


def test_default_prompt_block_ids_includes_agent_scoped_static_block_at_registered_order() -> None:
    """A static block registered with ``agents=["AgentX"]`` and ``order=20``
    joins AgentX's default composition ahead of ``execution_protocol``
    (order 50, the first global default), and never appears in another
    agent's defaults. Static blocks are ``configurable`` by default, so
    ``project_prompt_block_ids`` never re-inserts them on its own — a seeded
    composition must name them explicitly or they never render.
    """
    prompt_block_snapshot = dict(prompt_block_registry._blocks)
    prompt_block_registry._register(
        PromptBlockRegistration(
            name="agentx_role",
            content="AgentX role content",
            agents=["AgentX"],
            configurable=True,
            order=20,
        )
    )
    try:
        agentx_catalog = build_prompt_block_catalog(agent_name="AgentX", role=ExecutionType.SUB_AGENT)
        other_catalog = build_prompt_block_catalog(agent_name="OtherAgent", role=ExecutionType.SUB_AGENT)

        agentx_ids = default_prompt_block_ids(agentx_catalog, agent_name="AgentX")
        other_ids = default_prompt_block_ids(other_catalog, agent_name="OtherAgent")

        assert "agentx_role" in agentx_ids
        assert agentx_ids.index("agentx_role") < agentx_ids.index("execution_protocol")
        assert "agentx_role" not in other_ids
        # The global defaults keep their exact fixed relative order — some of
        # their registered ``order`` values do not themselves increase in
        # that fixed sequence (``execution_protocol`` is 50 but leads
        # ``communication`` at 40), so a naive sort-by-order over the
        # combined list would silently reorder them; inserting the
        # agent-scoped block must not. ``other_ids`` (an agent this block does
        # not target) is the exact global-only reference.
        assert [block_id for block_id in agentx_ids if block_id != "agentx_role"] == other_ids
        assert project_prompt_block_ids(agentx_catalog, agentx_ids)
    finally:
        prompt_block_registry._blocks = prompt_block_snapshot


def test_default_prompt_block_ids_excludes_disabled_agent_scoped_static_block() -> None:
    """``default_enabled=False`` keeps an agent-scoped block catalog-visible
    but out of the default composition, matching the global-default rule.
    """
    prompt_block_snapshot = dict(prompt_block_registry._blocks)
    prompt_block_registry._register(
        PromptBlockRegistration(
            name="agentx_disabled_extra",
            content="AgentX disabled extra content",
            agents=["AgentX"],
            configurable=True,
            order=20,
            default_enabled=False,
        )
    )
    try:
        catalog = build_prompt_block_catalog(agent_name="AgentX", role=ExecutionType.SUB_AGENT)

        assert "agentx_disabled_extra" in {item.id for item in catalog}
        assert "agentx_disabled_extra" not in default_prompt_block_ids(catalog, agent_name="AgentX")
    finally:
        prompt_block_registry._blocks = prompt_block_snapshot


def test_default_prompt_block_ids_agent_scoped_block_with_no_order_stays_in_its_lane() -> None:
    """An agent-scoped static block with no ``order`` (P0 regression).

    ``available_artifacts``/``available_skills``/``available_wiki`` are
    dynamic, ``conversation_context``-lane global defaults with ``order`` of
    ``None`` too. A block positioned purely by a numeric-order fallback (with
    no lane awareness) would tie with them and could land after them despite
    being a static ``agent_instructions``-lane block — a cross-lane move that
    ``project_prompt_block_ids`` rejects with "block_ids cannot reorder
    blocks across locked slots" on every subsequent chat turn. Positioning by
    the catalog's own ``(lane, order, id)`` key keeps it inside its lane.
    """
    prompt_block_snapshot = dict(prompt_block_registry._blocks)
    prompt_block_registry._register(
        PromptBlockRegistration(
            name="agentx_no_order_role",
            content="AgentX no-order role content",
            agents=["AgentX"],
            configurable=True,
        )
    )
    try:
        catalog = build_prompt_block_catalog(agent_name="AgentX", role=ExecutionType.SUB_AGENT)
        block_ids = default_prompt_block_ids(catalog, agent_name="AgentX")

        assert "agentx_no_order_role" in block_ids
        assert block_ids.index("citations") < block_ids.index("agentx_no_order_role")
        assert block_ids.index("agentx_no_order_role") < block_ids.index("available_artifacts")
        # The invariant that actually matters: the seeded selection must
        # still be a legal composition, not just a plausible-looking sequence.
        assert project_prompt_block_ids(catalog, block_ids)
    finally:
        prompt_block_registry._blocks = prompt_block_snapshot


def test_default_prompt_block_ids_agent_scoped_block_order_between_fixed_defaults() -> None:
    """An agent-scoped block at ``order=45`` lands by catalog position, not by
    the first fixed default whose *own* order happens to exceed it.

    The global defaults' registered orders don't increase monotonically in
    their fixed sequence (``execution_protocol`` is 50 but leads
    ``communication`` at 40), so a naive "insert before the first bigger
    fixed order" walk stops at ``execution_protocol`` and pushes an
    order-45 block to the very front — ahead of ``communication`` (40) and
    ``data_provenance`` (21), which are themselves smaller than 45. Catalog
    position places it after every fixed default whose order is smaller,
    landing between ``data_provenance`` and ``tool_guidance``.
    """
    prompt_block_snapshot = dict(prompt_block_registry._blocks)
    prompt_block_registry._register(
        PromptBlockRegistration(
            name="agentx_mid_order_role",
            content="AgentX mid-order role content",
            agents=["AgentX"],
            configurable=True,
            order=45,
        )
    )
    try:
        catalog = build_prompt_block_catalog(agent_name="AgentX", role=ExecutionType.SUB_AGENT)
        block_ids = default_prompt_block_ids(catalog, agent_name="AgentX")

        assert "agentx_mid_order_role" in block_ids
        assert block_ids.index("communication") < block_ids.index("agentx_mid_order_role")
        assert block_ids.index("data_provenance") < block_ids.index("agentx_mid_order_role")
        assert block_ids.index("agentx_mid_order_role") < block_ids.index("tool_guidance")
        assert project_prompt_block_ids(catalog, block_ids)
    finally:
        prompt_block_registry._blocks = prompt_block_snapshot


def test_default_prompt_block_ids_includes_agent_scoped_configurable_dynamic_block() -> None:
    """A *dynamic* agent-scoped block joins defaults too, when configurable.

    Real example: ``prompts/dynamic/company_context/PROMPT.py`` registers
    ``@prompt_block(agents=[MAIN_AGENT_NAME], configurable=True,
    default_enabled=True)`` — it never rendered on a freshly bootstrapped
    tenant because it was excluded from ``default_prompt_block_ids`` by a
    static-only filter despite meeting every other criterion. Locked
    (``configurable=False``) dynamic blocks are unaffected — those are
    already re-inserted automatically by ``project_prompt_block_ids`` and
    must never appear in a seeded selection, which is why eligibility keys
    on ``capabilities.can_remove`` (configurable) rather than ``block_type``.
    """
    prompt_block_snapshot = dict(prompt_block_registry._blocks)
    prompt_block_registry._register(
        PromptBlockRegistration(
            name="agentx_dynamic_context",
            builder=lambda: None,
            agents=["AgentX"],
            configurable=True,
        )
    )
    try:
        catalog = build_prompt_block_catalog(agent_name="AgentX", role=ExecutionType.SUB_AGENT)
        block_ids = default_prompt_block_ids(catalog, agent_name="AgentX")

        assert "agentx_dynamic_context" in block_ids
        assert project_prompt_block_ids(catalog, block_ids)
    finally:
        prompt_block_registry._blocks = prompt_block_snapshot


def test_default_prompt_block_ids_follow_effective_tenant_agent_targets() -> None:
    prompt_block_snapshot = dict(prompt_block_registry._blocks)
    prompt_block_registry._register(
        PromptBlockRegistration(
            name="tenant_retargeted_default",
            content="Tenant-retargeted default.",
            agents=["AgentX"],
            configurable=True,
            order=20,
        )
    )
    override = {
        "name": "tenant_retargeted_default",
        "type": "static",
        "body": "Retargeted to AgentY.",
        "enabled": True,
        "agents": ["AgentY"],
        "message": "system",
        "mode": "cached",
        "scope": "conversation",
        "tags": [],
        "order": 20,
        "ttl": None,
        "owner_agent_id": None,
    }
    try:
        agent_y_catalog = build_prompt_block_catalog(
            agent_name="AgentY",
            role=ExecutionType.SUB_AGENT,
            prompt_block_overrides={"tenant_retargeted_default": override},
        )
        agent_x_catalog = build_prompt_block_catalog(
            agent_name="AgentX",
            role=ExecutionType.SUB_AGENT,
            prompt_block_overrides={"tenant_retargeted_default": override},
        )

        assert "tenant_retargeted_default" in default_prompt_block_ids(agent_y_catalog, agent_name="AgentY")
        assert next(item.body for item in agent_y_catalog if item.id == "tenant_retargeted_default") == (
            "Retargeted to AgentY."
        )
        # A nonmatching tenant override is absent for the original code target,
        # so AgentX deliberately keeps its code-defined baseline assignment.
        assert "tenant_retargeted_default" in default_prompt_block_ids(agent_x_catalog, agent_name="AgentX")
        assert next(item.body for item in agent_x_catalog if item.id == "tenant_retargeted_default") == (
            "Tenant-retargeted default."
        )
    finally:
        prompt_block_registry._blocks = prompt_block_snapshot


def test_configurable_dynamic_code_target_is_default_for_user_created_agent_only() -> None:
    prompt_block_snapshot = dict(prompt_block_registry._blocks)
    prompt_block_registry._register(
        PromptBlockRegistration(
            name="user_agent_company_context",
            builder=lambda: None,
            agents=["MainAgent"],
            configurable=True,
        )
    )
    try:
        user_agent_catalog = build_prompt_block_catalog(
            agent_name="TenantCustomAgent",
            role=ExecutionType.SUB_AGENT,
        )
        code_agent_catalog = build_prompt_block_catalog(
            agent_name="ResearchAgent",
            role=ExecutionType.SUB_AGENT,
        )

        assert "user_agent_company_context" in default_prompt_block_ids(
            user_agent_catalog,
            agent_name="TenantCustomAgent",
        )
        assert "user_agent_company_context" not in default_prompt_block_ids(
            code_agent_catalog,
            agent_name="ResearchAgent",
        )
    finally:
        prompt_block_registry._blocks = prompt_block_snapshot


def test_tenant_all_agent_override_widens_default_assignment() -> None:
    prompt_block_snapshot = dict(prompt_block_registry._blocks)
    prompt_block_registry._register(
        PromptBlockRegistration(
            name="tenant_widened_default",
            content="Code-targeted default.",
            agents=["AgentX"],
            configurable=True,
        )
    )
    override = {
        "name": "tenant_widened_default",
        "type": "static",
        "body": "All-agent tenant default.",
        "enabled": True,
        "agents": [],
        "message": "system",
        "mode": "cached",
        "scope": "conversation",
        "tags": [],
        "order": None,
        "ttl": None,
        "owner_agent_id": None,
    }
    try:
        catalog = build_prompt_block_catalog(
            agent_name="AgentY",
            role=ExecutionType.SUB_AGENT,
            prompt_block_overrides={"tenant_widened_default": override},
        )

        assert "tenant_widened_default" in default_prompt_block_ids(catalog, agent_name="AgentY")
    finally:
        prompt_block_registry._blocks = prompt_block_snapshot


def test_non_targeting_edits_do_not_add_optional_all_agent_blocks_to_defaults() -> None:
    prompt_block_snapshot = dict(prompt_block_registry._blocks)
    prompt_block_registry._register(
        PromptBlockRegistration(
            name="edited_global_static",
            content="Global static baseline.",
            configurable=True,
        )
    )
    prompt_block_registry._register(
        PromptBlockRegistration(
            name="edited_global_dynamic",
            builder=lambda: None,
            configurable=True,
        )
    )
    overrides = {
        "edited_global_static": {
            "name": "edited_global_static",
            "type": "static",
            "body": "Edited body only.",
            "enabled": True,
            "agents": [],
            "message": "system",
            "mode": "cached",
            "scope": "conversation",
            "tags": [],
            "order": None,
            "ttl": None,
            "owner_agent_id": None,
        },
        "edited_global_dynamic": {
            "name": "edited_global_dynamic",
            "type": "dynamic",
            "body": None,
            "enabled": True,
            "agents": [],
            "message": "system",
            "mode": "cached",
            "scope": "conversation",
            "tags": [],
            "order": None,
            "ttl": 900,
            "owner_agent_id": None,
        },
    }
    try:
        catalog = build_prompt_block_catalog(
            agent_name="AgentX",
            role=ExecutionType.SUB_AGENT,
            prompt_block_overrides=overrides,
        )
        defaults = default_prompt_block_ids(catalog, agent_name="AgentX")

        assert "edited_global_static" not in defaults
        assert "edited_global_dynamic" not in defaults
    finally:
        prompt_block_registry._blocks = prompt_block_snapshot


def test_agent_catalog_prefers_snapshot_over_later_shared_edit() -> None:
    shared = {
        "name": "tenant_rules",
        "description": "Shared rules",
        "message": "system",
        "type": "static",
        "mode": "cached",
        "scope": "conversation",
        "tags": [],
        "order": 10,
        "ttl": None,
        "agents": [],
        "owner_agent_id": None,
        "enabled": True,
        "revision": 2,
        "body": "Centrally edited body",
    }
    snapshot = {
        **shared,
        "id": "agent-snapshot",
        "owner_agent_id": "agent-1",
        "revision": 1,
        "body": "Body at agent creation",
    }

    catalog = build_agent_prompt_block_catalog(
        agent_name="PromptAgent",
        owner_agent_id="agent-1",
        role=ExecutionType.AGENT,
        db_prompt_blocks=[shared, snapshot],
    )

    tenant_rules = next(item for item in catalog if item.id == "tenant_rules")
    assert tenant_rules.body == "Body at agent creation"
    assert tenant_rules.ownership == "agent"


def test_agent_catalog_does_not_offer_a_disabled_shared_baseline_for_reset() -> None:
    shared = {
        "name": "tenant_rules",
        "description": "Disabled shared rules",
        "message": "system",
        "type": "static",
        "mode": "cached",
        "scope": "conversation",
        "tags": [],
        "order": 10,
        "ttl": None,
        "agents": [],
        "owner_agent_id": None,
        "enabled": False,
        "revision": 3,
        "body": "Disabled central rules",
    }
    snapshot = {
        **shared,
        "id": "agent-snapshot",
        "description": "Creation-time rules",
        "owner_agent_id": "agent-1",
        "enabled": True,
        "revision": 1,
        "body": "Creation-time rules",
    }

    catalog = build_agent_prompt_block_catalog(
        agent_name="PromptAgent",
        owner_agent_id="agent-1",
        role=ExecutionType.AGENT,
        db_prompt_blocks=[shared, snapshot],
    )

    tenant_rules = next(item for item in catalog if item.id == "tenant_rules")
    assert tenant_rules.enabled is True
    assert tenant_rules.body == "Creation-time rules"
    assert tenant_rules.has_shared_baseline is False


def test_agent_catalog_only_offers_baselines_that_target_the_agent() -> None:
    owned_role = {
        "name": "role",
        "description": "Custom role",
        "message": "system",
        "type": "static",
        "mode": "cached",
        "scope": "conversation",
        "tags": [],
        "order": 10,
        "ttl": None,
        "agents": [],
        "owner_agent_id": "agent-1",
        "enabled": True,
        "revision": 1,
        "body": "Custom role body",
    }
    main_agent_role = {
        **owned_role,
        "owner_agent_id": None,
        "agents": ["MainAgent"],
        "body": "MainAgent role body",
    }
    owned_company_context = {
        **owned_role,
        "name": "company_context",
        "body": "Custom company context",
    }
    owned_main_agent_notes = {
        **owned_role,
        "name": "main_agent_notes",
        "body": "Custom notes",
    }
    main_agent_notes = {
        **owned_main_agent_notes,
        "owner_agent_id": None,
        "agents": ["MainAgent"],
        "body": "MainAgent notes",
    }

    catalog = build_agent_prompt_block_catalog(
        agent_name="UserCreatedAgent",
        owner_agent_id="agent-1",
        role=ExecutionType.SUB_AGENT,
        db_prompt_blocks=[main_agent_role, owned_role, owned_company_context, main_agent_notes, owned_main_agent_notes],
    )
    baselines = {item.id: item.has_shared_baseline for item in catalog}

    # ``role`` is an all-agents static block now, so every agent — including a
    # user-created one — has a shared code baseline for it.
    assert baselines["role"] is True
    assert baselines["company_context"] is True
    # A shared row that targets only MainAgent is not a baseline for this agent.
    assert baselines["main_agent_notes"] is False
