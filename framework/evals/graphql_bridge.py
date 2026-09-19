"""Eval-environment GraphQL responses for live external tools."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from framework.context.tool_context import get_conversation_id
from framework.evals.builtin_environments import register_builtin_eval_environments
from framework.evals.context import active_eval_environment, active_live_external_tool
from framework.evals.dispatcher import (
    eval_workflow_instance_exists,
    get_eval_account_snapshot,
    get_eval_environment_initial_state_value,
    register_eval_workflow_instance,
)
from framework.evals.eval_accounts import eval_account_key_to_uuid
from framework.exceptions import ToolError
from framework.extensions.eval_environments import (
    EvalEnvironmentError,
    EvalEnvironmentExternalToolCallRequest,
    eval_environment_registry,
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
_GOAL_WORKFLOW_ENVIRONMENT_KEY = "goal_workflow_boundary"


async def maybe_serve_eval_environment_graphql(
    operation_name: str,
    variables: dict[str, Any] | None,
    *,
    tool_name: str,
) -> dict[str, Any] | None:
    """Return GraphQL boundary data during eval-environment-backed evals."""
    eval_environment = active_eval_environment()
    if eval_environment is None:
        return None
    register_builtin_eval_environments()
    contribution = eval_environment_registry.get(eval_environment)
    if contribution is None or contribution.external_tool_call_dispatcher is None:
        return None
    result = await contribution.external_tool_call_dispatcher(
        EvalEnvironmentExternalToolCallRequest(
            eval_environment=eval_environment,
            transport="graphql",
            operation_name=operation_name,
            payload=variables,
            tool_name=tool_name,
        )
    )
    if result is not None and not isinstance(result, Mapping):
        raise EvalEnvironmentError("eval environment external_tool_call_dispatcher must return a mapping or None")
    return dict(result) if result is not None else None


async def serve_builtin_external_tool_call(
    request: EvalEnvironmentExternalToolCallRequest,
) -> dict[str, Any] | None:
    """Serve the current core packs through the provider-neutral extension hook."""
    if request.transport != "graphql":
        return None
    eval_environment = request.eval_environment
    operation_name = request.operation_name
    variables = dict(request.payload) if request.payload is not None else None
    tool_name = request.tool_name

    if operation_name in _GOAL_WORKFLOW_GRAPHQL_OPERATIONS:
        return await _serve_goal_workflow_operation(
            eval_environment=eval_environment,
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
            eval_environment=eval_environment,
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
    eval_environment: str,
    operation_name: str,
    variables: dict[str, Any] | None,
    tool_name: str,
) -> dict[str, Any]:
    environment_data = get_eval_environment_initial_state_value(eval_environment, _GOAL_WORKFLOW_ENVIRONMENT_KEY)
    if not isinstance(environment_data, dict):
        raise ToolError(
            f"Eval environment {eval_environment!r} has no goal Workflow API boundary data.",
            tool_name=tool_name,
            details={"eval_environment": eval_environment},
            is_retryable=False,
            error_type="EVAL_GOAL_WORKFLOW_BOUNDARY_MISSING",
        )

    if operation_name == "WorkflowEventCatalog":
        return environment_data

    if operation_name == "CancelJourneyInstance":
        workflow_run_id = _exact_graphql_variable(variables, "id", operation_name, tool_name)
        conversation_id = _require_conversation_id(operation_name, tool_name)
        if not await eval_workflow_instance_exists(
            eval_environment=eval_environment,
            conversation_id=conversation_id,
            workflow_instance_id=workflow_run_id,
        ):
            raise ToolError(
                "Eval environment operation "
                f"{operation_name} cannot cancel unknown workflow instance {workflow_run_id!r}.",
                tool_name=tool_name,
                is_retryable=False,
                error_type="EVAL_ENVIRONMENT_CONTEXT_INVALID",
            )
        return {"cancelJourneyInstance": {"uuid": workflow_run_id, "state": "CANCELED"}}

    input_payload = (variables or {}).get("input")
    if not isinstance(input_payload, dict):
        raise ToolError(
            f"Eval environment operation {operation_name} requires an input object.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="EVAL_ENVIRONMENT_CONTEXT_INVALID",
        )
    continuation_id = _exact_graphql_variable(
        input_payload,
        "continuationId",
        operation_name,
        tool_name,
    )
    conversation_id = _require_conversation_id(operation_name, tool_name)
    instance_uuid = _eval_uuid(eval_environment, "instance", continuation_id)
    await register_eval_workflow_instance(
        eval_environment=eval_environment,
        conversation_id=conversation_id,
        workflow_instance_id=instance_uuid,
    )
    return {
        "requestAgentflowGoalWorkflowPrimitive": {
            "entered": True,
            "reason": "entry_success",
            "instanceUuid": instance_uuid,
            "journeyUuid": _eval_uuid(eval_environment, "journey", continuation_id),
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
            f"Eval environment operation {operation_name} requires exact string variable {key}.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="EVAL_ENVIRONMENT_CONTEXT_INVALID",
        )
    return value


def _eval_uuid(eval_environment: str, kind: str, continuation_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"agentflow-eval:{eval_environment}:{kind}:{continuation_id}"))


def _require_conversation_id(operation_name: str, tool_name: str) -> str:
    conversation_id = get_conversation_id()
    if conversation_id is None:
        raise ToolError(
            f"Eval environment operation {operation_name} requires an active conversation id.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="EVAL_ENVIRONMENT_CONTEXT_INVALID",
        )
    return conversation_id


async def _serve_company_news_account_context(
    *,
    eval_environment: str,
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
            "Eval-backed company_news requires an active conversation id.",
            tool_name=tool_name,
            error_type="EVAL_ENVIRONMENT_CONTEXT_INVALID",
        )

    account = await get_eval_account_snapshot(
        eval_environment=eval_environment,
        conversation_id=conversation_id,
        account_id=account_id,
    )
    if account is None:
        return {"synclyAccount": None}

    account_key = account.get("_eval_account_key")
    if not isinstance(account_key, str):
        raise ToolError(
            f"Could not resolve eval account key for account {account_id}.",
            tool_name=tool_name,
            error_type="NOT_FOUND",
        )

    company_name = account.get("name")
    if not isinstance(company_name, str) or not company_name.strip():
        raise ToolError(
            f"Could not resolve company name for eval account {account_id}.",
            tool_name=tool_name,
            error_type="NOT_FOUND",
        )

    website = account.get("website")
    if website is not None and not isinstance(website, str):
        raise ToolError(
            f"Eval account website for {account_id} had an invalid shape.",
            tool_name=tool_name,
            error_type="INVALID_PAYLOAD",
        )

    return {
        "synclyAccount": {
            "accountId": eval_account_key_to_uuid(account_key),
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


__all__ = ["maybe_serve_eval_environment_graphql", "serve_builtin_external_tool_call"]
