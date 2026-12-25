import pytest

from agentflow_core.context.tool_context import clear_context
from agentflow_core.exceptions import ToolError
from agentflow_core.identity.principal import DelegatedActor
from agentflow_core.integration_subject import SharedIntegrationSubject
from agentflow_core.integrations.shared_actions import execute_shared_integration_action
from agentflow_core.integrations.shared_provider import (
    SharedIntegrationActionRequest,
    SharedIntegrationActionResult,
    SharedIntegrationConsumer,
    SharedIntegrationGrantRequest,
    SharedIntegrationGrantResult,
    shared_integration_provider_registry,
)
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.asyncio]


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


async def test_execute_shared_integration_action_propagates_a_missing_host_contract(
    integration_action_context: _Provider,
) -> None:
    """Fails when an unavailable host action contract is masked by any alternate execution path."""
    integration_action_context.action_error = ToolError(
        'GraphQL responded with errors: Cannot query field "integrationActionExecute" on type "Mutation".',
        tool_name="graphql_client",
        error_type="GRAPHQL_ERRORS",
    )

    with pytest.raises(ToolError, match="Cannot query field"):
        await execute_shared_integration_action(
            provider_id="slack",
            capability="users_read",
            action="slack.users.list",
            payload={},
            tool_name="list_slack_users",
        )

    assert len(integration_action_context.action_requests) == 1
