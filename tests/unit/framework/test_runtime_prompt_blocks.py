from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

from app.endpoints import chat_preparation
from framework.agents import _prompt_mixin as prompt_mixin_mod
from framework.agents.sub_agent import SubAgent
from framework.context.tool_context import ensure_request_cache
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import ExecutionContext
from framework.prompts.block_registry import PromptBlockRegistration, PromptBlockRegistry
from framework.prompts.db_blocks import runtime_db_prompt_blocks
from framework.prompts.errors import PromptBlockContractError
from framework.prompts.metadata_overrides import effective_prompt_block_override, prompt_block_enabled, prompt_block_ttl
from framework.prompts.runtime_blocks import (
    RuntimePromptBlockGroups,
    add_prompt_block_groups_to_request_context,
    build_user_turn_input_with_runtime_context,
    configured_dynamic_block_names,
    extract_runtime_user_context_blocks,
    get_default_dynamic_block_ids,
    merge_prompt_block_groups,
    route_configured_registered_prompt_blocks,
    route_prompt_blocks,
    route_registered_prompt_blocks,
)
from framework.prompts.tasks_overview_snapshot import TASKS_OVERVIEW_SNAPSHOT_METADATA_KEY
from framework.prompts.user_memory_snapshot import (
    USER_MEMORY_SNAPSHOT_ANCHOR_UPDATED_AT_METADATA_KEY,
    USER_MEMORY_SNAPSHOT_METADATA_KEY,
    USER_MEMORY_SNAPSHOT_SCOPE_METADATA_KEY,
)

pytestmark = pytest.mark.unit


def test_route_prompt_blocks_wraps_and_groups_by_message_and_reminder_tag():
    groups = route_prompt_blocks(
        [
            {
                "name": "selected_account",
                "body": "Acme Corp",
                "message": "user",
                "scope": "turn",
                "mode": "real_time",
                "tags": ["evidence"],
                "order": 20,
            },
            {
                "name": "system_hint",
                "body": "Be concise",
                "message": "system",
                "scope": "conversation",
                "mode": "cached",
                "order": 10,
            },
            {
                "name": "datetime",
                "body": "Today",
                "message": "user",
                "scope": "turn",
                "tags": ["reminder"],
                "order": 30,
            },
        ]
    )

    assert groups.sorted_system() == ["<system_hint>\nBe concise\n</system_hint>"]
    assert groups.sorted_user_prefixes() == ["<selected_account>\nAcme Corp\n</selected_account>"]
    assert groups.sorted_user_reminders() == ["<datetime>\nToday\n</datetime>"]


def test_route_prompt_blocks_rejects_blank_body_and_avoids_double_wrapping():
    groups = route_prompt_blocks(
        [
            {
                "name": "wrapped_block",
                "body": "<wrapped_block>\nready\n</wrapped_block>",
            },
        ]
    )

    assert groups.sorted_user_prefixes() == ["<wrapped_block>\nready\n</wrapped_block>"]

    with pytest.raises(PromptBlockContractError, match="body cannot be blank"):
        route_prompt_blocks([{"name": "blank_block", "body": "  "}])


def test_runtime_db_prompt_blocks_omits_static_rows_rendered_by_system_composer():
    rows = runtime_db_prompt_blocks(
        [
            {
                "name": "tenant_guidance",
                "type": "static",
                "scope": None,
                "body": "Prefer concise updates.",
            }
        ]
    )
    assert rows == []


def test_route_prompt_blocks_rejects_invalid_block_names():
    with pytest.raises(ValueError, match="Invalid prompt block name 'bad name'"):
        route_prompt_blocks([{"name": "bad name", "body": "ignore me"}])


@pytest.mark.parametrize("name", ["request_context", "system_reminders", "system_events"])
def test_route_prompt_blocks_rejects_context_surface_names(name: str):
    with pytest.raises(PromptBlockContractError, match="reserved for a context surface"):
        route_prompt_blocks([{"name": name, "body": "ignore me"}])


@pytest.mark.parametrize(
    ("block", "message"),
    [
        ({"name": "valid_block", "body": None}, "body must be a string"),
        ({"name": "valid_block", "body": "body", "enabled": "yes"}, "enabled must be a boolean"),
        ({"name": "valid_block", "body": "body", "scope": "session"}, "scope must be"),
        ({"name": "valid_block", "body": "body", "message": "assistant"}, "Invalid prompt block message"),
        ({"name": "valid_block", "body": "body", "scope": "turn", "message": "system"}, "message must be 'user'"),
        ({"name": "valid_block", "body": "body", "tags": [" reminder"]}, "tag at index 0 cannot contain"),
        ({"name": "valid_block", "body": "body", "order": True}, "order must be an integer"),
    ],
)
def test_route_prompt_blocks_rejects_malformed_metadata(block: dict[str, object], message: str):
    with pytest.raises(ValueError, match=message):
        route_prompt_blocks([block])


