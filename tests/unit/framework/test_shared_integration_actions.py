import pytest

from framework.context.tool_context import clear_context, set_tenant_context
from framework.exceptions import ToolError
from framework.integrations.shared_actions import execute_shared_integration_action

pytestmark = [pytest.mark.mock_only, pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def integration_action_context():
    clear_context()
    set_tenant_context("tenant-1", "user-1")
    yield
    clear_context()


async def test_execute_shared_integration_action_builds_contract_payload() -> None:
    captured: dict[str, object] = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["operation_name"] = operation_name
        captured["query"] = query
        captured["variables"] = variables
        captured["kwargs"] = kwargs
        return {
            "integrationActionExecute": {
                "providerId": "slack",
                "action": "slack.messages.send",
                "ownerPlatform": "syncly",
                "ok": True,
                "data": {"sendSlackMessage": {"ok": True}},
                "error": None,
                "reasonCode": None,
            }
        }

    result = await execute_shared_integration_action(
        provider_id="slack",
        capability="message_send",
        action="slack.messages.send",
        payload={"channel": "C123", "text": "hello"},
        tool_name="send_slack_message",
        graphql_execute=fake_execute_graphql,
    )

    assert result == {"sendSlackMessage": {"ok": True}}
    assert captured["operation_name"] == "IntegrationActionExecute"
    assert captured["variables"] == {
        "input": {
            "providerId": "slack",
            "capability": "message_send",
            "action": "slack.messages.send",
            "payload": {"channel": "C123", "text": "hello"},
            "consumer": {"platform": "agentflow", "surface": "tool_runtime"},
            "subject": {"tenantId": "tenant-1", "userId": "user-1"},
        }
    }
    assert captured["kwargs"] == {
        "tool_name": "send_slack_message",
        "timeout": 30.0,
        "max_attempts": 1,
    }


async def test_execute_shared_integration_action_falls_back_when_endpoint_missing() -> None:
    calls: list[str] = []

    async def fake_execute_graphql(*_args, **_kwargs):
        calls.append("shared")
        raise ToolError(
            'GraphQL responded with errors: Cannot query field "integrationActionExecute" on type "Mutation".',
            tool_name="graphql_client",
            details={"errors": [{"message": 'Cannot query field "integrationActionExecute" on type "Mutation".'}]},
            error_type="GRAPHQL_ERRORS",
        )

    async def fallback_execute():
        calls.append("fallback")
        return {"slackUsers": []}

    result = await execute_shared_integration_action(
        provider_id="slack",
        capability="users_read",
        action="slack.users.list",
        payload={"query": "Jane"},
        tool_name="find_slack_users",
        graphql_execute=fake_execute_graphql,
        fallback_execute=fallback_execute,
    )

    assert result == {"slackUsers": []}
    assert calls == ["shared", "fallback"]


async def test_execute_shared_integration_action_does_not_fallback_on_action_errors() -> None:
    async def fake_execute_graphql(*_args, **_kwargs):
        raise ToolError(
            "GraphQL responded with errors: Action slack.messages.send requires capability message_send.",
            tool_name="graphql_client",
            details={"errors": [{"message": "Action slack.messages.send requires capability message_send."}]},
            error_type="GRAPHQL_ERRORS",
        )

    async def fallback_execute():
        raise AssertionError("fallback should not run for supported endpoint action errors")

    with pytest.raises(ToolError, match="requires capability"):
        await execute_shared_integration_action(
            provider_id="slack",
            capability="users_read",
            action="slack.messages.send",
            payload={"channel": "C123", "text": "hello"},
            tool_name="send_slack_message",
            graphql_execute=fake_execute_graphql,
            fallback_execute=fallback_execute,
        )
