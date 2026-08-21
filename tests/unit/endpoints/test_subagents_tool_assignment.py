from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

from fastapi import HTTPException, status
from pydantic import ValidationError
import pytest

from app.endpoints import subagents
from framework.models.enums import ExecutionType
from framework.services.subagent_service import InvalidToolAssignmentsError

_CREATE_ASSIGNMENTS = {
    "tool_ids": [],
    "kb_ids": [],
    "skill_ids": [],
    "artifact_ids": [],
    "guardrail_ids": [],
}


@pytest.mark.parametrize("field_name", _CREATE_ASSIGNMENTS)
def test_create_request_requires_an_explicit_resource_snapshot(field_name: str) -> None:
    assignments = {key: value for key, value in _CREATE_ASSIGNMENTS.items() if key != field_name}

    with pytest.raises(ValidationError, match=field_name):
        subagents.SubAgentCreateRequest(
            name="Research helper",
            description="Researches an account",
            **assignments,
        )


@pytest.mark.parametrize("field_name", ["prompt_block_ids", "system_prompt", "custom_instructions"])
def test_sub_agent_mutation_requests_reject_unknown_prompt_authority_fields(field_name: str) -> None:
    with pytest.raises(ValidationError, match=field_name):
        subagents.SubAgentCreateRequest(
            name="Research helper",
            description="Researches an account",
            **_CREATE_ASSIGNMENTS,
            **{field_name: ["stale-field"] if field_name == "prompt_block_ids" else "legacy prompt"},
        )

    with pytest.raises(ValidationError, match=field_name):
        subagents.SubAgentUpdateRequest(
            **{field_name: ["stale-field"] if field_name == "prompt_block_ids" else "legacy prompt"}
        )


@pytest.mark.parametrize(
    ("request_model", "kwargs"),
    [
        (
            subagents.SubAgentCreateRequest,
            {
                "name": " Research helper",
                "description": "Researches an account",
            },
        ),
        (subagents.SubAgentUpdateRequest, {"name": "Research helper "}),
    ],
)
def test_sub_agent_mutation_requests_reject_noncanonical_names(request_model, kwargs) -> None:
    with pytest.raises(ValidationError, match="leading or trailing whitespace"):
        request_model(**kwargs)


def test_tool_assignment_request_rejects_noncanonical_identifier() -> None:
    with pytest.raises(ValidationError, match="leading or trailing whitespace"):
        subagents.ToolAssignmentRequest(tool_identifier=" tool-id")


def test_subagent_llm_mutations_reject_top_p_without_declared_support() -> None:
    with pytest.raises(ValidationError, match="does not support Top P overrides"):
        subagents.SubAgentCreateRequest(
            name="Research helper",
            description="Researches an account",
            llm_config={"model": "openai/gpt-5.5", "top_p": 0.8},
            **_CREATE_ASSIGNMENTS,
        )

    with pytest.raises(ValidationError, match="does not support Top P overrides"):
        subagents.SubAgentUpdateRequest(llm_config={"model": "openai/gpt-5.5", "top_p": 0.8})

    with pytest.raises(ValidationError, match="does not support Top P overrides"):
        subagents.SubAgentCreateRequest(
            name="Research helper",
            description="Researches an account",
            llm_config={"top_p": 0.8},
            **_CREATE_ASSIGNMENTS,
        )


def test_create_request_accepts_create_only_prompt_composition() -> None:
    request = subagents.SubAgentCreateRequest(
        name="Research helper",
        description="Researches an account",
        **_CREATE_ASSIGNMENTS,
        block_ids=["communication", "custom_block"],
        block_mutations=[
            {
                "action": "create",
                "block_id": "custom_block",
                "block_type": "static",
                "body": "Custom body",
                "description": "Custom",
                "message": "system",
                "mode": "cached",
                "scope": "conversation",
                "tags": [],
            }
        ],
    )
    assert request.block_ids == ["communication", "custom_block"]
    assert request.block_mutations is not None
    assert request.block_mutations[0].action == "create"


def test_create_request_rejects_update_prompt_mutation() -> None:
    # update/reset reference agent-scoped blocks that cannot exist yet; the
    # create-only mutation type rejects them at the boundary.
    with pytest.raises(ValidationError):
        subagents.SubAgentCreateRequest(
            name="Research helper",
            description="Researches an account",
            **_CREATE_ASSIGNMENTS,
            block_ids=["communication"],
            block_mutations=[{"action": "update", "block_id": "communication", "expected_revision": 1, "body": "x"}],
        )