def test_route_registered_prompt_blocks_uses_registry_metadata():
    registry = PromptBlockRegistry()
    registry._register(PromptBlockRegistration(name="stable_context", scope="conversation", order=10))
    registry._register(PromptBlockRegistration(name="turn_context", scope="turn", order=20))
    registry._register(PromptBlockRegistration(name="turn_memory", scope="turn", tags=["reminder"], order=30))

    groups = route_registered_prompt_blocks(
        {
            "turn_memory": "<turn_memory>Remember Apollo</turn_memory>",
            "stable_context": "<stable_context>Always available</stable_context>",
            "turn_context": "<turn_context>Selected account</turn_context>",
        },
        agent_name="TestAgent",
        registry=registry,
    )

    assert groups.sorted_system() == ["<stable_context>Always available</stable_context>"]
    assert groups.sorted_user_prefixes() == ["<turn_context>Selected account</turn_context>"]
    assert groups.sorted_user_reminders() == ["<turn_memory>Remember Apollo</turn_memory>"]


def test_configured_dynamic_block_names_treats_empty_selection_as_authoritative():
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(name="optional_context", agents=["TestAgent"], builder=lambda: None, configurable=True)
    )
    registry._register(
        PromptBlockRegistration(
            name="automatic_context", agents=["TestAgent"], builder=lambda: None, configurable=False
        )
    )

    assert get_default_dynamic_block_ids("TestAgent", registry=registry) == ["optional_context"]
    assert configured_dynamic_block_names("TestAgent", None, registry=registry) is None
    assert configured_dynamic_block_names("TestAgent", {}, registry=registry) is None
    assert configured_dynamic_block_names("TestAgent", {"block_ids": []}, registry=registry) == ["automatic_context"]


def test_configured_dynamic_block_names_rejects_malformed_selection():
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(name="optional_context", agents=["TestAgent"], builder=lambda: None, configurable=True)
    )
    registry._register(
        PromptBlockRegistration(
            name="automatic_context", agents=["TestAgent"], builder=lambda: None, configurable=False
        )
    )

    with pytest.raises(ValueError, match="block_ids must be a list"):
        configured_dynamic_block_names("TestAgent", {"block_ids": None}, registry=registry)
    with pytest.raises(ValueError, match="block_ids must be a list"):
        configured_dynamic_block_names("TestAgent", {"block_ids": "optional_context"}, registry=registry)
    with pytest.raises(ValueError, match="duplicate selected_block_ids value"):
        configured_dynamic_block_names(
            "TestAgent",
            {"block_ids": ["optional_context", "optional_context"]},
            registry=registry,
        )


def test_configured_dynamic_block_names_honors_metadata_override_targeting():
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(
            name="retargeted_context",
            agents=["OtherAgent"],
            builder=lambda: None,
            configurable=True,
        )
    )
    registry._register(
        PromptBlockRegistration(
            name="disabled_context",
            agents=["TestAgent"],
            builder=lambda: None,
            configurable=True,
        )
    )

    assert configured_dynamic_block_names(
        "TestAgent",
        {"block_ids": ["retargeted_context"]},
        prompt_block_overrides={
            "retargeted_context": {"agents": ["TestAgent"], "enabled": True, "order": 5},
            "disabled_context": {"enabled": False},
        },
        registry=registry,
    ) == ["retargeted_context"]


def test_configured_dynamic_block_names_rejects_unavailable_selection():
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(
            name="disabled_context",
            agents=["TestAgent"],
            builder=lambda: None,
            configurable=True,
        )
    )

    with pytest.raises(PromptBlockContractError, match="unavailable blocks"):
        configured_dynamic_block_names(
            "TestAgent",
            {"block_ids": ["disabled_context"]},
            prompt_block_overrides={"disabled_context": {"enabled": False}},
            registry=registry,
        )


def test_configured_dynamic_block_names_ignores_non_targeted_disabled_override():
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(
            name="shared_context",
            agents=["TestAgent"],
            builder=lambda: None,
            configurable=True,
        )
    )

    assert configured_dynamic_block_names(
        "TestAgent",
        {"block_ids": ["shared_context"]},
        prompt_block_overrides={"shared_context": {"agents": ["OtherAgent"], "enabled": False}},
        registry=registry,
    ) == ["shared_context"]


