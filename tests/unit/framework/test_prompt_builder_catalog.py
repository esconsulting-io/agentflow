from __future__ import annotations

from types import SimpleNamespace

import pytest

from framework.agents.agent_factory import AgentFactory
from framework.models.agent_models import AgentConfig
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
    available: bool = True,
):
    registration = PromptBlockRegistration(
        name=name,
        content=f"{name} body" if block_type == "static" else None,
        builder=(lambda: None) if block_type == "dynamic" else None,
        message=message,
        scope=scope,
        tags=tags or [],
        configurable=configurable,
    )
    item = prompt_block_catalog_item(registration=registration, row=None)
    # A tenant row is what turns a code-registered block off.
    return item if available else item.model_copy(update={"available": False})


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
            _item("disabled", configurable=True, available=False),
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
        "available": True,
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
            "available": True,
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
            "available": True,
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


def test_project_prompt_block_ids_raises_on_stale_selection() -> None:
    catalog = assign_prompt_block_slots([_item("first", configurable=True), _item("locked", configurable=False)])

    with pytest.raises(PromptBlockContractError, match="unavailable"):
        project_prompt_block_ids(catalog, ["first", "deleted-block"])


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
        "available": True,
        "revision": 2,
        "body": "Shadow body",
    }
    orphan_row = {**shadow_row, "name": "orphan_block", "body": "Orphan body"}
    shared_row = {**shadow_row, "name": "shared_block", "owner_agent_id": None, "body": "Shared body"}

    built = build_prompt_block_catalog(
        agent_name="PromptAgent",
        role=ExecutionType.AGENT,
        db_prompt_blocks=[shadow_row, orphan_row, shared_row],
        shared_block_available={"shadowed_block": True},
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
            _item("disabled", configurable=True, available=False),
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
def test_prospective_agent_defaults_are_neutral_composition_plus_global_blocks(role: ExecutionType) -> None:
    catalog = build_prompt_block_catalog(
        agent_name="__prospective_agent__",
        role=role,
    )
    available_ids = {item.id for item in catalog}
    optional_context = {"company_context"}

    assert optional_context <= available_ids
    assert "about_user" not in available_ids
    assert next(item.label for item in catalog if item.id == "data_provenance") == "Data Provenance"
    # Global static blocks (``agents=[]``) join the neutral tuple at their
    # catalog positions.
    assert default_prompt_block_ids(catalog, agent_name="__prospective_agent__") == [
        "soul",
        "role",
        "constitution",
        "execution_protocol",
        "communication",
        "answer_format",
        "data_provenance",
        "tool_guidance",
        "action_guidance",
        "artifact_reuse",
        "cached_results",
        "mentions",
        "citations",
        "ui_core",
        "available_artifacts",
        "available_skills",
        "available_wiki",
        "available_knowledge_bases",
        "memory_guidance",
        "current_conversation",
    ]


def test_default_prompt_block_ids_agent_scoped_block_order_between_fixed_defaults(monkeypatch) -> None:
    monkeypatch.setitem(
        prompt_block_registry._blocks,
        "agentx_mid_order_role",
        PromptBlockRegistration(
            name="agentx_mid_order_role",
            content="AgentX role content",
            agents=["AgentX"],
            configurable=True,
            order=45,
        ),
    )
    catalog = build_prompt_block_catalog(agent_name="AgentX", role=ExecutionType.SUB_AGENT)
    other_catalog = build_prompt_block_catalog(agent_name="OtherAgent", role=ExecutionType.SUB_AGENT)
    block_ids = default_prompt_block_ids(catalog, agent_name="AgentX")
    other_ids = default_prompt_block_ids(other_catalog, agent_name="OtherAgent")

    # The fixed sequence has execution_protocol (50) before communication (40)
    # and data_provenance (21), so stopping at the first greater key is wrong.
    assert block_ids.index("communication") < block_ids.index("agentx_mid_order_role")
    assert block_ids.index("data_provenance") < block_ids.index("agentx_mid_order_role")
    assert block_ids.index("agentx_mid_order_role") < block_ids.index("tool_guidance")
    assert "agentx_mid_order_role" not in other_ids
    assert [block_id for block_id in block_ids if block_id != "agentx_mid_order_role"] == other_ids
    project_prompt_block_ids(catalog, block_ids)


def test_current_conversation_is_a_default_for_every_code_agent() -> None:
    """The block replaced a tool every agent had by default, so no code agent is left out of its default."""
    catalog = build_prompt_block_catalog(agent_name="ModelCouncilAgent", role=ExecutionType.SUB_AGENT)
    assert "current_conversation" in default_prompt_block_ids(catalog, agent_name="ModelCouncilAgent")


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
        "available": True,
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
        "available": False,
        "revision": 3,
        "body": "Disabled central rules",
    }
    snapshot = {
        **shared,
        "id": "agent-snapshot",
        "description": "Creation-time rules",
        "owner_agent_id": "agent-1",
        "available": True,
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
    assert tenant_rules.available is True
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
        "available": True,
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


def test_subagent_exclusion_filters_targeted_default_after_ordering_and_keeps_it_selectable(monkeypatch) -> None:
    agent_name = "recommendation_worker"
    block_id = "recommendation_rules"
    registration = PromptBlockRegistration(
        name=block_id,
        agents=[agent_name],
        content="Recommendation-specific instructions",
        category="core",
        configurable=True,
    )
    monkeypatch.setitem(prompt_block_registry._blocks, block_id, registration)
    agent_config = AgentConfig(name=agent_name, exclude_prompt_block_ids=(block_id,))
    implementation = SimpleNamespace(_agent_config=agent_config)
    monkeypatch.setattr(AgentFactory, "ensure_implementations_registered", classmethod(lambda _cls: None))
    monkeypatch.setattr(
        AgentFactory,
        "list_implementations",
        classmethod(lambda _cls: {agent_name: implementation}),
    )

    catalog = build_prompt_block_catalog(agent_name=agent_name, role=ExecutionType.SUB_AGENT)
    defaults = default_prompt_block_ids(catalog, agent_name=agent_name)

    assert block_id in {item.id for item in catalog}
    assert block_id not in defaults
    assert block_id in project_prompt_block_ids(catalog, [block_id])


def test_subagent_exclusion_rejects_unknown_blocks(monkeypatch) -> None:
    agent_name = "recommendation_worker"
    agent_config = AgentConfig(name=agent_name, exclude_prompt_block_ids=("unknown_recommendation_block",))
    implementation = SimpleNamespace(_agent_config=agent_config)
    monkeypatch.setattr(AgentFactory, "ensure_implementations_registered", classmethod(lambda _cls: None))
    monkeypatch.setattr(
        AgentFactory,
        "list_implementations",
        classmethod(lambda _cls: {agent_name: implementation}),
    )
    catalog = build_prompt_block_catalog(agent_name=agent_name, role=ExecutionType.SUB_AGENT)

    with pytest.raises(PromptBlockContractError, match="not in its catalog"):
        default_prompt_block_ids(catalog, agent_name=agent_name)


def test_subagent_exclusion_rejects_managed_blocks(monkeypatch) -> None:
    agent_name = "recommendation_worker"
    catalog = build_prompt_block_catalog(agent_name=agent_name, role=ExecutionType.SUB_AGENT)
    managed_id = next(item.id for item in catalog if not item.capabilities.can_remove)
    agent_config = AgentConfig(name=agent_name, exclude_prompt_block_ids=(managed_id,))
    implementation = SimpleNamespace(_agent_config=agent_config)
    monkeypatch.setattr(AgentFactory, "ensure_implementations_registered", classmethod(lambda _cls: None))
    monkeypatch.setattr(
        AgentFactory,
        "list_implementations",
        classmethod(lambda _cls: {agent_name: implementation}),
    )

    with pytest.raises(PromptBlockContractError, match="managed prompt blocks"):
        default_prompt_block_ids(catalog, agent_name=agent_name)