def test_create_request_rejects_block_mutations_without_block_ids() -> None:
    with pytest.raises(ValidationError, match="block_mutations require block_ids"):
        subagents.SubAgentCreateRequest(
            name="Research helper",
            description="Researches an account",
            **_CREATE_ASSIGNMENTS,
            block_mutations=[
                {
                    "action": "create",
                    "block_id": "custom_block",
                    "block_type": "static",
                    "body": "Custom body",
                    "description": "Custom",
                    "message": "system",
                    "mode": "cached",
                    "scope": "conversation",
                    "tags": [],
                }
            ],
        )


def test_create_request_rejects_unselected_created_block() -> None:
    with pytest.raises(ValidationError, match="must be selected"):
        subagents.SubAgentCreateRequest(
            name="Research helper",
            description="Researches an account",
            **_CREATE_ASSIGNMENTS,
            block_ids=["communication"],
            block_mutations=[
                {
                    "action": "create",
                    "block_id": "custom_block",
                    "block_type": "static",
                    "body": "Custom body",
                    "description": "Custom",
                    "message": "system",
                    "mode": "cached",
                    "scope": "conversation",
                    "tags": [],
                }
            ],
        )


def test_create_request_rejects_duplicate_block_mutations() -> None:
    with pytest.raises(ValidationError, match="duplicate block ids"):
        subagents.SubAgentCreateRequest(
            name="Research helper",
            description="Researches an account",
            **_CREATE_ASSIGNMENTS,
            block_ids=["custom_block"],
            block_mutations=[
                {
                    "action": "create",
                    "block_id": "custom_block",
                    "block_type": "static",
                    "body": "Body one",
                    "description": "Custom",
                    "message": "system",
                    "mode": "cached",
                    "scope": "conversation",
                    "tags": [],
                },
                {
                    "action": "create",
                    "block_id": "custom_block",
                    "block_type": "static",
                    "body": "Body two",
                    "description": "Custom",
                    "message": "system",
                    "mode": "cached",
                    "scope": "conversation",
                    "tags": [],
                },
            ],
        )


@pytest.mark.parametrize("request_model", [subagents.SubAgentCreateRequest, subagents.SubAgentUpdateRequest])
def test_sub_agent_mutation_requests_reject_coerced_reflection_flag(request_model) -> None:
    kwargs = {"enable_reflection": "true"}
    if request_model is subagents.SubAgentCreateRequest:
        kwargs.update(_CREATE_ASSIGNMENTS, name="Research helper", description="Researches an account")

    with pytest.raises(ValidationError, match="enable_reflection"):
        request_model(**kwargs)


@pytest.mark.parametrize("request_model", [subagents.SubAgentCreateRequest, subagents.SubAgentUpdateRequest])
def test_sub_agent_mutation_requests_reject_duplicate_resource_assignments(request_model) -> None:
    resource_id = str(uuid.uuid4())
    kwargs = {"kb_ids": [resource_id, resource_id]}
    if request_model is subagents.SubAgentCreateRequest:
        kwargs = {
            **_CREATE_ASSIGNMENTS,
            "name": "Research helper",
            "description": "Researches an account",
            **kwargs,
        }

    with pytest.raises(ValidationError, match="contains duplicate value"):
        request_model(**kwargs)


@pytest.mark.parametrize("request_model", [subagents.SubAgentCreateRequest, subagents.SubAgentUpdateRequest])
@pytest.mark.parametrize("field", ["tool_ids", "kb_ids", "skill_ids", "artifact_ids", "parent_ids"])
def test_sub_agent_mutation_requests_reject_null_assignment_lists(request_model, field: str) -> None:
    kwargs = {field: None}
    if request_model is subagents.SubAgentCreateRequest:
        kwargs = {
            **_CREATE_ASSIGNMENTS,
            "name": "Research helper",
            "description": "Researches an account",
            **kwargs,
        }

    with pytest.raises(ValidationError, match=field):
        request_model(**kwargs)


def test_sub_agent_assignment_openapi_does_not_advertise_null() -> None:
    for request_model in (subagents.SubAgentCreateRequest, subagents.SubAgentUpdateRequest):
        properties = request_model.model_json_schema()["properties"]
        for field_name in ("tool_ids", "kb_ids", "skill_ids", "artifact_ids", "parent_ids"):
            assert properties[field_name]["type"] == "array"
        assert properties["tool_approval_overrides"]["type"] == "object"

    assert set(subagents.SubAgentCreateRequest.model_json_schema()["required"]) == {
        "name",
        "description",
        *_CREATE_ASSIGNMENTS,
    }


@pytest.mark.parametrize(
    "field_name",
    [
        "name",
        "label",
        "description",
        "llm_config",
        "icon",
        "icon_type",
        "icon_color",
        "animation_type",
        "enable_reflection",
        "max_reflection_attempts",
        "require_approval",
        "voice",
        "style",
        "verbosity",
        "tool_approval_overrides",
    ],
)
def test_sub_agent_update_rejects_ambiguous_null_fields(field_name: str) -> None:
    with pytest.raises(ValidationError, match="cannot be null"):
        subagents.SubAgentUpdateRequest(**{field_name: None})