def test_default_dynamic_block_ids_honor_metadata_override_targeting():
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(
            name="retargeted_context",
            agents=["OtherAgent"],
            builder=lambda: None,
            configurable=True,
        )
    )
    registry._register(
        PromptBlockRegistration(
            name="disabled_context",
            agents=["TestAgent"],
            builder=lambda: None,
            configurable=True,
        )
    )

    assert get_default_dynamic_block_ids(
        "TestAgent",
        prompt_block_overrides={
            "retargeted_context": {"agents": ["TestAgent"], "enabled": True, "order": 5},
            "disabled_context": {"enabled": False},
        },
        registry=registry,
    ) == ["retargeted_context"]


def test_default_dynamic_block_ids_ignores_non_targeted_disabled_override():
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(
            name="shared_context",
            agents=["TestAgent"],
            builder=lambda: None,
            configurable=True,
        )
    )

    assert get_default_dynamic_block_ids(
        "TestAgent",
        prompt_block_overrides={"shared_context": {"agents": ["OtherAgent"], "enabled": False}},
        registry=registry,
    ) == ["shared_context"]


@pytest.mark.parametrize(
    ("agents", "message"),
    [
        ([" TestAgent"], "agent name at index 0 cannot contain leading or trailing whitespace"),
        (["TestAgent "], "agent name at index 0 cannot contain leading or trailing whitespace"),
        ([""], "agent name at index 0 cannot be blank"),
        ([123], "agent name at index 0 must be a string"),
        (["TestAgent", "TestAgent"], "duplicate agent name 'TestAgent'"),
        (["all_agents"], "agent alias 'all_agents' is not supported"),
    ],
)
def test_prompt_block_override_agent_targets_reject_malformed_entries(agents: list[object], message: str):
    with pytest.raises(ValueError, match=message):
        effective_prompt_block_override("TestAgent", {"agents": agents})


def test_prompt_block_override_agent_targets_accept_db_global_empty_list():
    override = {"agents": [], "enabled": False}

    assert effective_prompt_block_override("TestAgent", override) is override


def test_agents_targeted_dynamic_defaults_cover_user_created_agents():
    """``agents=`` on a configurable dynamic block is the code-agent default
    assignment; agents without a code implementation (user-created) always get
    the block by default, while unlisted code agents do not."""
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(
            name="slack_context",
            agents=["SlackAgent"],
            builder=lambda: None,
            configurable=True,
        )
    )

    assert get_default_dynamic_block_ids("SlackAgent", registry=registry) == ["slack_context"]
    assert get_default_dynamic_block_ids("ResearchAgent", registry=registry) == []
    assert get_default_dynamic_block_ids("TenantBuiltSubAgent", registry=registry) == ["slack_context"]


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"order": "first"}, "order must be an integer"),
        ({"scope": "session"}, "Invalid prompt block scope"),
        ({"message": "assistant"}, "Invalid prompt block message"),
        ({"scope": "turn", "message": "system"}, "message must be 'user'"),
        ({"enabled": "false"}, "enabled must be a boolean"),
        ({"tags": "reminder"}, "tags must be a list"),
    ],
)
def test_route_registered_prompt_blocks_rejects_malformed_overrides(
    override: dict[str, object],
    message: str,
):
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(name="shared_context", agents=["TestAgent"], builder=lambda: None, configurable=True)
    )

    with pytest.raises(ValueError, match=message):
        route_registered_prompt_blocks(
            {"shared_context": "<shared_context>body</shared_context>"},
            agent_name="TestAgent",
            prompt_block_overrides={"shared_context": override},
            registry=registry,
        )


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ([], "prompt_block_overrides must be an object"),
        ({" shared_context": {}}, "keys cannot contain leading or trailing whitespace"),
        ({"shared_context": []}, r"prompt_block_overrides\['shared_context'\] must be an object"),
    ],
)
def test_route_registered_prompt_blocks_rejects_malformed_override_map(
    overrides: object,
    message: str,
):
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(name="shared_context", agents=["TestAgent"], builder=lambda: None, configurable=True)
    )

    with pytest.raises(ValueError, match=message):
        route_registered_prompt_blocks(
            {"shared_context": "<shared_context>body</shared_context>"},
            agent_name="TestAgent",
            prompt_block_overrides=overrides,  # type: ignore[arg-type]
            registry=registry,
        )


def test_prompt_block_ttl_rejects_malformed_override():
    reg = PromptBlockRegistration(name="shared_context", agents=["TestAgent"], builder=lambda: None, configurable=True)

    with pytest.raises(ValueError, match="ttl must be an integer"):
        prompt_block_ttl(reg, {"ttl": True})

    with pytest.raises(ValueError, match="override must be an object"):
        prompt_block_ttl(reg, [])  # type: ignore[arg-type]


