import pytest

from framework.context.tool_context import clear_context
from framework.exceptions import ToolError
from framework.identity.principal import DelegatedActor, PrincipalRef
from framework.integrations import shared_graphql_provider
from framework.integrations.shared_actions import execute_shared_integration_action
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.mock_only, pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def integration_action_context():
    clear_context()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-1", user_id=canonical_test_user_id("user-1"))
    yield
    clear_context()


async def test_execute_shared_integration_action_builds_contract_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    actor = PrincipalRef(
        provider="auth0",
        issuer="https://tenant.auth0.test",
        subject="auth0|delegated-user",
        kind="human",
    )
    principal = authenticated_principal_fixture(
        identity=actor,
        credential_identity=PrincipalRef(
            provider="agentflow-auth",
            issuer="https://auth.example.com",
            subject="agentflow_backend",
            kind="service",
        ),
        delegated_actor=DelegatedActor(identity=actor),
        tenant_name="tenant-1",
        token_use="user_exchange",
    )
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-1",
        user_id=principal.user_id,
        auth_principal=principal,
    )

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

    monkeypatch.setattr(shared_graphql_provider, "execute_graphql", fake_execute_graphql)

    result = await execute_shared_integration_action(
        provider_id="slack",
        capability="message_send",
        action="slack.messages.send",
        payload={"channel": "C123", "text": "hello"},
        tool_name="send_slack_message",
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
            "subject": {"tenantId": "tenant-1", "userId": "auth0|delegated-user"},
        }
    }
    assert captured["kwargs"] == {
        "tool_name": "send_slack_message",
        "timeout": 30.0,
        "max_attempts": 1,
    }


async def test_execute_shared_integration_action_calls_rest_contract() -> None:
    captured: dict[str, object] = {}

    async def fake_rest_post_json(**kwargs):
        captured.update(kwargs)
        return {
            "providerId": "slack",
            "action": "slack.messages.send",
            "ownerPlatform": "other-platform",
            "ok": True,
            "data": {"sendSlackMessage": {"ok": True, "channel": "C123"}},
            "error": None,
            "reasonCode": None,
        }

    result = await execute_shared_integration_action(
        provider_id="slack",
        capability="message_send",
        action="slack.messages.send",
        payload={"channel": "C123", "text": "hello"},
        tool_name="send_slack_message",
        transport="rest",
        rest_base_url="https://platform.example",
        rest_post_json=fake_rest_post_json,
    )

    assert result == {"sendSlackMessage": {"ok": True, "channel": "C123"}}
    assert captured == {
        "url": "https://platform.example/api/v1/integrations/actions/execute",
        "payload": {
            "providerId": "slack",
            "capability": "message_send",
            "action": "slack.messages.send",
            "payload": {"channel": "C123", "text": "hello"},
            "consumer": {"platform": "agentflow", "surface": "tool_runtime"},
            "subject": {"tenantId": "tenant-1", "userId": "user-1"},
        },
        "bearer_token": None,
        "tool_name": "send_slack_message",
        "timeout": 30.0,
    }


async def test_execute_shared_integration_action_rejects_machine_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-1",
        user_id=canonical_test_user_id("svc|agent", kind="service"),
    )

    async def fake_execute_graphql(*_args, **_kwargs):
        raise AssertionError("shared action contract should not run without a human principal")

    monkeypatch.setattr(shared_graphql_provider, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="authenticated human principal"):
        await execute_shared_integration_action(
            provider_id="slack",
            capability="message_send",
            action="slack.messages.send",
            payload={"channel": "C123", "text": "hello"},
            tool_name="send_slack_message",
        )


async def test_execute_shared_integration_action_falls_back_when_endpoint_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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

    monkeypatch.setattr(shared_graphql_provider, "execute_graphql", fake_execute_graphql)

    result = await execute_shared_integration_action(
        provider_id="slack",
        capability="users_read",
        action="slack.users.list",
        payload={"query": "Jane"},
        tool_name="find_slack_users",
        fallback_execute=fallback_execute,
    )

    assert result == {"slackUsers": []}
    assert calls == ["shared", "fallback"]


async def test_execute_shared_integration_action_falls_back_when_rest_endpoint_missing() -> None:
    calls: list[str] = []

    async def fake_rest_post_json(**_kwargs):
        calls.append("shared")
        raise ToolError(
            "Shared integration REST endpoint unavailable",
            tool_name="find_slack_users",
            details={"status_code": 404},
            error_type="INTEGRATION_REST_ENDPOINT_MISSING",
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
        transport="rest",
        rest_base_url="https://platform.example",
        rest_post_json=fake_rest_post_json,
        fallback_execute=fallback_execute,
    )

    assert result == {"slackUsers": []}
    assert calls == ["shared", "fallback"]


async def test_execute_shared_integration_action_does_not_fallback_on_action_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_execute_graphql(*_args, **_kwargs):
        raise ToolError(
            "GraphQL responded with errors: Action slack.messages.send requires capability message_send.",
            tool_name="graphql_client",
            details={"errors": [{"message": "Action slack.messages.send requires capability message_send."}]},
            error_type="GRAPHQL_ERRORS",
        )

    async def fallback_execute():
        raise AssertionError("fallback should not run for supported endpoint action errors")

    monkeypatch.setattr(shared_graphql_provider, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="requires capability"):
        await execute_shared_integration_action(
            provider_id="slack",
            capability="users_read",
            action="slack.messages.send",
            payload={"channel": "C123", "text": "hello"},
            tool_name="send_slack_message",
            fallback_execute=fallback_execute,
        )
