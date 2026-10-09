from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
import uuid

from fastapi import HTTPException, status
from pydantic import ValidationError
import pytest

from app.endpoints import subagents
from framework.models.agent_models import AgentConfig
from framework.models.enums import ExecutionType
from framework.services.agent_tool_assignment_service import ActiveAgentToolAssignments

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("enabled", ["false", 0, 1, None])
def test_create_rejects_non_boolean_availability(enabled: object) -> None:
    with pytest.raises(ValidationError, match="enabled"):
        subagents.SubAgentCreateRequest(
            name="Child",
            description="Child agent",
            enabled=enabled,
            tool_ids=[],
            kb_ids=[],
            skill_ids=[],
            artifact_ids=[],
            guardrail_ids=[],
        )


@pytest.fixture(autouse=True)
def _canonical_assignment_reader(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_active_agent_tool_assignments(_db, agent_ids=None):
        ids = list(agent_ids or [])
        return {
            agent_id: ActiveAgentToolAssignments(
                agent_id=agent_id,
                agent_name="Child",
                tool_fingerprints=(),
            )
            for agent_id in ids
        }

    monkeypatch.setattr(subagents, "get_active_agent_tool_assignments", fake_get_active_agent_tool_assignments)


class _FakeDB:
    async def get_agent(self, agent_id: str) -> AgentConfig | None:
        return None if agent_id == "missing-child" else _agent_with_timestamps()

    async def get_knowledge_bases(self, _agent_id: str) -> list[str]:
        return []

    async def get_skills(self, _agent_id: str) -> list[str]:
        return []

    async def get_artifacts(self, _agent_id: str) -> list[str]:
        return []

    async def get_guardrails(self, _agent_id: str) -> list[str]:
        return []

    async def get_knowledge_bases_by_agent_ids(self, agent_ids: list[str]) -> dict[str, list[str]]:
        return {agent_id: [] for agent_id in agent_ids}

    async def get_skills_by_agent_ids(self, agent_ids: list[str]) -> dict[str, list[str]]:
        return {agent_id: [] for agent_id in agent_ids}

    async def get_artifacts_by_agent_ids(self, agent_ids: list[str]) -> dict[str, list[str]]:
        return {agent_id: [] for agent_id in agent_ids}

    async def get_guardrails_by_agent_ids(self, agent_ids: list[str]) -> dict[str, list[str]]:
        return {agent_id: [] for agent_id in agent_ids}


def _agent(metadata: dict | None = None) -> AgentConfig:
    return AgentConfig(id="child", name="Child", description="Child agent", metadata=metadata or {})


def _agent_with_timestamps(metadata: dict | None = None, *, label: str | None = None) -> AgentConfig:
    now = datetime(2026, 1, 1, 12, 0, 0)
    return AgentConfig(
        id="child",
        name="Child",
        label=label,
        description="Child agent",
        metadata=metadata or {},
        created_at=now,
        updated_at=now,
    )


class _FakeRegistry:
    async def invalidate_cache(self, _agent_id: str) -> None:
        return None


@pytest.mark.asyncio
async def test_post_commit_subagent_invalidation_ignores_unavailable_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable_registry():
        raise RuntimeError("agent registry unavailable")

    monkeypatch.setattr(subagents.tool_registry, "invalidate_tenant_state", lambda: None)
    monkeypatch.setattr(subagents, "get_agent_registry", unavailable_registry)

    await subagents._invalidate_subagent_runtime_caches("parent", "child")


@pytest.mark.asyncio
async def test_create_sub_agent_invalidates_parent_and_created_child_caches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invalidated_agent_ids: list[str] = []

    class RecordingRegistry:
        async def invalidate_cache(self, agent_id: str) -> None:
            invalidated_agent_ids.append(agent_id)

    async def fake_require_admin(_current_user):
        return None

    async def fake_create_sub_agent(**_kwargs):
        return _agent_with_timestamps({"require_approval": False})

    async def fake_get_database():
        return _FakeDB()

    async def fake_display_name_override(_agent_name: str):
        return None

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents.SubAgentService, "create_sub_agent", fake_create_sub_agent)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents, "get_agent_registry", lambda: RecordingRegistry())
    monkeypatch.setattr(subagents.tool_registry, "invalidate_tenant_state", lambda: None)
    monkeypatch.setattr(subagents, "get_agent_display_name_override", fake_display_name_override)

    result = await subagents.create_sub_agent(
        subagents.SubAgentCreateRequest(
            name="Child",
            description="Child agent",
            tool_ids=[],
            kb_ids=[],
            skill_ids=[],
            artifact_ids=[],
            guardrail_ids=[],
            parent_ids=["parent", "secondary-parent"],
        ),
        id="parent",
        current_user=SimpleNamespace(user_id="user"),
    )

    assert result.id == "child"
    # A user-created sub-agent has no code implementation, so it carries its own
    # tools and is eligible as a chat root.
    assert result.inherits_parent_tools is False
    assert invalidated_agent_ids == ["parent", "child", "secondary-parent"]