def test_prompt_block_enabled_rejects_malformed_override():
    reg = PromptBlockRegistration(name="shared_context", agents=["TestAgent"], builder=lambda: None, configurable=True)

    with pytest.raises(ValueError, match="enabled must be a boolean"):
        prompt_block_enabled(reg, {"enabled": "false"})


def test_route_configured_registered_prompt_blocks_keeps_selected_plus_non_configurable():
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(name="optional_context", agents=["TestAgent"], builder=lambda: None, configurable=True)
    )
    registry._register(
        PromptBlockRegistration(name="selected_context", agents=["TestAgent"], builder=lambda: None, configurable=True)
    )
    registry._register(
        PromptBlockRegistration(
            name="automatic_context", agents=["TestAgent"], builder=lambda: None, configurable=False
        )
    )

    groups = route_configured_registered_prompt_blocks(
        {
            "optional_context": "<optional_context>optional</optional_context>",
            "selected_context": "<selected_context>selected</selected_context>",
            "automatic_context": "<automatic_context>automatic</automatic_context>",
        },
        agent_name="TestAgent",
        prompt_config={"block_ids": ["selected_context"]},
        registry=registry,
    )

    assert groups.sorted_system() == [
        "<automatic_context>automatic</automatic_context>",
        "<selected_context>selected</selected_context>",
    ]


def test_route_configured_registered_prompt_blocks_honors_agent_assignment():
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(
            name="slack_context",
            agents=["SlackAgent"],
            builder=lambda: None,
            configurable=True,
        )
    )

    groups = route_configured_registered_prompt_blocks(
        {"slack_context": "<slack_context>user-created root or delegated</slack_context>"},
        agent_name="TenantBuiltSubAgent",
        prompt_config={"block_ids": ["slack_context"]},
        registry=registry,
    )

    assert groups.sorted_system() == ["<slack_context>user-created root or delegated</slack_context>"]

    # A code agent the block is not assigned to has no such catalog entry, so
    # a blocks-authority composition selecting it is a contract violation.
    with pytest.raises(PromptBlockContractError, match="unavailable"):
        route_configured_registered_prompt_blocks(
            {"slack_context": "<slack_context>unassigned</slack_context>"},
            agent_name="ResearchAgent",
            prompt_config={"block_ids": ["slack_context"]},
            registry=registry,
        )


def test_route_configured_registered_prompt_blocks_rejects_malformed_override_selection():
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(
            name="retargeted_context",
            agents=["OtherAgent"],
            builder=lambda: None,
            configurable=True,
        )
    )

    with pytest.raises(ValueError, match="agent name at index 0 cannot contain leading or trailing whitespace"):
        route_configured_registered_prompt_blocks(
            {"retargeted_context": "<retargeted_context>body</retargeted_context>"},
            agent_name="TestAgent",
            prompt_config={"block_ids": ["retargeted_context"]},
            prompt_block_overrides={"retargeted_context": {"agents": [" TestAgent"]}},
            registry=registry,
        )


def test_merge_prompt_block_groups_allows_omitted_groups():
    runtime_groups = RuntimePromptBlockGroups(
        system_blocks=[(20, "runtime_system", "<runtime_system>runtime</runtime_system>")],
    )
    extra_groups = RuntimePromptBlockGroups(
        user_reminder_blocks=[(10, "extra_reminder", "<extra_reminder>extra</extra_reminder>")],
    )

    empty = merge_prompt_block_groups()
    merged = merge_prompt_block_groups(runtime_groups, None, extra_groups)

    assert empty.sorted_system() == []
    assert merged.sorted_system() == ["<runtime_system>runtime</runtime_system>"]
    assert merged.sorted_user_reminders() == ["<extra_reminder>extra</extra_reminder>"]


def test_merge_prompt_block_groups_merges_all_placements_by_order():
    first = RuntimePromptBlockGroups(
        system_blocks=[(30, "late_system", "<late_system>late</late_system>")],
        user_prefix_blocks=[(20, "middle_prefix", "<middle_prefix>middle</middle_prefix>")],
        user_reminder_blocks=[(10, "early_reminder", "<early_reminder>early</early_reminder>")],
    )
    second = RuntimePromptBlockGroups(
        system_blocks=[(10, "early_system", "<early_system>early</early_system>")],
        user_prefix_blocks=[(30, "late_prefix", "<late_prefix>late</late_prefix>")],
        user_reminder_blocks=[(20, "middle_reminder", "<middle_reminder>middle</middle_reminder>")],
    )
    third = RuntimePromptBlockGroups(
        system_blocks=[(20, "middle_system", "<middle_system>middle</middle_system>")],
        user_prefix_blocks=[(10, "early_prefix", "<early_prefix>early</early_prefix>")],
        user_reminder_blocks=[(30, "late_reminder", "<late_reminder>late</late_reminder>")],
    )

    merged = merge_prompt_block_groups(first, second, third)

    assert merged.sorted_system() == [
        "<early_system>early</early_system>",
        "<middle_system>middle</middle_system>",
        "<late_system>late</late_system>",
    ]
    assert merged.sorted_user_prefixes() == [
        "<early_prefix>early</early_prefix>",
        "<middle_prefix>middle</middle_prefix>",
        "<late_prefix>late</late_prefix>",
    ]
    assert merged.sorted_user_reminders() == [
        "<early_reminder>early</early_reminder>",
        "<middle_reminder>middle</middle_reminder>",
        "<late_reminder>late</late_reminder>",
    ]