def test_sub_agent_update_accepts_null_reflection_model_as_inherit() -> None:
    # reflection_model is exempt from the ambiguous-null guard: null is a real
    # value that switches the agent to inherit the tenant/global judge.
    request = subagents.SubAgentUpdateRequest(reflection_model=None)
    assert request.reflection_model is None
    assert "reflection_model" in request.model_fields_set


def test_sub_agent_update_accepts_null_reflection_criteria_as_clear() -> None:
    # reflection_criteria is exempt from the ambiguous-null guard: null is a real
    # value that clears the rubric addendum. Empty string clears it too.
    request = subagents.SubAgentUpdateRequest(reflection_criteria=None)
    assert request.reflection_criteria is None
    assert "reflection_criteria" in request.model_fields_set

    empty = subagents.SubAgentUpdateRequest(reflection_criteria="")
    assert empty.reflection_criteria == ""
    assert "reflection_criteria" in empty.model_fields_set


def test_sub_agent_update_openapi_advertises_null_only_for_reset_fields() -> None:
    properties = subagents.SubAgentUpdateRequest.model_json_schema()["properties"]

    # prompt_chips (null = clear override) and reflection_model (null = inherit)
    # are the only update fields that legitimately advertise a null value.
    assert {variant.get("type") for variant in properties["prompt_chips"]["anyOf"]} == {"array", "null"}
    assert "null" in {variant.get("type") for variant in properties["reflection_model"]["anyOf"]}
    for field_name in ("name", "label", "description", "llm_config", "enable_reflection", "require_approval"):
        assert "anyOf" not in properties[field_name]


@pytest.mark.parametrize("request_model", [subagents.SubAgentCreateRequest, subagents.SubAgentUpdateRequest])
def test_sub_agent_mutation_requests_require_at_least_one_parent(request_model) -> None:
    kwargs = {"parent_ids": []}
    if request_model is subagents.SubAgentCreateRequest:
        kwargs.update(name="Research helper", description="Researches an account")

    with pytest.raises(ValidationError, match="at least one parent"):
        request_model(**kwargs)


@pytest.mark.parametrize("request_model", [subagents.SubAgentCreateRequest, subagents.SubAgentUpdateRequest])
def test_sub_agent_mutation_requests_reject_noncanonical_resource_uuids(request_model) -> None:
    kwargs = {"kb_ids": ["123E4567-E89B-12D3-A456-426614174000"]}
    if request_model is subagents.SubAgentCreateRequest:
        kwargs.update(name="Research helper", description="Researches an account")

    with pytest.raises(ValidationError, match="canonical UUIDs"):
        request_model(**kwargs)


@pytest.mark.asyncio
async def test_list_sub_agents_does_not_invent_empty_kb_assignments(monkeypatch: pytest.MonkeyPatch) -> None:
    async def noop_check(_current_user):
        return None

    async def noop_parent_lookup(_parent_id: str):
        return SimpleNamespace()

    async def fail_kb_lookup(_agent_ids: list[str]):
        raise ConnectionError("knowledge base assignments unavailable")

    async def empty_assignments(agent_ids: list[str]):
        return {agent_id: [] for agent_id in agent_ids}

    async def fake_database():
        return SimpleNamespace(
            get_knowledge_bases_by_agent_ids=fail_kb_lookup,
            get_skills_by_agent_ids=empty_assignments,
            get_artifacts_by_agent_ids=empty_assignments,
            get_guardrails_by_agent_ids=empty_assignments,
        )

    async def fake_relationships(**_kwargs):
        return [(SimpleNamespace(id=str(uuid.uuid4())), True)]

    async def fake_tool_assignments(_db, _agent_ids):
        return {}

    monkeypatch.setattr(subagents, "_require_user_or_sub_agent_control_plane_admin", noop_check)
    monkeypatch.setattr(subagents, "get_agent_by_id", noop_parent_lookup)
    monkeypatch.setattr(subagents, "get_database", fake_database)
    monkeypatch.setattr(subagents, "get_active_agent_tool_assignments", fake_tool_assignments)
    monkeypatch.setattr(subagents.SubAgentService, "list_sub_agent_relationships", fake_relationships)

    with pytest.raises(ConnectionError, match="knowledge base assignments unavailable"):
        await subagents.list_sub_agents(id=str(uuid.uuid4()), current_user=SimpleNamespace())