@pytest.mark.asyncio
async def test_create_sub_agent_forwards_empty_resource_selections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_kwargs: dict[str, object] = {}

    async def fake_require_admin(_current_user):
        return None

    async def fake_create_sub_agent(**kwargs):
        captured_kwargs.update(kwargs)
        return _agent_with_timestamps({"require_approval": False, "label": "Research Helper"}, label="Research Helper")

    async def fake_get_database():
        return _FakeDB()

    async def fake_display_name_override(_agent_name: str):
        return None

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents.SubAgentService, "create_sub_agent", fake_create_sub_agent)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(subagents.tool_registry, "invalidate_tenant_state", lambda: None)
    monkeypatch.setattr(subagents, "get_agent_display_name_override", fake_display_name_override)

    result = await subagents.create_sub_agent(
        subagents.SubAgentCreateRequest(
            name="Child",
            label="Research Helper",
            description="Child agent",
            enabled=False,
            prompt_chips=[],
            tool_ids=[],
            kb_ids=[],
            skill_ids=[],
            artifact_ids=[],
            guardrail_ids=[],
            parent_ids=["parent", "secondary-parent"],
        ),
        id="parent",
        current_user=SimpleNamespace(user_id="user"),
    )

    assert result.label == "Research Helper"
    assert result.enabled is False
    assert captured_kwargs["enabled"] is False
    assert captured_kwargs["label"] == "Research Helper"
    assert captured_kwargs["prompt_chips"] == []
    assert captured_kwargs["tool_ids"] == []
    assert captured_kwargs["kb_ids"] == []
    assert captured_kwargs["skill_ids"] == []
    assert captured_kwargs["artifact_ids"] == []
    assert captured_kwargs["parent_ids"] == ["parent", "secondary-parent"]


@pytest.mark.asyncio
async def test_sub_agent_delete_permission_allows_the_creator_without_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail_if_called(*_args, **_kwargs):
        raise AssertionError("creator delete must not require an admin lookup")

    monkeypatch.setattr(subagents, "is_tenant_admin_principal", fail_if_called)

    await subagents._require_sub_agent_delete_permission(
        SimpleNamespace(user_id="auth0|creator"),
        _agent_with_timestamps().model_copy(update={"created_by_user_id": "auth0|creator"}),
    )


@pytest.mark.asyncio
async def test_sub_agent_delete_permission_allows_tenant_admin_for_another_users_agent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def tenant_admin(*_args, **_kwargs):
        return True

    monkeypatch.setattr(subagents, "is_tenant_admin_principal", tenant_admin)

    await subagents._require_sub_agent_delete_permission(
        SimpleNamespace(user_id="auth0|admin"),
        _agent_with_timestamps().model_copy(update={"created_by_user_id": "auth0|creator"}),
    )


@pytest.mark.asyncio
async def test_sub_agent_delete_permission_rejects_non_owner_non_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def not_admin(*_args, **_kwargs):
        return False

    monkeypatch.setattr(subagents, "is_tenant_admin_principal", not_admin)

    with pytest.raises(HTTPException) as exc_info:
        await subagents._require_sub_agent_delete_permission(
            SimpleNamespace(user_id="auth0|other"),
            _agent_with_timestamps().model_copy(update={"created_by_user_id": "auth0|creator"}),
        )

    assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.asyncio