def test_add_prompt_block_groups_to_request_context():
    request_context = RuntimeContext(runtime_prompt_blocks={"existing": "<existing>x</existing>"})

    added_names = add_prompt_block_groups_to_request_context(
        request_context,
        RuntimePromptBlockGroups(
            system_blocks=[
                (10, "existing", "<existing>new</existing>"),
                (15, "system_one", "<system_one>one</system_one>"),
            ],
            user_prefix_blocks=[(20, "evidence", "<evidence>facts</evidence>")],
            user_reminder_blocks=[(30, "reminder", "<reminder>now</reminder>")],
        ),
    )

    assert request_context.runtime_prompt_blocks == {
        "existing": "<existing>x</existing>",
        "prompt_block:0": "<existing>new</existing>",
        "system_one": "<system_one>one</system_one>",
    }
    assert request_context.user_prompt_prefix_blocks == ["<evidence>facts</evidence>"]
    assert request_context.user_prompt_reminder_blocks == ["<reminder>now</reminder>"]
    assert added_names == ["evidence", "reminder", "prompt_block:0", "system_one"]


def test_add_prompt_block_groups_to_request_context_merges_groups_by_order():
    request_context = RuntimeContext()
    runtime_groups = RuntimePromptBlockGroups(
        system_blocks=[(20, "runtime_system", "<runtime_system>runtime</runtime_system>")],
        user_prefix_blocks=[(30, "runtime_prefix", "<runtime_prefix>runtime</runtime_prefix>")],
        user_reminder_blocks=[(10, "runtime_reminder", "<runtime_reminder>runtime</runtime_reminder>")],
    )
    registered_groups = RuntimePromptBlockGroups(
        system_blocks=[(10, "registered_system", "<registered_system>registered</registered_system>")],
        user_prefix_blocks=[(5, "registered_prefix", "<registered_prefix>registered</registered_prefix>")],
        user_reminder_blocks=[(40, "registered_reminder", "<registered_reminder>registered</registered_reminder>")],
    )

    add_prompt_block_groups_to_request_context(request_context, runtime_groups, registered_groups)

    assert list(request_context.runtime_prompt_blocks.values()) == [
        "<registered_system>registered</registered_system>",
        "<runtime_system>runtime</runtime_system>",
    ]
    assert request_context.user_prompt_prefix_blocks == [
        "<registered_prefix>registered</registered_prefix>",
        "<runtime_prefix>runtime</runtime_prefix>",
    ]
    assert request_context.user_prompt_reminder_blocks == [
        "<runtime_reminder>runtime</runtime_reminder>",
        "<registered_reminder>registered</registered_reminder>",
    ]


def test_build_user_turn_input_with_runtime_context_persists_only_replay_safe_context():
    request_context = RuntimeContext(
        runtime_prompt_blocks={
            "page": "<page_context>Pipeline</page_context>",
            "selection": "<selection_context>Acme Corp</selection_context>",
            "prompt_block:0": "<stable_system_context>not turn input</stable_system_context>",
        }
    )

    replay_input = build_user_turn_input_with_runtime_context(
        "What should I do next?",
        prefixes=["<selected_account>ARR $120k</selected_account>"],
        context_blocks=extract_runtime_user_context_blocks(request_context),
    )

    assert replay_input == (
        "<selected_account>ARR $120k</selected_account>\n\n"
        "What should I do next?\n\n"
        "<turn_context>\n"
        "<page_context>Pipeline</page_context>\n\n"
        "<selection_context>Acme Corp</selection_context>\n"
        "</turn_context>"
    )


