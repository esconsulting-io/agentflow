"""Fixture-backed GraphQL stand-ins for live external tools during eval."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from framework.context.tool_context import get_conversation_id
from framework.evals.builtin_fixture_sets import register_builtin_eval_fixture_sets
from framework.evals.context import active_fixture_set, active_live_external_tool
from framework.evals.dispatcher import (
    fixture_workflow_instance_exists,
    get_fixture_account_snapshot,
    get_fixture_initial_state_value,
    register_fixture_workflow_instance,
)
from framework.evals.fixture_accounts import fixture_account_key_to_uuid
from framework.exceptions import ToolError
from framework.extensions.eval_fixture_sets import (
    EvalFixtureExternalOperationRequest,
    EvalFixtureSetError,
    eval_fixture_set_registry,
)

_COMPANY_NEWS_GRAPHQL_OPERATIONS = frozenset(
    {
        "GetAccountResearchContext",
        "FieldByName",
        "GetFieldObjectValue",
        "UpsertGeneratedAccountField",
    }
)
_GOAL_WORKFLOW_GRAPHQL_OPERATIONS = frozenset(
    {
        "CancelJourneyInstance",
        "RequestAgentflowGoalWorkflowPrimitive",
        "WorkflowEventCatalog",
    }
)
_GOAL_WORKFLOW_FIXTURE_KEY = "goal_workflow_boundary"


async def maybe_serve_fixture_graphql(
    operation_name: str,
    variables: dict[str, Any] | None,
    *,
    tool_name: str,
) -> dict[str, Any] | None:
    """Return GraphQL boundary fixtures during fixture-backed evals."""
    fixture_set = active_fixture_set()
    if fixture_set is None:
        return None
    register_builtin_eval_fixture_sets()
    contribution = eval_fixture_set_registry.get(fixture_set)
    if contribution is None or contribution.external_operation_dispatcher is None:
        return None
    result = await contribution.external_operation_dispatcher(
        EvalFixtureExternalOperationRequest(
            fixture_set=fixture_set,
            transport="graphql",
            operation_name=operation_name,
            payload=variables,
            tool_name=tool_name,
        )
    )
    if result is not None and not isinstance(result, Mapping):
        raise EvalFixtureSetError("eval fixture external_operation_dispatcher must return a mapping or None")
    return dict(result) if result is not None else None


async def serve_builtin_fixture_external_operation(
    request: EvalFixtureExternalOperationRequest,
) -> dict[str, Any] | None:
    """Serve the current core packs through the provider-neutral extension hook."""
    if request.transport != "graphql":
        return None
    fixture_set = request.fixture_set
    operation_name = request.operation_name
    variables = dict(request.payload) if request.payload is not None else None
    tool_name = request.tool_name

    if operation_name in _GOAL_WORKFLOW_GRAPHQL_OPERATIONS:
        return await _serve_goal_workflow_operation(
            fixture_set=fixture_set,
            operation_name=operation_name,
            variables=variables,
            tool_name=tool_name,
        )

    if active_live_external_tool() != "company_news":
        return None
    if operation_name not in _COMPANY_NEWS_GRAPHQL_OPERATIONS:
        return None

    if operation_name == "GetAccountResearchContext":
        return await _serve_company_news_account_context(
            fixture_set=fixture_set,
            variables=variables or {},
            tool_name=tool_name,
        )
    if operation_name == "FieldByName":
        return {"fieldByName": None}
    if operation_name == "GetFieldObjectValue":
        return {"getFieldObjectValue": None}
    if operation_name == "UpsertGeneratedAccountField":
        return _serve_company_news_writeback(variables or {})
    return None


async def _serve_goal_workflow_operation(
    *,
    fixture_set: str,
    operation_name: str,
    variables: dict[str, Any] | None,
    tool_name: str,
) -> dict[str, Any]:
    fixture = get_fixture_initial_state_value(fixture_set, _GOAL_WORKFLOW_FIXTURE_KEY)
    if not isinstance(fixture, dict):
        raise ToolError(
            f"Eval fixture set {fixture_set!r} has no goal Workflow API boundary fixture.",
            tool_name=tool_name,
            details={"fixture_set": fixture_set},
            is_retryable=False,
            error_type="EVAL_GOAL_WORKFLOW_BOUNDARY_MISSING",
        )

    if operation_name == "WorkflowEventCatalog":
        return fixture

    if operation_name == "CancelJourneyInstance":
        workflow_run_id = _exact_graphql_variable(variables, "id", operation_name, tool_name)
        conversation_id = _require_conversation_id(operation_name, tool_name)
        if not await fixture_workflow_instance_exists(
            fixture_set=fixture_set,
            conversation_id=conversation_id,
            workflow_instance_id=workflow_run_id,
        ):
            raise ToolError(
                f"Eval fixture operation {operation_name} cannot cancel unknown workflow instance {workflow_run_id!r}.",
                tool_name=tool_name,
                is_retryable=False,
                error_type="EVAL_FIXTURE_CONTEXT_INVALID",
            )
        return {"cancelJourneyInstance": {"uuid": workflow_run_id, "state": "CANCELED"}}

    input_payload = (variables or {}).get("input")
    if not isinstance(input_payload, dict):
        raise ToolError(
            f"Eval fixture operation {operation_name} requires an input object.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="EVAL_FIXTURE_CONTEXT_INVALID",
        )
    continuation_id = _exact_graphql_variable(
        input_payload,
        "continuationId",
        operation_name,
        tool_name,
    )
    conversation_id = _require_conversation_id(operation_name, tool_name)
    instance_uuid = _fixture_uuid(fixture_set, "instance", continuation_id)
    await register_fixture_workflow_instance(
        fixture_set=fixture_set,
        conversation_id=conversation_id,
        workflow_instance_id=instance_uuid,
    )
    return {
        "requestAgentflowGoalWorkflowPrimitive": {
            "entered": True,
            "reason": "entry_success",
            "instanceUuid": instance_uuid,
            "journeyUuid": _fixture_uuid(fixture_set, "journey", continuation_id),
        }
    }


def _exact_graphql_variable(
    variables: dict[str, Any] | None,
    key: str,
    operation_name: str,
    tool_name: str,
) -> str:
    value = (variables or {}).get(key)
    if not isinstance(value, str) or not value or value != value.strip():
        raise ToolError(
            f"Eval fixture operation {operation_name} requires exact string variable {key}.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="EVAL_FIXTURE_CONTEXT_INVALID",
        )
    return value


def _fixture_uuid(fixture_set: str, kind: str, continuation_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"agentflow-eval:{fixture_set}:{kind}:{continuation_id}"))


def _require_conversation_id(operation_name: str, tool_name: str) -> str:
    conversation_id = get_conversation_id()
    if conversation_id is None:
        raise ToolError(
            f"Eval fixture operation {operation_name} requires an active conversation id.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="EVAL_FIXTURE_CONTEXT_INVALID",
        )
    return conversation_id


async def _serve_company_news_account_context(
    *,
    fixture_set: str,
    variables: dict[str, Any],
    tool_name: str,
) -> dict[str, Any]:
    account_id = variables.get("accountId")
    if not isinstance(account_id, str) or not account_id.strip():
        raise ToolError(
            "accountId is required for GetAccountResearchContext.",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
        )
    account_id = account_id.strip()
    conversation_id = get_conversation_id()
    if not conversation_id:
        raise ToolError(
            "Fixture-backed company_news requires an active conversation id.",
            tool_name=tool_name,
            error_type="EVAL_FIXTURE_CONTEXT_INVALID",
        )

    account = await get_fixture_account_snapshot(
        fixture_set=fixture_set,
        conversation_id=conversation_id,
        account_id=account_id,
    )
    if account is None:
        return {"synclyAccount": None}

    account_key = account.get("_fixture_account_key")
    if not isinstance(account_key, str):
        raise ToolError(
            f"Could not resolve fixture account key for account {account_id}.",
            tool_name=tool_name,
            error_type="NOT_FOUND",
        )

    company_name = account.get("name")
    if not isinstance(company_name, str) or not company_name.strip():
        raise ToolError(
            f"Could not resolve company name for fixture account {account_id}.",
            tool_name=tool_name,
            error_type="NOT_FOUND",
        )

    website = account.get("website")
    if website is not None and not isinstance(website, str):
        raise ToolError(
            f"Fixture account website for {account_id} had an invalid shape.",
            tool_name=tool_name,
            error_type="INVALID_PAYLOAD",
        )

    return {
        "synclyAccount": {
            "accountId": fixture_account_key_to_uuid(account_key),
            "accountName": company_name.strip(),
            "website": website,
        }
    }


def _serve_company_news_writeback(variables: dict[str, Any]) -> dict[str, Any]:
    payload = variables.get("input")
    if not isinstance(payload, dict):
        payload = {}
    return {
        "upsertGeneratedAccountField": {
            "success": True,
            "accountId": payload.get("accountId"),
            "fieldName": payload.get("fieldName"),
            "generatedAt": payload.get("generatedAt"),
        }
    }


__all__ = ["maybe_serve_fixture_graphql", "serve_builtin_fixture_external_operation"]
