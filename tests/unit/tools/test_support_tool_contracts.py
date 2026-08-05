from types import SimpleNamespace

import pytest

from config.settings import DEFAULT_REFLECTION_LLM_MODEL
from framework.exceptions import ToolError, ToolValidationError
from framework.tools.runtime_context import build_tool_runtime_context
from tools.internal import cached_result, load_skill, plan_update, planning, reflection
from tools.research.account_research import (
    account_health,
    account_recommendations,
)
from tools.research.account_research.sources import opencorporates

pytestmark = [pytest.mark.unit]

_ACCOUNT_ID = "cba5b2a3-22e9-40f2-94a2-79628ea0c8c4"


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
    # skill_name intentionally has no schema pattern so invalid guesses reach the
    # tool body and return the bound catalog in the error for model self-correction.
    skill_name_schema = skill_schema["properties"]["skill_name"]
    assert "pattern" not in skill_name_schema
    assert skill_name_schema["description"] == "Exact <name> from the current <available_skills> catalog."
    assert "UUID" not in skill_name_schema["description"]
    assert skill_schema["properties"]["action"]["enum"] == ["read", "list", "search"]

    plan_schema = _schema_for(plan_update.update_plan)
    assert plan_schema["properties"]["artifact_id"]["maxLength"] == plan_update.MAX_ARTIFACT_ID_CHARS
    assert plan_schema["properties"]["artifact_id"]["pattern"] == plan_update.ARTIFACT_ID_PATTERN
    assert plan_schema["properties"]["updates"]["maxItems"] == plan_update.MAX_PLAN_UPDATES
    update_item_schema = plan_schema["properties"]["updates"]["items"]
    assert update_item_schema["additionalProperties"] is False
    step_schema = update_item_schema["properties"]
    assert step_schema["step_id"]["anyOf"][0]["pattern"] == plan_update.PLAN_STEP_ID_PATTERN
    assert step_schema["step_content"]["anyOf"][0]["maxLength"] == plan_update.MAX_PLAN_STEP_CONTENT_CHARS

    planning_schema = _schema_for(planning.planning)
    assert planning_schema["properties"]["title"]["maxLength"] == planning.MAX_PLAN_TITLE_CHARS
    assert planning_schema["properties"]["steps"]["maxItems"] == planning.MAX_PLAN_STEPS
    assert planning_schema["properties"]["steps"]["items"]["maxLength"] == planning.MAX_PLAN_STEP_CONTENT_CHARS

    reflection_schema = reflection.get_reflection_tool().input_schema_openai
    assert reflection_schema["properties"]["response"]["maxLength"] == reflection.MAX_REFLECTION_RESPONSE_CHARS
    # original_query is a union: a bounded text string or a bounded content-part list.
    query_text_branch = _schema_branch(reflection_schema, "original_query", "string")
    query_list_branch = _schema_branch(reflection_schema, "original_query", "array")
    assert query_text_branch["maxLength"] == reflection.MAX_REFLECTION_QUERY_CHARS
    assert query_list_branch["maxItems"] == reflection.MAX_REFLECTION_QUERY_PARTS
    assert "reflection_model" in reflection_schema["required"]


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


@pytest.mark.asyncio
async def test_reflection_rejects_empty_response_before_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_get(*args, **kwargs):
        raise AssertionError("LLM service should not load for invalid reflection input")

    monkeypatch.setattr(reflection.ServiceRegistry, "get", fake_get)

    with pytest.raises(ToolError, match="response must be a non-empty string"):
        async for _item in reflection.reflection(
            response="   ",
            original_query="What changed?",
            reflection_model=DEFAULT_REFLECTION_LLM_MODEL,
            runtime=build_tool_runtime_context(call_id="call_reflection"),
        ):
            pass


@pytest.mark.asyncio
async def test_shared_account_id_contract_rejects_whitespace_before_graphql(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not run for invalid account ids")

    monkeypatch.setattr(account_health, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="canonical Syncly account UUID"):
        await account_health.get_account_health(f" {_ACCOUNT_ID}")


@pytest.mark.asyncio
async def test_account_health_rejects_missing_nonnullable_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_execute_graphql(*args, **kwargs):
        return {"accountHealth": {"riskLevel": "medium"}}

    monkeypatch.setattr(account_health, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="healthScore"):
        await account_health.get_account_health(_ACCOUNT_ID)