def test_build_persisted_turn_input_excludes_default_conversation_scope_db_block():
    tenant_rows = runtime_db_prompt_blocks(
        [
            {"name": "tenant_guidance", "type": "static", "body": "Stable tenant policy."},
        ]
    )
    runtime_groups = route_prompt_blocks(
        [
            *tenant_rows,
            {"name": "selected_account", "body": "Acme Corp", "scope": "turn"},
            {"name": "current_notice", "body": "Only for this request", "scope": "turn", "tags": ["reminder"]},
        ]
    )
    request_context = RuntimeContext()

    persisted = chat_preparation._build_persisted_turn_input(
        "What should I do next?",
        request_context=request_context,
        runtime_prompt_groups=runtime_groups,
    )

    assert persisted == {
        "kind": "text",
        "content": "<selected_account>\nAcme Corp\n</selected_account>\n\nWhat should I do next?",
    }
    assert "tenant_guidance" not in persisted["content"]
    assert "current_notice" not in persisted["content"]
    assert "<system_reminders>" not in persisted["content"]


def test_build_persisted_turn_input_excludes_reloaded_mutable_runtime_blocks():
    request_context = RuntimeContext(
        runtime_prompt_blocks={
            "page": "<page_context>Pipeline</page_context>",
            "selection": "<selection_context>Acme Corp</selection_context>",
            "user_memory": "<user_memory>\n- User prefers concise answers.\n</user_memory>",
            "available_wiki": "<available_wiki>\n  <page_count>4</page_count>\n</available_wiki>",
        }
    )
    runtime_groups = route_prompt_blocks([])

    persisted = chat_preparation._build_persisted_turn_input(
        "What should I do next?",
        request_context=request_context,
        runtime_prompt_groups=runtime_groups,
    )

    assert persisted == {
        "kind": "text",
        "content": (
            "What should I do next?\n\n"
            "<turn_context>\n"
            "<page_context>Pipeline</page_context>\n\n"
            "<selection_context>Acme Corp</selection_context>\n"
            "</turn_context>"
        ),
    }


@pytest.mark.asyncio
async def test_persist_conversation_start_prompt_snapshots_writes_memory_and_tasks(monkeypatch):
    captured: dict[str, object] = {}
    ensure_request_cache()["user_memory_snapshot_metadata"] = {
        USER_MEMORY_SNAPSHOT_SCOPE_METADATA_KEY: "u1:agent-x:uc=1:ac=1",
        USER_MEMORY_SNAPSHOT_ANCHOR_UPDATED_AT_METADATA_KEY: "2026-01-01T00:00:00+00:00",
    }

    async def fake_update_conversation(conversation_id, **kwargs):
        captured["conversation_id"] = conversation_id
        captured.update(kwargs)

    monkeypatch.setattr(chat_preparation.ConversationService, "update_conversation", fake_update_conversation)

    metadata = chat_preparation._conversation_start_prompt_snapshot_metadata(
        conversation_metadata={},
        context_blocks_snapshot={
            "tasks_overview": "<tasks_overview>Tasks</tasks_overview>",
            "user_memory": "<user_memory>Memory</user_memory>",
        },
    )

    await chat_preparation._persist_conversation_start_prompt_snapshots(
        conversation_id="conv-1",
        metadata=metadata,
    )

    snapshot_anchor_updated_at = metadata[USER_MEMORY_SNAPSHOT_ANCHOR_UPDATED_AT_METADATA_KEY]
    datetime.fromisoformat(snapshot_anchor_updated_at)
    assert captured == {
        "conversation_id": "conv-1",
        "metadata": {
            TASKS_OVERVIEW_SNAPSHOT_METADATA_KEY: "<tasks_overview>Tasks</tasks_overview>",
            USER_MEMORY_SNAPSHOT_METADATA_KEY: "<user_memory>Memory</user_memory>",
            USER_MEMORY_SNAPSHOT_SCOPE_METADATA_KEY: "u1:agent-x:uc=1:ac=1",
            USER_MEMORY_SNAPSHOT_ANCHOR_UPDATED_AT_METADATA_KEY: snapshot_anchor_updated_at,
        },
        "return_updated": False,
    }


@pytest.mark.asyncio
async def test_persist_conversation_start_prompt_snapshots_does_not_replace_existing_memory(monkeypatch):
    captured: dict[str, object] = {}
    ensure_request_cache()["user_memory_snapshot_metadata"] = {
        USER_MEMORY_SNAPSHOT_SCOPE_METADATA_KEY: "u1:agent-x:uc=1:ac=1",
        USER_MEMORY_SNAPSHOT_ANCHOR_UPDATED_AT_METADATA_KEY: "2026-01-01T00:00:00+00:00",
    }

    async def fake_update_conversation(conversation_id, **kwargs):
        captured["conversation_id"] = conversation_id
        captured.update(kwargs)

    monkeypatch.setattr(chat_preparation.ConversationService, "update_conversation", fake_update_conversation)

    metadata = chat_preparation._conversation_start_prompt_snapshot_metadata(
        conversation_metadata={
            USER_MEMORY_SNAPSHOT_METADATA_KEY: "<user_memory>Stored</user_memory>",
            USER_MEMORY_SNAPSHOT_SCOPE_METADATA_KEY: "-:-:uc=1:ac=1",
            USER_MEMORY_SNAPSHOT_ANCHOR_UPDATED_AT_METADATA_KEY: "2026-01-01T00:00:00+00:00",
        },
        context_blocks_snapshot={
            "tasks_overview": "<tasks_overview>Tasks</tasks_overview>",
            "user_memory": "<user_memory>Fresh</user_memory>",
        },
    )

    await chat_preparation._persist_conversation_start_prompt_snapshots(
        conversation_id="conv-1",
        metadata=metadata,
    )

    assert captured["metadata"] == {
        TASKS_OVERVIEW_SNAPSHOT_METADATA_KEY: "<tasks_overview>Tasks</tasks_overview>",
    }