@pytest.mark.asyncio
async def test_assign_tool_to_subagent_rejects_sub_agent_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    async def noop_admin_check(_current_user):
        return None

    class ParentToolManager:
        def get_tool_by_id(self, _tool_id: str):
            return SimpleNamespace(id=str(uuid.uuid4()), name="NestedSubAgent", role=ExecutionType.SUB_AGENT)

    class SubAgentToolManager:
        def has_tool_id(self, _tool_id: str) -> bool:
            raise AssertionError("sub-agent entries must be rejected before assignment checks")

    fake_parent = SimpleNamespace(tool_manager=ParentToolManager())
    fake_sub_agent = SimpleNamespace(tool_manager=SubAgentToolManager())

    async def fake_lookup(_parent_id: str, _subagent_id: str):
        return fake_parent, fake_sub_agent

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", noop_admin_check)
    monkeypatch.setattr(subagents, "_get_parent_and_runtime_sub_agent", fake_lookup)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.assign_tool_to_subagent(
            subagents.ToolAssignmentRequest(tool_identifier=str(uuid.uuid4())),
            id=str(uuid.uuid4()),
            subagent_id=str(uuid.uuid4()),
            current_user=SimpleNamespace(),
        )

    assert exc_info.value.status_code == status.HTTP_400_BAD_REQUEST
    assert exc_info.value.detail == "Only tools can be assigned through this endpoint"


@pytest.mark.asyncio
async def test_create_subagent_returns_422_for_unknown_tool_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    async def noop_admin_check(_current_user):
        return None

    async def reject_unknown_tools(**_kwargs):
        raise InvalidToolAssignmentsError("Tool ids not found or inactive: missing-id")

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", noop_admin_check)
    monkeypatch.setattr(subagents.SubAgentService, "create_sub_agent", reject_unknown_tools)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.create_sub_agent(
            subagents.SubAgentCreateRequest(
                name="Catalog Exactness Probe",
                description="Rejects unknown tool names before persistence.",
                tool_ids=[str(uuid.uuid4())],
                kb_ids=[],
                skill_ids=[],
                artifact_ids=[],
                guardrail_ids=[],
            ),
            id=str(uuid.uuid4()),
            current_user=SimpleNamespace(user_id="auth0|assignment-probe"),
        )

    assert exc_info.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert exc_info.value.detail == "Tool ids not found or inactive: missing-id"


@pytest.mark.asyncio
async def test_update_subagent_returns_422_for_unknown_tool_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    async def noop_admin_check(_current_user):
        return None

    async def reject_unknown_tools(**_kwargs):
        raise InvalidToolAssignmentsError("Tool ids not found or inactive: missing-id")

    async def fake_parent_ids(_subagent_id: str):
        return ["parent"]

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", noop_admin_check)
    monkeypatch.setattr(subagents.SubAgentService, "update_sub_agent", reject_unknown_tools)
    monkeypatch.setattr(subagents.SubAgentService, "list_parent_agent_ids", fake_parent_ids)

    with pytest.raises(HTTPException) as exc_info:
        await subagents.update_sub_agent(
            subagents.SubAgentUpdateRequest(tool_ids=[str(uuid.uuid4())]),
            id=str(uuid.uuid4()),
            subagent_id=str(uuid.uuid4()),
            current_user=SimpleNamespace(),
        )

    assert exc_info.value.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
    assert exc_info.value.detail == "Tool ids not found or inactive: missing-id"


@pytest.mark.asyncio
async def test_update_subagent_rejects_partial_update_against_unsupported_persisted_top_p(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeDatabase:
        async def get_agent(self, _agent_id: str):
            return SimpleNamespace(
                id="subagent",
                name="Legacy Top P agent",
                is_system_agent=False,
                metadata={},
                llm_config={"model": "openai/gpt-5.4", "top_p": 0.8},
            )

    async def noop_admin_check(_current_user):
        return None

    async def fake_parent_ids(_subagent_id: str):
        return ["parent"]

    monkeypatch.setattr(subagents, "_require_sub_agent_control_plane_admin", noop_admin_check)
    monkeypatch.setattr(subagents.SubAgentService, "list_parent_agent_ids", fake_parent_ids)

    async def fake_get_database():
        return FakeDatabase()

    monkeypatch.setattr("framework.services.subagent_service.get_database", fake_get_database)
    monkeypatch.setattr(subagents.SubAgentService, "relationship_exists", AsyncMock(return_value=True))

    with pytest.raises(HTTPException) as exc_info:
        await subagents.update_sub_agent(
            subagents.SubAgentUpdateRequest(llm_config={"temperature": 0.7}),
            id="parent",
            subagent_id="subagent",
            current_user=SimpleNamespace(),
        )

    assert exc_info.value.status_code == status.HTTP_409_CONFLICT
    assert "does not support Top P overrides" in exc_info.value.detail
