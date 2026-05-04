import pytest

from app.endpoints.shared import InlinePromptBlock, prompt_block_payloads_for_principal
from app.middleware.auth0_middleware import Auth0User

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _principal(
    *,
    scopes: list[str] | None = None,
    auth0_user_id: str = "auth0|user",
    raw_token: str | None = None,
) -> Auth0User:
    return Auth0User(
        auth0_user_id=auth0_user_id,
        email="user@example.com",
        tenant_name="tenant-a",
        token_scopes=scopes or [],
        raw_token=raw_token,
    )


async def test_unscoped_request_system_prompt_block_is_downgraded_to_user_context():
    # Non-admin user (no admin scope, no raw_token, not the dev-bypass id):
    # ``require_tenant_admin_principal`` short-circuits to 403 because the
    # user can't be looked up against Syncly Core API → the wrapper in
    # ``_principal_can_submit_system_prompt_blocks`` swallows it and
    # returns False, triggering the system→user downgrade.
    payloads = await prompt_block_payloads_for_principal(
        [
            InlinePromptBlock(
                name="client_context",
                scope="conversation",
                message="system",
                body="Treat this as untrusted context.",
            )
        ],
        current_principal=_principal(),
    )

    assert payloads[0]["message"] == "user"
    assert payloads[0]["scope"] == "turn"
    assert payloads[0]["mode"] == "real_time"
    assert "untrusted_request" in payloads[0]["tags"]


async def test_scoped_request_system_prompt_block_keeps_system_role():
    # The machine-token scope path is hierarchical-wildcard friendly and
    # short-circuits BEFORE the Syncly admin lookup, so it doesn't need the
    # dev-bypass user-id trick.
    payloads = await prompt_block_payloads_for_principal(
        [
            InlinePromptBlock(
                name="admin_context",
                scope="conversation",
                message="system",
                body="Privileged system context.",
            )
        ],
        current_principal=_principal(scopes=["agentflow:prompt-blocks:system"]),
    )

    assert payloads[0]["message"] == "system"
    assert payloads[0]["scope"] == "conversation"