@pytest.mark.asyncio
async def test_persist_conversation_start_prompt_snapshots_advances_pin_after_delta_render(monkeypatch):
    captured: dict[str, object] = {}
    ensure_request_cache()["user_memory_snapshot_refreshed_metadata"] = {
        USER_MEMORY_SNAPSHOT_METADATA_KEY: "<user_memory>Stored + delta</user_memory>",
        USER_MEMORY_SNAPSHOT_SCOPE_METADATA_KEY: "-:-:uc=1:ac=1",
        USER_MEMORY_SNAPSHOT_ANCHOR_UPDATED_AT_METADATA_KEY: "2026-01-02T00:00:00+00:00",
    }

    async def fake_update_conversation(conversation_id, **kwargs):
        captured["conversation_id"] = conversation_id
        captured.update(kwargs)

    monkeypatch.setattr(chat_preparation.ConversationService, "update_conversation", fake_update_conversation)

    metadata = chat_preparation._conversation_start_prompt_snapshot_metadata(
        conversation_metadata={
            USER_MEMORY_SNAPSHOT_METADATA_KEY: "<user_memory>Stored</user_memory>",
            USER_MEMORY_SNAPSHOT_SCOPE_METADATA_KEY: "-:-:uc=1:ac=1",
            USER_MEMORY_SNAPSHOT_ANCHOR_UPDATED_AT_METADATA_KEY: "2026-01-01T00:00:00+00:00",
        },
        context_blocks_snapshot={
            "user_memory": "<user_memory>Stored</user_memory>",
        },
    )

    await chat_preparation._persist_conversation_start_prompt_snapshots(
        conversation_id="conv-1",
        metadata=metadata,
    )

    assert captured["metadata"] == {
        USER_MEMORY_SNAPSHOT_METADATA_KEY: "<user_memory>Stored + delta</user_memory>",
        USER_MEMORY_SNAPSHOT_SCOPE_METADATA_KEY: "-:-:uc=1:ac=1",
        USER_MEMORY_SNAPSHOT_ANCHOR_UPDATED_AT_METADATA_KEY: "2026-01-02T00:00:00+00:00",
    }


@pytest.mark.asyncio
async def test_persist_conversation_start_prompt_snapshots_repairs_incomplete_existing_memory(monkeypatch):
    captured: dict[str, object] = {}
    ensure_request_cache()["user_memory_snapshot_metadata"] = {
        USER_MEMORY_SNAPSHOT_SCOPE_METADATA_KEY: "u1:agent-x:uc=1:ac=1",
        USER_MEMORY_SNAPSHOT_ANCHOR_UPDATED_AT_METADATA_KEY: "2026-01-02T00:00:00+00:00",
    }

    async def fake_update_conversation(conversation_id, **kwargs):
        captured["conversation_id"] = conversation_id
        captured.update(kwargs)

    monkeypatch.setattr(chat_preparation.ConversationService, "update_conversation", fake_update_conversation)

    metadata = chat_preparation._conversation_start_prompt_snapshot_metadata(
        conversation_metadata={USER_MEMORY_SNAPSHOT_METADATA_KEY: "<user_memory>Stored</user_memory>"},
        context_blocks_snapshot={
            "user_memory": "<user_memory>Fresh</user_memory>",
        },
    )

    await chat_preparation._persist_conversation_start_prompt_snapshots(
        conversation_id="conv-1",
        metadata=metadata,
    )

    assert captured["metadata"] == {
        USER_MEMORY_SNAPSHOT_METADATA_KEY: "<user_memory>Fresh</user_memory>",
        USER_MEMORY_SNAPSHOT_SCOPE_METADATA_KEY: "u1:agent-x:uc=1:ac=1",
        USER_MEMORY_SNAPSHOT_ANCHOR_UPDATED_AT_METADATA_KEY: "2026-01-02T00:00:00+00:00",
    }


