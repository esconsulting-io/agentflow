"""Focused contracts for internal runtime-session revalidation."""

from unittest.mock import AsyncMock

import pytest

from agentflow_core.execution import runtime_sessions
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.utils.principal_ref import PrincipalRef

pytestmark = [pytest.mark.asyncio]


def _runtime_principal(*, provider: str = "auth-provider") -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        identity=PrincipalRef(
            provider=provider,
            issuer="https://issuer.example",
            subject="runtime-user",
            kind="human",
        ),
        tenant_name="tenant-a",
        token_use="runtime_session",
        token_claims={
            "snapshot_id": "ac33ed18-d9ca-4e5f-a369-ed455480af20",
            "session_family": "b2398414-bf7e-46bc-971f-21b1bb2343b1",
            "generation": 2,
            "context_digest": "a" * 64,
            "principal_provider": provider,
        },
    )


async def test_runtime_revalidation_passes_every_persisted_principal_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = object()
    snapshot = object()
    principal = _runtime_principal()
    load_snapshot = AsyncMock(return_value=snapshot)
    monkeypatch.setattr(runtime_sessions, "load_runtime_snapshot_in_session", load_snapshot)

    result = await runtime_sessions.revalidate_runtime_principal_in_session(
        session,
        principal=principal,
    )

    assert result is snapshot
    load_snapshot.assert_awaited_once_with(
        session,
        snapshot_id=runtime_sessions.uuid.UUID("ac33ed18-d9ca-4e5f-a369-ed455480af20"),
        principal_key=runtime_sessions.runtime_principal_key(
            provider=principal.identity.provider,
            issuer=principal.identity.issuer,
            subject=principal.identity.subject,
        ),
        session_family=runtime_sessions.uuid.UUID("b2398414-bf7e-46bc-971f-21b1bb2343b1"),
        generation=2,
        context_digest="a" * 64,
        tenant_name="tenant-a",
        principal_id=principal.user_id,
        principal_type="user",
        expected_provider="auth-provider",
    )


async def test_runtime_revalidation_rejects_a_missing_signed_provider_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    principal = _runtime_principal().model_copy(
        update={"token_claims": {**_runtime_principal().token_claims, "principal_provider": ""}}
    )
    load_snapshot = AsyncMock()
    monkeypatch.setattr(runtime_sessions, "load_runtime_snapshot_in_session", load_snapshot)

    with pytest.raises(runtime_sessions.RuntimeSessionReplayError, match="binding is invalid"):
        await runtime_sessions.revalidate_runtime_principal_in_session(object(), principal=principal)

    load_snapshot.assert_not_awaited()
