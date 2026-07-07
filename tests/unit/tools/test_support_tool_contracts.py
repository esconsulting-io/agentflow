from types import SimpleNamespace

import pytest

from framework.exceptions import ToolError, ToolValidationError
from tools.internal import cached_result, load_skill, plan_update, planning, reflection
from tools.research.account_research import (
    _contracts,
    account_health,
    account_recommendations,
    account_summary,
    churn_likelihood,
)
from tools.research.account_research.sources import opencorporates

pytestmark = [pytest.mark.unit]


def _schema_for(tool_func):
    return tool_func.get().input_schema_openai


def _schema_branch(schema: dict, field_name: str, schema_type: str) -> dict:
    field = schema["properties"][field_name]
    if field.get("type") == schema_type:
        return field
    for branch in field.get("anyOf", []):
        if isinstance(branch, dict) and branch.get("type") == schema_type:
            return branch
    raise AssertionError(f"No {schema_type} branch for {field_name}: {field}")


def test_internal_support_tool_schemas_are_bounded_and_explicit() -> None:
    cached_schema = _schema_for(cached_result.get_cached_result)
    assert set(cached_schema["properties"]) == {"cache_id"}
    assert cached_schema["properties"]["cache_id"]["maxLength"] == cached_result.MAX_CACHE_LOOKUP_ID_CHARS
    assert cached_schema["properties"]["cache_id"]["pattern"] == cached_result.CACHE_LOOKUP_ID_PATTERN

    with pytest.raises(ToolValidationError, match="Unknown parameter 'offset'"):
        cached_result.get_cached_result.get()._parse_and_validate_input({"cache_id": "cr_123456abcdef", "offset": 10})

    skill_schema = _schema_for(load_skill.load_skill)
    assert skill_schema["properties"]["skill_name"]["maxLength"] == load_skill.MAX_SKILL_NAME_CHARS
    assert skill_schema["properties"]["skill_name"]["pattern"] == load_skill.SKILL_NAME_PATTERN
    assert skill_schema["properties"]["action"]["enum"] == ["read", "list", "search"]
    assert _schema_branch(skill_schema, "file_path", "string")["maxLength"] == load_skill.MAX_SKILL_FILE_PATH_CHARS
    assert _schema_branch(skill_schema, "query", "string")["maxLength"] == load_skill.MAX_SKILL_SEARCH_QUERY_CHARS

    plan_schema = _schema_for(plan_update.update_plan)
    assert plan_schema["properties"]["plan_uuid"]["maxLength"] == plan_update.MAX_PLAN_UUID_CHARS
    assert plan_schema["properties"]["plan_uuid"]["pattern"] == plan_update.PLAN_UUID_PATTERN
    assert plan_schema["properties"]["updates"]["maxItems"] == plan_update.MAX_PLAN_UPDATES
    update_item_schema = plan_schema["properties"]["updates"]["items"]
    assert update_item_schema["additionalProperties"] is False
    step_schema = update_item_schema["properties"]
    assert step_schema["step_id"]["anyOf"][0]["pattern"] == plan_update.PLAN_STEP_ID_PATTERN
    assert step_schema["step_content"]["anyOf"][0]["maxLength"] == plan_update.MAX_PLAN_STEP_CONTENT_CHARS

    planning_schema = _schema_for(planning.planning)
    assert planning_schema["properties"]["query"]["maxLength"] == planning.MAX_PLANNING_QUERY_CHARS

    reflection_schema = _schema_for(reflection.reflection)
    assert reflection_schema["properties"]["response"]["maxLength"] == reflection.MAX_REFLECTION_RESPONSE_CHARS
    # original_query is a union: a bounded text string or a bounded content-part list.
    query_text_branch = _schema_branch(reflection_schema, "original_query", "string")
    query_list_branch = _schema_branch(reflection_schema, "original_query", "array")
    assert query_text_branch["maxLength"] == reflection.MAX_REFLECTION_QUERY_CHARS
    assert query_list_branch["maxItems"] == reflection.MAX_REFLECTION_QUERY_PARTS


def test_account_research_tool_schemas_share_account_id_contract() -> None:
    for tool_func in (
        account_health.get_account_health,
        account_recommendations.generate_account_recommendations,
        account_summary.account_summary,
        churn_likelihood.get_churn_likelihood,
    ):
        account_schema = _schema_for(tool_func)["properties"]["account_id"]
        assert account_schema["maxLength"] == _contracts.MAX_ACCOUNT_ID_CHARS
        assert account_schema["pattern"] == _contracts.ACCOUNT_ID_PATTERN


def test_account_recommendations_generator_tool_name_contract() -> None:
    from framework.registry import tool_registry

    tool = account_recommendations.generate_account_recommendations.get()

    assert tool.name == account_recommendations._TOOL_NAME
    assert tool.label == "Generate Account Recommendations"
    assert tool_registry.get_tool(account_recommendations._TOOL_NAME) is tool
    assert tool_registry.get_tool("get_account_recommendations") is None