async def test_sub_agent_delete_permission_always_rejects_main_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail_if_called(*_args, **_kwargs):
        raise AssertionError("MainAgent must remain undeletable for every principal")

    monkeypatch.setattr(subagents, "is_tenant_admin_principal", fail_if_called)

    with pytest.raises(HTTPException) as exc_info:
        await subagents._require_sub_agent_delete_permission(
            SimpleNamespace(user_id="auth0|admin"),
            _agent_with_timestamps().model_copy(update={"name": "MainAgent"}),
        )

    assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.asyncio
async def test_list_sub_agents_skips_a_child_deleted_during_assignment_hydration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_active_child = _agent_with_timestamps().model_copy(update={"id": str(uuid.uuid4())})
    deleted_child = _agent_with_timestamps().model_copy(update={"id": str(uuid.uuid4())})
    last_active_child = _agent_with_timestamps().model_copy(update={"id": str(uuid.uuid4())})
    child_ids = [first_active_child.id, deleted_child.id, last_active_child.id]
    parent_id = str(uuid.uuid4())

    async def fake_require_permission(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return _agent_with_timestamps().model_copy(update={"id": parent_id})

    class BatchDatabase:
        async def get_knowledge_bases_by_agent_ids(self, agent_ids: list[str]) -> dict[str, list[str]]:
            return {agent_id: [] for agent_id in agent_ids}

        async def get_skills_by_agent_ids(self, agent_ids: list[str]) -> dict[str, list[str]]:
            return {agent_id: [] for agent_id in agent_ids}

        async def get_artifacts_by_agent_ids(self, agent_ids: list[str]) -> dict[str, list[str]]:
            return {agent_id: [] for agent_id in agent_ids}

        async def get_guardrails_by_agent_ids(self, agent_ids: list[str]) -> dict[str, list[str]]:
            return {agent_id: [] for agent_id in agent_ids}

    async def fake_get_database():
        return BatchDatabase()

    async def fake_relationships(**_kwargs):
        return [(first_active_child, True), (deleted_child, True), (last_active_child, False)]

    async def fake_tool_assignments(_db, agent_ids: list[str]):
        assert agent_ids == child_ids
        return {
            child.id: ActiveAgentToolAssignments(
                agent_id=child.id,
                agent_name=child.name,
                tool_fingerprints=(),
            )
            for child in (first_active_child, last_active_child)
        }

    async def fake_overrides():
        return {}

    async def fake_response(agent, *_args, **_kwargs):
        return agent.id

    monkeypatch.setattr(subagents, "_require_user_or_sub_agent_control_plane_admin", fake_require_permission)
    monkeypatch.setattr(subagents, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents.SubAgentService, "list_sub_agent_relationships", fake_relationships)
    monkeypatch.setattr(subagents, "get_active_agent_tool_assignments", fake_tool_assignments)
    monkeypatch.setattr(subagents, "get_agent_display_name_overrides", fake_overrides)
    monkeypatch.setattr(subagents, "_build_sub_agent_response", fake_response)

    result = await subagents.list_sub_agents(id=parent_id, current_user=SimpleNamespace(principal_type="user"))

    assert result == [first_active_child.id, last_active_child.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("child_count", [1, 8])
async def test_list_sub_agents_uses_constant_resource_query_count(
    monkeypatch: pytest.MonkeyPatch,
    child_count: int,
) -> None:
    children = [
        _agent_with_timestamps().model_copy(update={"id": str(uuid.uuid4()), "name": f"Child{index}"})
        for index in range(child_count)
    ]
    child_ids = [child.id for child in children]
    parent_id = str(uuid.uuid4())
    knowledge_base_ids_by_agent_id = {child_id: [str(uuid.uuid4())] for child_id in child_ids}
    skill_ids_by_agent_id = {child_id: [str(uuid.uuid4())] for child_id in child_ids}
    artifact_ids_by_agent_id = {child_id: [str(uuid.uuid4())] for child_id in child_ids}
    tool_ids_by_agent_id = {child_id: [str(uuid.uuid4())] for child_id in child_ids}
    query_calls: list[tuple[str, list[str]]] = []

    async def fake_require_permission(_current_user):
        return None

    async def fake_get_agent_by_id(_agent_id: str):
        return _agent_with_timestamps().model_copy(update={"id": parent_id})

    class BatchDatabase:
        async def get_knowledge_bases_by_agent_ids(self, agent_ids: list[str]) -> dict[str, list[str]]:
            query_calls.append(("knowledge_bases", agent_ids))
            return {agent_id: knowledge_base_ids_by_agent_id[agent_id] for agent_id in agent_ids}

        async def get_skills_by_agent_ids(self, agent_ids: list[str]) -> dict[str, list[str]]:
            query_calls.append(("skills", agent_ids))
            return {agent_id: skill_ids_by_agent_id[agent_id] for agent_id in agent_ids}

        async def get_artifacts_by_agent_ids(self, agent_ids: list[str]) -> dict[str, list[str]]:
            query_calls.append(("artifacts", agent_ids))
            return {agent_id: artifact_ids_by_agent_id[agent_id] for agent_id in agent_ids}

        async def get_guardrails_by_agent_ids(self, agent_ids: list[str]) -> dict[str, list[str]]:
            query_calls.append(("guardrails", agent_ids))
            return {agent_id: [] for agent_id in agent_ids}

    async def fake_get_database():
        return BatchDatabase()

    async def fake_relationships(**_kwargs):
        return [(child, index % 2 == 0) for index, child in enumerate(children)]

    async def fake_tool_assignments(_db, agent_ids):
        query_calls.append(("tools", agent_ids))
        return {
            child.id: ActiveAgentToolAssignments(
                agent_id=child.id,
                agent_name=child.name,
                tool_ids=tuple(tool_ids_by_agent_id[child.id]),
                tool_fingerprints=((f"Tool{index}", f"fingerprint-{index}"),),
            )
            for index, child in enumerate(children)
        }

    async def fake_overrides():
        return {}

    monkeypatch.setattr(subagents, "_require_user_or_sub_agent_control_plane_admin", fake_require_permission)
    monkeypatch.setattr(subagents, "get_agent_by_id", fake_get_agent_by_id)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents.SubAgentService, "list_sub_agent_relationships", fake_relationships)
    monkeypatch.setattr(subagents, "get_active_agent_tool_assignments", fake_tool_assignments)
    monkeypatch.setattr(subagents, "get_agent_display_name_overrides", fake_overrides)

    result = await subagents.list_sub_agents(id=parent_id, current_user=SimpleNamespace(principal_type="user"))

    assert [response.id for response in result] == child_ids
    assert [response.enabled for response in result] == [index % 2 == 0 for index in range(child_count)]
    assert [response.kb_ids for response in result] == [
        knowledge_base_ids_by_agent_id[child_id] for child_id in child_ids
    ]
    assert [response.skill_ids for response in result] == [skill_ids_by_agent_id[child_id] for child_id in child_ids]
    assert [response.artifact_ids for response in result] == [
        artifact_ids_by_agent_id[child_id] for child_id in child_ids
    ]
    assert [response.tool_ids for response in result] == [tool_ids_by_agent_id[child_id] for child_id in child_ids]
    assert query_calls == [
        ("knowledge_bases", child_ids),
        ("skills", child_ids),
        ("artifacts", child_ids),
        ("guardrails", child_ids),
        ("tools", child_ids),
    ]


@pytest.mark.asyncio
async def test_available_tools_only_exposes_parent_active_assignments(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_require_admin(_current_user):
        return None

    class ParentToolManager:
        def list_tools(self, *, format: str):
            assert format == "api"
            return [
                {"id": "tool-allowed", "name": "allowed", "role": "tool"},
                {"id": "tool-stale", "name": "stale", "role": "tool"},
                {"id": "child", "name": "nested", "role": "sub_agent"},
            ]

    async def fake_lookup(_parent_id: str, _subagent_id: str):
        return SimpleNamespace(tool_manager=ParentToolManager()), SimpleNamespace()

    async def fake_assignments(_db, agent_ids):
        assert agent_ids == ["parent", "child"]
        return {
            "parent": ActiveAgentToolAssignments(
                agent_id="parent",
                agent_name="Parent",
                tool_ids=("tool-allowed",),
                tool_fingerprints=(("allowed", "fp-allowed"),),
            ),
            "child": ActiveAgentToolAssignments(
                agent_id="child",
                agent_name="Child",
                tool_ids=("tool-allowed", "tool-stale"),
                tool_fingerprints=(("allowed", "fp-allowed"), ("stale", "fp-stale")),
            ),
        }

    async def fake_get_database():
        return SimpleNamespace()

    monkeypatch.setattr(subagents, "_require_user_or_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents, "_get_parent_and_runtime_sub_agent", fake_lookup)
    monkeypatch.setattr(subagents, "get_active_agent_tool_assignments", fake_assignments)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)

    response = await subagents.get_available_tools(
        id="parent",
        subagent_id="child",
        current_user=SimpleNamespace(),
    )

    assert response == {
        "tools": [{"id": "tool-allowed", "name": "allowed", "role": "tool", "is_assigned": True}],
        "total": 1,
        "assigned_count": 1,
        "scope": "parent_agent",
    }


@pytest.mark.asyncio
async def test_create_sub_agent_requires_route_parent_in_parent_set(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_require_admin(_current_user):
        return None

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.create_sub_agent(
            subagents.SubAgentCreateRequest(
                name="Child",
                description="Child agent",
                tool_ids=[],
                kb_ids=[],
                skill_ids=[],
                artifact_ids=[],
                guardrail_ids=[],
                parent_ids=["secondary-parent"],
            ),
            id="parent",
            current_user=SimpleNamespace(auth0_user_id="user"),
        )

    assert exc_info.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


@pytest.mark.asyncio
async def test_get_sub_agent_config_denies_disabled_relationship_to_non_admin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_require_related_sub_agent(_parent_id: str, _child_id: str, *, include_disabled: bool = False):
        if include_disabled:
            return _agent()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not assigned")

    async def fake_require_admin(_current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="admin required")

    async def fake_get_database():
        return _FakeDB()

    monkeypatch.setattr(subagents, "_require_related_sub_agent", fake_require_related_sub_agent)
    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.get_sub_agent_config(
            id="parent",
            subagent_id="child",
            current_user=SimpleNamespace(principal_type="user"),
        )

    assert exc_info.value.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.asyncio
async def test_get_sub_agent_config_preserves_404_for_missing_relationship(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    include_disabled_values: list[bool] = []

    async def fake_require_related_sub_agent(
        _parent_id: str, _child_id: str, *, include_disabled: bool = False, allow_unassigned: bool = False
    ):
        include_disabled_values.append(include_disabled)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not assigned")

    async def fake_require_admin(_current_user):
        return None

    async def fake_get_database():
        return _FakeDB()

    monkeypatch.setattr(subagents, "_require_related_sub_agent", fake_require_related_sub_agent)
    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.get_sub_agent_config(
            id="parent",
            subagent_id="missing-child",
            current_user=SimpleNamespace(principal_type="user"),
        )

    assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
    assert include_disabled_values == [False, True, False]


@pytest.mark.asyncio
@pytest.mark.parametrize("parentless", [False, True])
async def test_get_sub_agent_config_allows_admin_to_read_disabled_relationship(
    monkeypatch: pytest.MonkeyPatch,
    parentless: bool,
) -> None:
    include_disabled_values: list[bool] = []

    async def fake_require_related_sub_agent(
        _parent_id: str, _child_id: str, *, include_disabled: bool = False, allow_unassigned: bool = False
    ):
        include_disabled_values.append(include_disabled)
        if allow_unassigned or (include_disabled and not parentless):
            return _agent()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not assigned")

    async def fake_require_admin(_current_user):
        return None

    async def fake_get_database():
        return _FakeDB()

    async def fake_list_sub_agents(_parent_id: str):
        return []

    async def fake_list_parent_agent_ids(_child_id: str):
        return [] if parentless else ["parent", "secondary-parent"]

    monkeypatch.setattr(subagents, "_require_related_sub_agent", fake_require_related_sub_agent)
    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents.SubAgentService, "list_sub_agents", fake_list_sub_agents)
    monkeypatch.setattr(subagents.SubAgentService, "list_parent_agent_ids", fake_list_parent_agent_ids)

    result = await subagents.get_sub_agent_config(
        id="parent",
        subagent_id="child",
        current_user=SimpleNamespace(principal_type="user"),
    )

    assert include_disabled_values == ([False, True, False] if parentless else [False, True])
    assert result.name == "Child"
    assert result.parent_ids == ([] if parentless else ["parent", "secondary-parent"])


@pytest.mark.asyncio
async def test_get_sub_agent_config_denies_unrelated_admin_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    include_disabled_values: list[bool] = []

    async def fake_require_related_sub_agent(
        _parent_id: str, _child_id: str, *, include_disabled: bool = False, allow_unassigned: bool = False
    ):
        include_disabled_values.append(include_disabled)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not assigned")

    async def fake_require_admin(_current_user):
        return None

    monkeypatch.setattr(subagents, "_require_related_sub_agent", fake_require_related_sub_agent)
    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.get_sub_agent_config(
            id="parent",
            subagent_id="child",
            current_user=SimpleNamespace(principal_type="user"),
        )

    assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
    assert include_disabled_values == [False, True, False]


@pytest.mark.asyncio
async def test_get_sub_agent_config_exposes_dispatch_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_require_related_sub_agent(_parent_id: str, _child_id: str, *, include_disabled: bool = False):
        return _agent({"require_approval": True})

    async def fake_get_database():
        return _FakeDB()

    async def fake_list_sub_agents(_parent_id: str):
        return []

    async def fake_list_parent_agent_ids(_child_id: str):
        return ["parent"]

    monkeypatch.setattr(subagents, "_require_related_sub_agent", fake_require_related_sub_agent)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents.SubAgentService, "list_sub_agents", fake_list_sub_agents)
    monkeypatch.setattr(subagents.SubAgentService, "list_parent_agent_ids", fake_list_parent_agent_ids)

    result = await subagents.get_sub_agent_config(
        id="parent",
        subagent_id="child",
        current_user=SimpleNamespace(principal_type="user"),
    )

    assert result.require_approval is True


@pytest.mark.asyncio
@pytest.mark.parametrize("relationship_enabled", [True, False, None], ids=["enabled", "disabled", "parentless"])
async def test_update_sub_agent_response_uses_relationship_enabled_state(
    monkeypatch: pytest.MonkeyPatch,
    relationship_enabled: bool | None,
) -> None:
    captured_kwargs: dict = {}
    tool_id, knowledge_base_id, skill_id, artifact_id = (str(uuid.uuid4()) for _ in range(4))

    async def fake_require_admin(_current_user):
        return None

    async def fake_update_sub_agent(**kwargs):
        captured_kwargs.update(kwargs)
        return _agent_with_timestamps({"require_approval": True}).model_copy(
            update={"description": kwargs["updates"]["description"]}
        )

    async def fake_relationship_enabled(_parent_id: str, _child_id: str):
        return relationship_enabled

    async def fake_list_parent_agent_ids(_child_id: str):
        return [] if relationship_enabled is None else ["parent"]

    async def fake_get_database():
        return _FakeDB()

    async def fake_display_name_override(_agent_name: str):
        return None

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents.SubAgentService, "update_sub_agent", fake_update_sub_agent)
    monkeypatch.setattr(subagents.SubAgentService, "get_relationship_enabled", fake_relationship_enabled)
    monkeypatch.setattr(subagents.SubAgentService, "list_parent_agent_ids", fake_list_parent_agent_ids)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(subagents.tool_registry, "invalidate_tenant_state", lambda: None)
    monkeypatch.setattr(subagents, "get_agent_display_name_override", fake_display_name_override)

    result = await subagents.update_sub_agent(
        subagents.SubAgentUpdateRequest(
            label="",
            description="Updated",
            require_approval=True,
            tool_ids=[tool_id],
            kb_ids=[knowledge_base_id],
            skill_ids=[skill_id],
            artifact_ids=[artifact_id],
            tool_approval_overrides={tool_id: True},
        ),
        id="parent",
        subagent_id="child",
        current_user=SimpleNamespace(),
    )

    assert result.id == "child"
    assert result.description == "Updated"
    assert result.enabled is (relationship_enabled is True)
    assert captured_kwargs["allow_unassigned"] is True
    assert result.require_approval is True
    assert captured_kwargs["updates"] == {
        "label": "",
        "description": "Updated",
        "require_approval": True,
        "tool_ids": [tool_id],
        "kb_ids": [knowledge_base_id],
        "skill_ids": [skill_id],
        "artifact_ids": [artifact_id],
        "tool_approval_overrides": {tool_id: True},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_update_sub_agent_enabled_toggles_relationship(
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
) -> None:
    set_calls: list[tuple[str, str, bool]] = []

    async def fake_require_admin(_current_user):
        return None

    async def fake_require_related_sub_agent(_parent_id: str, _child_id: str, *, include_disabled: bool = False):
        assert include_disabled is True
        return _agent_with_timestamps()

    async def fake_set_relationship_enabled(parent_id: str, child_id: str, requested_enabled: bool):
        set_calls.append((parent_id, child_id, requested_enabled))
        return True

    async def fake_get_database():
        return _FakeDB()

    async def fake_display_name_override(_agent_name: str):
        return None

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents, "_require_related_sub_agent", fake_require_related_sub_agent)
    monkeypatch.setattr(subagents.SubAgentService, "set_relationship_enabled", fake_set_relationship_enabled)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(subagents.tool_registry, "invalidate_tenant_state", lambda: None)
    monkeypatch.setattr(subagents, "get_agent_display_name_override", fake_display_name_override)

    result = await subagents.update_sub_agent_enabled(
        subagents.SubAgentAvailabilityUpdate(enabled=enabled),
        id="parent",
        subagent_id="child",
        current_user=SimpleNamespace(),
    )

    assert result.enabled is enabled
    assert set_calls == [("parent", "child", enabled)]


@pytest.mark.asyncio
async def test_update_sub_agent_enabled_returns_404_for_missing_relationship(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_require_admin(_current_user):
        return None

    set_calls: list[tuple[str, str, bool]] = []

    async def fake_require_related_sub_agent(_parent_id: str, _child_id: str, *, include_disabled: bool = False):
        assert include_disabled is True
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not assigned")

    async def fake_set_relationship_enabled(parent_id: str, child_id: str, requested_enabled: bool):
        set_calls.append((parent_id, child_id, requested_enabled))
        return True

    async def fake_get_database():
        return _FakeDB()

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents, "_require_related_sub_agent", fake_require_related_sub_agent)
    monkeypatch.setattr(subagents.SubAgentService, "set_relationship_enabled", fake_set_relationship_enabled)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.update_sub_agent_enabled(
            subagents.SubAgentAvailabilityUpdate(enabled=False),
            id="parent",
            subagent_id="child",
            current_user=SimpleNamespace(),
        )

    assert exc_info.value.status_code == status.HTTP_404_NOT_FOUND
    assert set_calls == []


@pytest.mark.asyncio
async def test_update_sub_agent_enabled_returns_409_for_cycle_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_require_admin(_current_user):
        return None

    async def fake_require_related_sub_agent(_parent_id: str, _child_id: str, *, include_disabled: bool = False):
        assert include_disabled is True
        return _agent_with_timestamps()

    async def fake_set_relationship_enabled(_parent_id: str, _child_id: str, _requested_enabled: bool):
        raise ValueError("cycle detected")

    async def fake_get_database():
        return _FakeDB()

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents, "_require_related_sub_agent", fake_require_related_sub_agent)
    monkeypatch.setattr(subagents.SubAgentService, "set_relationship_enabled", fake_set_relationship_enabled)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.update_sub_agent_enabled(
            subagents.SubAgentAvailabilityUpdate(enabled=True),
            id="parent",
            subagent_id="child",
            current_user=SimpleNamespace(),
        )

    assert exc_info.value.status_code == status.HTTP_409_CONFLICT


