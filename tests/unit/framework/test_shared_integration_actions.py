import pytest

from framework.context.tool_context import clear_context
from framework.exceptions import ToolError
from framework.identity.principal import DelegatedActor, PrincipalRef
from framework.integrations.shared_actions import execute_shared_integration_action
from framework.integrations.shared_provider import (
    SharedIntegrationActionRequest,
    SharedIntegrationActionResult,
    SharedIntegrationConsumer,
    SharedIntegrationGrantRequest,
    SharedIntegrationGrantResult,
    SharedIntegrationSubject,
    shared_integration_provider_registry,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.mock_only, pytest.mark.unit, pytest.mark.asyncio]


class _Provider:
    def __init__(self) -> None:
        self.action_requests: list[SharedIntegrationActionRequest] = []
        self.action_error: Exception | None = None

    async def execute_action(self, request: SharedIntegrationActionRequest) -> SharedIntegrationActionResult:
        self.action_requests.append(request)
        if self.action_error is not None:
            raise self.action_error
        return SharedIntegrationActionResult(
            ok=True,
            data={"sendSlackMessage": {"ok": True}},
            owner_platform="customer-platform",
            error=None,
            reason_code=None,
        )

    async def resolve_grants(self, request: SharedIntegrationGrantRequest) -> SharedIntegrationGrantResult:
        return SharedIntegrationGrantResult(grants=())


@pytest.fixture(autouse=True)
def integration_action_context():
    provider_snapshot = shared_integration_provider_registry.snapshot()
    provider = _Provider()
    shared_integration_provider_registry.restore(provider)
    clear_context()
    set_full_context_fixture(bearer_token=None, tenant_id="tenant-1", user_id=canonical_test_user_id("user-1"))
    try:
        yield provider
    finally:
        clear_context()
        shared_integration_provider_registry.restore(provider_snapshot)


async def test_execute_shared_integration_action_builds_provider_request(
    integration_action_context: _Provider,
) -> None:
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

    result = await execute_shared_integration_action(
        provider_id="slack",
        capability="message_send",
        action="slack.messages.send",
        payload={"channel": "C123", "text": "hello"},
        tool_name="send_slack_message",
    )

    assert result == {"sendSlackMessage": {"ok": True}}
    assert integration_action_context.action_requests == [
        SharedIntegrationActionRequest(
            provider_id="slack",
            capability="message_send",
            action="slack.messages.send",
            payload={"channel": "C123", "text": "hello"},
            consumer=SharedIntegrationConsumer(platform="agentflow", surface="tool_runtime"),
            subject=SharedIntegrationSubject(tenant_id="tenant-1", user_id="auth0|delegated-user"),
            tool_name="send_slack_message",
        )
    ]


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


async def test_execute_shared_integration_action_rejects_machine_principal(
    integration_action_context: _Provider,
) -> None:
    set_full_context_fixture(
        bearer_token=None,
        tenant_id="tenant-1",
        user_id=canonical_test_user_id("svc|agent", kind="service"),
    )

    with pytest.raises(ToolError, match="authenticated human principal"):
        await execute_shared_integration_action(
            provider_id="slack",
            capability="message_send",
            action="slack.messages.send",
            payload={"channel": "C123", "text": "hello"},
            tool_name="send_slack_message",
        )
    assert integration_action_context.action_requests == []


async def test_execute_shared_integration_action_falls_back_when_endpoint_missing(
    integration_action_context: _Provider,
) -> None:
    calls: list[str] = []

    integration_action_context.action_error = ToolError(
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
        fallback_execute=fallback_execute,
    )

    assert result == {"slackUsers": []}
    assert len(integration_action_context.action_requests) == 1
    assert calls == ["fallback"]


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
    integration_action_context: _Provider,
) -> None:
    integration_action_context.action_error = ToolError(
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
            fallback_execute=fallback_execute,
        )
