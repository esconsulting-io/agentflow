import json

from fastapi import HTTPException
from pydantic import ValidationError
import pytest

from app.endpoints.shared import (
    PROMPT_BLOCK_BODY_MAX_CHARS,
    PROMPT_BLOCK_TOTAL_MAX_BYTES,
    BaseAgentRequest,
    InlinePromptBlock,
    prompt_block_payloads_for_principal,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _principal(
    *,
    scopes: list[str] | None = None,
    auth0_user_id: str = canonical_test_user_id("auth0|user"),
    raw_token: str | None = None,
) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=auth0_user_id,
        email="user@example.com",
        tenant_name="tenant-a",
        token_scopes=scopes or [],
        raw_token=raw_token,
    )


def _prompt_blocks_payload_size(request: BaseAgentRequest) -> int:
    encoded = json.dumps(
        [block.model_dump() for block in request.prompt_blocks or []],
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    return len(encoded.encode("utf-8"))


async def test_unscoped_request_system_prompt_block_is_downgraded_to_user_context():
    # A user without an admin permission is downgraded to untrusted context.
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
    # The machine-token scope path is hierarchical-wildcard friendly.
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


async def test_prompt_block_admin_check_downgrades_non_permission_failures(monkeypatch):
    async def fail_with_service_unavailable(current_principal, *, detail):
        raise HTTPException(status_code=503, detail="Auth service unavailable")

    monkeypatch.setattr(
        "app.endpoints.shared.is_tenant_admin_principal",
        fail_with_service_unavailable,
    )

    payloads = await prompt_block_payloads_for_principal(
        [
            InlinePromptBlock(
                name="client_context",
                body="Context",
                message="system",
                scope="conversation",
            )
        ],
        current_principal=_principal(),
    )

    assert payloads[0]["message"] == "user"
    assert payloads[0]["scope"] == "turn"
    assert "untrusted_request" in payloads[0]["tags"]


async def test_request_prompt_blocks_accept_large_workflow_context():
    body = "meeting transcript " * 3_000

    request = BaseAgentRequest(
        message="Run workflow agent.",
        message_id="msg-large-context",
        prompt_blocks=[
            InlinePromptBlock(
                name="automation_context",
                body=body,
                message="user",
                scope="turn",
                mode="real_time",
            )
        ],
    )

    assert len(request.prompt_blocks[0].body) > 8_000
    assert len(request.prompt_blocks[0].body) < PROMPT_BLOCK_BODY_MAX_CHARS
    assert _prompt_blocks_payload_size(request) <= PROMPT_BLOCK_TOTAL_MAX_BYTES

    with pytest.raises(ValidationError, match="String should have at most"):
        InlinePromptBlock(name="automation_context", body="x" * (PROMPT_BLOCK_BODY_MAX_CHARS + 1))


async def test_request_prompt_blocks_accept_max_sized_unicode_block():
    body = "\U0001f642" * PROMPT_BLOCK_BODY_MAX_CHARS

    request = BaseAgentRequest(
        message="Run workflow agent.",
        message_id="msg-large-unicode-context",
        prompt_blocks=[
            InlinePromptBlock(
                name="automation_context",
                body=body,
                message="user",
                scope="turn",
                mode="real_time",
            )
        ],
    )

    assert request.prompt_blocks[0].body == body
    assert _prompt_blocks_payload_size(request) <= PROMPT_BLOCK_TOTAL_MAX_BYTES
    assert PROMPT_BLOCK_TOTAL_MAX_BYTES > PROMPT_BLOCK_BODY_MAX_CHARS * 4