@pytest.mark.asyncio
async def test_persist_conversation_start_prompt_snapshots_records_failure_metric(monkeypatch):
    increments: list[str] = []

    async def fail_update_conversation(*_args, **_kwargs):
        raise RuntimeError("database offline")

    monkeypatch.setattr(chat_preparation.ConversationService, "update_conversation", fail_update_conversation)
    monkeypatch.setattr(chat_preparation, "safe_increment", increments.append)

    await chat_preparation._persist_conversation_start_prompt_snapshots(
        conversation_id="conv-1",
        metadata={USER_MEMORY_SNAPSHOT_METADATA_KEY: "<user_memory>Memory</user_memory>"},
    )

    assert increments == ["conversation_start_prompt_snapshot_persist_failed"]


def test_conversation_start_prompt_snapshot_metadata_rejects_malformed_snapshots():
    metadata = chat_preparation._conversation_start_prompt_snapshot_metadata(
        conversation_metadata={},
        context_blocks_snapshot={
            "tasks_overview": " <tasks_overview>Tasks</tasks_overview>",
            "user_memory": " ",
        },
    )

    assert metadata == {}


def test_build_user_turn_input_with_runtime_context_preserves_content_parts():
    parts = [{"type": "text", "text": "Analyze this"}, {"type": "image_url", "image_url": {"url": "https://x"}}]

    replay_input = build_user_turn_input_with_runtime_context(
        parts,
        prefixes=["<selected_rows>row 1</selected_rows>"],
        context_blocks=["<page_context>Sheet</page_context>"],
    )

    assert replay_input == [
        {"type": "text", "text": "<selected_rows>row 1</selected_rows>"},
        {"type": "text", "text": "Analyze this"},
        {"type": "image_url", "image_url": {"url": "https://x"}},
        {"type": "text", "text": "<turn_context>\n<page_context>Sheet</page_context>\n</turn_context>"},
    ]


@pytest.mark.asyncio
async def test_sub_agent_prompt_block_build_has_bounded_timeout(monkeypatch):
    async def _slow_build_blocks(*_args, **_kwargs):
        await asyncio.sleep(1)
        return {"slow_context": "<slow_context>late</slow_context>"}

    monkeypatch.setattr(prompt_mixin_mod, "_SUB_AGENT_PROMPT_BLOCK_BUILD_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr("framework.prompts.block_registry.prompt_block_registry.build_blocks", _slow_build_blocks)

    sub_agent = SubAgent(name="MainAgent", llm_service=object())
    execution_context = ExecutionContext(call_id="sub_call", parent_call_id="parent", conversation_id="conv")
    request_context = RuntimeContext(
        db_prompt_block_rows=[
            {
                "id": "company-context",
                "name": "company_context",
                "description": "Company context.",
                "message": "system",
                "type": "dynamic",
                "mode": "real_time",
                "scope": "turn",
                "tags": [],
                "order": None,
                "ttl": None,
                "agents": ["MainAgent"],
                "owner_agent_id": None,
                "enabled": True,
                "revision": 1,
                "created_by": None,
                "created_at": "2026-01-01T00:00:00",
                "updated_at": "2026-01-01T00:00:00",
                "body": None,
            }
        ]
    )

    prepared = await sub_agent._prepare_request_context(request_context, execution_context)

    assert prepared.runtime_prompt_blocks == {}
    assert prepared.context_snapshots["MainAgent"] is None
    assert execution_context.get_custom_metrics()["sub_agent_prompt_block_build_timeout"] is True


def test_configured_dynamic_block_names_raises_on_stale_selection():
    registry = PromptBlockRegistry()
    registry._register(
        PromptBlockRegistration(
            name="valid_context",
            agents=["TestAgent"],
            builder=lambda: None,
            configurable=True,
        )
    )
    stale_config = {"block_ids": ["valid_context", "deleted_block"]}

    with pytest.raises(PromptBlockContractError, match="unavailable"):
        configured_dynamic_block_names("TestAgent", stale_config, registry=registry)


def test_route_prompt_blocks_orders_unconfigured_blocks_after_the_configured_composition():
    groups = route_prompt_blocks(
        [
            {"name": "inline_request_block", "body": "inline", "order": 10, "message": "user"},
            {"name": "configured_second", "body": "second", "message": "user"},
            {"name": "configured_first", "body": "first", "message": "user"},
        ],
        ordered_block_ids=["configured_first", "configured_second"],
    )
    groups.add_reminders(["remember this"], name_prefix="memory_reminder")

    assert [name for _order, name, _content in sorted(groups.user_prefix_blocks)] == [
        "configured_first",
        "configured_second",
        "inline_request_block",
    ]
    assert [name for _order, name, _content in sorted(groups.user_reminder_blocks)] == ["memory_reminder:0"]