def test_opencorporates_schema_exposes_structured_input_bounds_without_transport_timeout() -> None:
    schema = _schema_for(opencorporates.search_company_opencorporates)
    assert schema["properties"]["company_name"]["maxLength"] == opencorporates.OPENCORPORATES_MAX_COMPANY_NAME_CHARS
    assert _schema_branch(schema, "jurisdiction", "string")["maxLength"] == (
        opencorporates.OPENCORPORATES_MAX_JURISDICTION_CHARS
    )
    assert _schema_branch(schema, "jurisdiction", "string")["pattern"] == (
        opencorporates.OPENCORPORATES_JURISDICTION_PATTERN
    )
    assert schema["properties"]["max_results"]["maximum"] == opencorporates.OPENCORPORATES_MAX_RESULTS
    assert "timeout" not in schema["properties"]


@pytest.mark.asyncio
async def test_planning_rejects_oversized_query_before_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(*args, **kwargs):
        raise AssertionError("LLM service should not load for invalid planning input")

    monkeypatch.setattr(planning.ServiceRegistry, "get", fake_get)

    with pytest.raises(ToolError, match="query must be a non-empty string"):
        async for _item in planning.planning(
            query="x" * (planning.MAX_PLANNING_QUERY_CHARS + 1),
            conversation_id="conv-1",
            message_id="msg-1",
        ):
            pass


def test_planning_reference_context_ignores_failed_or_empty_plan_shells() -> None:
    plan_step = {"id": "step_1", "content": "Do the thing", "status": "pending", "order": 0}
    valid_plan = SimpleNamespace(
        artifact_type="draft_plan",
        content={"steps": [plan_step]},
        state={"stream_status": "complete"},
    )
    empty_shell = SimpleNamespace(
        artifact_type="draft_plan",
        content={"steps": []},
        state={"stream_status": "in_progress"},
    )
    failed_shell = SimpleNamespace(
        artifact_type="draft_plan",
        content={"steps": [{"id": "step_1", "content": "Partial"}]},
        state={"stream_status": "error"},
    )
    cancelled_shell = SimpleNamespace(
        artifact_type="draft_plan",
        content={"steps": [{"id": "step_1", "content": "Partial"}]},
        state={"stream_status": "cancelled"},
    )
    malformed_plan = SimpleNamespace(
        artifact_type="draft_plan",
        content={"steps": [{"content": "Missing structured fields"}]},
        state={"stream_status": "complete"},
    )

    assert planning._is_reference_plan_artifact(valid_plan) is True
    assert planning._is_reference_plan_artifact(empty_shell) is False
    assert planning._is_reference_plan_artifact(failed_shell) is False
    assert planning._is_reference_plan_artifact(cancelled_shell) is False
    assert planning._is_reference_plan_artifact(malformed_plan) is False


def test_planning_response_schema_is_strict_step_contract() -> None:
    response_format = planning._planning_response_format("plan-1", "Do the thing")
    schema = response_format["json_schema"]["schema"]
    steps = schema["properties"]["steps"]
    step = steps["items"]

    assert schema["additionalProperties"] is False
    assert steps["minItems"] == 1
    assert step["additionalProperties"] is False
    assert step["required"] == ["id", "content", "status", "order"]
    assert step["properties"]["id"]["pattern"] == r"^step_\d+$"
    assert step["properties"]["content"]["minLength"] == 1
    assert step["properties"]["status"]["enum"] == ["pending"]
    assert step["properties"]["order"]["minimum"] == 0


def test_planning_response_validator_rejects_unexpected_fields() -> None:
    valid_step = {"id": "step_1", "content": "Review current UI", "status": "pending", "order": 0}
    with pytest.raises(ToolError, match="unexpected fields"):
        planning._validate_final_plan_payload(
            {
                "plan_uuid": "plan-1",
                "version": 1,
                "original_query": "Do the thing",
                "steps": [valid_step],
                "summary": "extra",
            },
            plan_uuid="plan-1",
            query="Do the thing",
        )

    with pytest.raises(ToolError, match="unexpected fields"):
        planning._validate_final_plan_payload(
            {
                "plan_uuid": "plan-1",
                "version": 1,
                "original_query": "Do the thing",
                "steps": [{**valid_step, "notes": "extra"}],
            },
            plan_uuid="plan-1",
            query="Do the thing",
        )


@pytest.mark.asyncio
async def test_reflection_rejects_empty_response_before_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(*args, **kwargs):
        raise AssertionError("LLM service should not load for invalid reflection input")

    monkeypatch.setattr(reflection.ServiceRegistry, "get", fake_get)

    with pytest.raises(ToolError, match="response must be a non-empty string"):
        async for _item in reflection.reflection(response="   ", original_query="What changed?"):
            pass


@pytest.mark.asyncio
async def test_shared_account_id_contract_rejects_whitespace_before_graphql(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not run for invalid account ids")

    monkeypatch.setattr(account_health, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="without whitespace"):
        await account_health.get_account_health(" acct-1")


@pytest.mark.asyncio
async def test_account_health_rejects_missing_nonnullable_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_execute_graphql(*args, **kwargs):
        return {"accountHealth": {"riskLevel": "medium"}}

    monkeypatch.setattr(account_health, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="healthScore"):
        await account_health.get_account_health("acct-1")