@pytest.mark.asyncio
async def test_assign_tool_to_subagent_always_activates_assignment_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool_id = "11111111-1111-1111-1111-111111111111"
    runtime_tool = SimpleNamespace(id=tool_id, name="parent_tool", role=ExecutionType.TOOL)
    assigned_rows: list[tuple[str, str]] = []
    metadata_updates: list[dict] = []

    class ParentToolManager:
        @staticmethod
        def get_tool_by_id(_tool_id: str):
            return runtime_tool

    class ChildToolManager:
        @staticmethod
        def has_tool_id(_tool_id: str) -> bool:
            return False

    class ChildAgent:
        tool_manager = ChildToolManager()

        @staticmethod
        def register_tool(_tool):
            return None

    class FakeDB:
        async def get_agent(self, _agent_id: str):
            return SimpleNamespace(metadata={"tool_assignments": ["parent_tool"]})

        async def update_agent(self, _agent_id: str, update: dict) -> bool:
            metadata_updates.append(update)
            return True

        async def assign_tool_to_agent(self, agent_id: str, tool_name: str) -> bool:
            assigned_rows.append((agent_id, tool_name))
            return True

    async def fake_require_admin(_current_user):
        return None

    async def fake_get_database():
        return FakeDB()

    async def fake_get_parent_and_sub_agent(_parent_id: str, _subagent_id: str):
        return SimpleNamespace(tool_manager=ParentToolManager()), ChildAgent()

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents, "_get_parent_and_runtime_sub_agent", fake_get_parent_and_sub_agent)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(subagents.tool_registry, "invalidate_tenant_state", lambda: None)

    await subagents.assign_tool_to_subagent(
        subagents.ToolAssignmentRequest(tool_identifier=tool_id),
        id="parent",
        subagent_id="child",
        current_user=SimpleNamespace(),
    )

    assert assigned_rows == [("child", "11111111-1111-1111-1111-111111111111")]
    assert metadata_updates == []


@pytest.mark.asyncio
async def test_remove_tool_from_subagent_always_deactivates_assignment_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool_id = "11111111-1111-1111-1111-111111111111"
    runtime_tool = SimpleNamespace(id=tool_id, name="parent_tool", role=ExecutionType.TOOL)
    unassigned_rows: list[tuple[str, str]] = []
    metadata_updates: list[dict] = []

    class ChildToolManager:
        @staticmethod
        def get_tool_by_id(_tool_id: str):
            return runtime_tool

        @staticmethod
        def remove_tool(_tool_name: str) -> bool:
            return True

    class ChildAgent:
        tool_manager = ChildToolManager()

    class FakeDB:
        async def get_agent(self, _agent_id: str):
            return SimpleNamespace(metadata={"tool_assignments": []})

        async def update_agent(self, _agent_id: str, update: dict) -> bool:
            metadata_updates.append(update)
            return True

        async def unassign_tool_from_agent(self, agent_id: str, tool_name: str) -> bool:
            unassigned_rows.append((agent_id, tool_name))
            return True

    async def fake_require_admin(_current_user):
        return None

    async def fake_get_database():
        return FakeDB()

    async def fake_get_parent_and_sub_agent(_parent_id: str, _subagent_id: str):
        return SimpleNamespace(), ChildAgent()

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", fake_require_admin)
    monkeypatch.setattr(subagents, "_get_parent_and_runtime_sub_agent", fake_get_parent_and_sub_agent)
    monkeypatch.setattr(subagents, "get_database", fake_get_database)
    monkeypatch.setattr(subagents, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(subagents.tool_registry, "invalidate_tenant_state", lambda: None)

    await subagents.remove_tool_from_subagent(
        id="parent",
        subagent_id="child",
        tool_identifier=tool_id,
        current_user=SimpleNamespace(),
    )

    assert unassigned_rows == [("child", "11111111-1111-1111-1111-111111111111")]
    assert metadata_updates == []
