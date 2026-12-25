"""What an auth failure leaves behind: the event, the provider and the exception types, never the credential.

An extension's exception, or the exception it was raised from, can quote the token it was given. An opaque token has no
shape a redactor could recognise, so its text must not reach a log record or the refusal's own exception chain.
"""

from __future__ import annotations

import json
import logging
import traceback
from unittest.mock import AsyncMock

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
import httpx
import jwt
import pytest
from starlette.requests import Request

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints import runtime_auth
from agentflow_core.app.middleware.auth import (
    dependencies as auth_dependencies,
    runtime_session as auth_runtime_session,
    tenant as auth_tenant,
    trust as auth_trust,
)
from agentflow_core.budget import contributed_context
from agentflow_core.budget.providers import tenant_budget_context
import agentflow_core.config.settings as config_settings
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_session_tokens import RuntimeSessionError
from agentflow_core.extensions import runtime_session_service as runtime_sessions
from agentflow_core.plugins.contracts import AuthPrincipal, PluginProviderUnavailableError, ScopeRef, TenantMapping
from agentflow_core.plugins.registry import PluginProviderNotFoundError, plugin_registry
from tests.fixtures.signed_tokens import LegacyAuth0Issuer

TOKEN = "opaque-credential-9f2c71"
AUDIENCE = "agentflow-api"
SIGNER = LegacyAuth0Issuer(issuer="https://idp.example.test/realms/acme", audience=AUDIENCE)
AUTH_SERVICE_ISSUER = "https://broker.example.test"
ADMIN = AuthPrincipal(
    provider="example",
    issuer="https://identity.example",
    subject="person-1",
    principal_type="admin",
    tenant_name="control",
    metadata={"source_token": TOKEN},
)
SCOPE = {"provider": "example", "scopeType": "product", "scopeId": "one"}
OVERRIDE_HEADERS = {
    "x-agentflow-tenant": "product",
    "x-agentflow-scope-provider": "example",
    "x-agentflow-scope-type": "product",
    "x-agentflow-scope-id": "one",
}


class QuotedTokenError(Exception):
    """An extension's own exception type."""


def _caused() -> Exception:
    error = QuotedTokenError(f"introspection of {TOKEN} failed")
    error.__cause__ = ValueError(f"bad credential {TOKEN}")
    return error


def _refusal_with_a_cause() -> HTTPException:
    """Built per test: raising it ``from None`` would remove the cause from a shared one."""
    error = HTTPException(429, "Slow down")
    error.__cause__ = QuotedTokenError(f"introspection of {TOKEN} failed")
    return error


def _in_context() -> Exception:
    error = QuotedTokenError("introspection failed")
    error.__context__ = KeyError(TOKEN)
    return error


@pytest.fixture
def trust(monkeypatch: pytest.MonkeyPatch, fetched_jwks: list[str]) -> None:
    entry = {"issuer": SIGNER.issuer, "audiences": [AUDIENCE], "provider": "keycloak"}
    for name, value in {
        "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES": None,
        "AUTH0_M2M_TRUSTED_ISSUER_AUDIENCES": None,
        "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS": json.dumps([entry]),
        "AGENTFLOW_AUTH_M2M_TRUSTED_ISSUERS": json.dumps([{**entry, "machine_when": "auth0_client_credentials"}]),
        "AGENTFLOW_AUTH_M2M_REQUIRED_SCOPE": None,
        "AGENTFLOW_AUTH_TENANT_CLAIM": None,
        "AGENTFLOW_AUTH_DEFAULT_TENANT": None,
        "AGENTFLOW_LEGACY_M2M_AUTH_ENABLED": True,
        "AGENTFLOW_ADMIN_AUTH_PROVIDER": "default",
        "AGENTFLOW_MACHINE_AUTH_PROVIDER": "default",
        "AGENTFLOW_TENANT_MAPPING_PROVIDER": "example",
        "AGENTFLOW_SCOPE_RESOLVER_PROVIDER": "example",
        "AUTH_SERVICE_ISSUER": AUTH_SERVICE_ISSUER,
        "AUTH_SERVICE_AUDIENCE": AUDIENCE,
        "AUTH_SERVICE_ALGORITHMS": ["RS256"],
        "AUTH_SERVICE_JWKS_URL": f"{AUTH_SERVICE_ISSUER}/jwks.json",
    }.items():
        monkeypatch.setattr(config_settings.settings, name, value)
    monkeypatch.setattr(auth_tenant, "set_current_tenant", lambda _tenant: None)


@pytest.fixture
def admin_provider(trust: None, monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    provider = AsyncMock()
    provider.authenticate.return_value = ADMIN
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_ADMIN_AUTH_PROVIDER", "example")
    monkeypatch.setattr(plugin_registry, "get_admin_auth_provider", lambda _name: provider)
    return provider


async def _refused(token: str, headers: dict[str, str] | None = None) -> HTTPException:
    encoded = [(name.encode(), value.encode()) for name, value in (headers or {}).items()]
    request = Request({"type": "http", "headers": encoded})
    with pytest.raises(HTTPException) as error:
        await auth_dependencies.get_current_principal(
            request, HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        )
    return error.value


def _assert_never_quoted(caplog: pytest.LogCaptureFixture, refusal: BaseException | None) -> None:
    """No log record, and no log that later renders the refusal with its chain, shows the credential or error text.

    ``logging.Formatter`` is the plain one: it redacts nothing, so it shows what any handler could write.
    """
    plain = logging.Formatter()
    records = [f"{plain.format(record)} {record.__dict__}" for record in caplog.records]
    rendered = "\n".join([*records, *(traceback.format_exception(refusal) if refusal else ())])
    assert TOKEN not in rendered
    assert "introspection" not in rendered


def _event(caplog: pytest.LogCaptureFixture, event: str) -> dict:
    (record,) = [record for record in caplog.records if getattr(record, "event", None) == event]
    return record.data


@pytest.mark.protected_behavior("admin-provider-failure-never-logs-the-token")
@pytest.mark.parametrize(
    "failure, error_type",
    [(_caused(), "QuotedTokenError from ValueError"), (_in_context(), "QuotedTokenError")],
    ids=["cause", "context"],
)
async def test_an_admin_provider_failure_logs_the_provider_and_error_type_but_not_its_text(
    admin_provider, caplog, failure, error_type
):
    admin_provider.authenticate.side_effect = failure

    with caplog.at_level(logging.DEBUG):
        refusal = await _refused(TOKEN)

    assert (refusal.status_code, refusal.code) == (503, ErrorCode.ADMIN_PROVIDER_UNAVAILABLE)
    assert _event(caplog, "auth.admin_provider.failed") == {"provider": "example", "failure": f"raised {error_type}"}
    _assert_never_quoted(caplog, refusal)


async def test_an_admin_provider_result_is_never_logged(admin_provider, caplog):
    admin_provider.authenticate.return_value = {"access_token": TOKEN}

    with caplog.at_level(logging.DEBUG):
        refusal = await _refused(TOKEN)

    assert (refusal.status_code, refusal.code) == (503, ErrorCode.ADMIN_PROVIDER_UNAVAILABLE)
    assert _event(caplog, "auth.admin_provider.failed") == {
        "provider": "example",
        "failure": "returned dict, not a valid AuthPrincipal",
    }
    _assert_never_quoted(caplog, refusal)


@pytest.mark.parametrize("kind", ["admin", "machine"])
@pytest.mark.parametrize(
    "failure, status",
    [(lambda: jwt.InvalidTokenError(f"introspection of {TOKEN} failed"), 401), (_refusal_with_a_cause, 429)],
    ids=["invalid-token", "own-status"],
)
async def test_a_credential_a_provider_rejects_is_not_in_the_refusals_chain(
    trust, monkeypatch, caplog, kind, failure, status
):
    provider = AsyncMock(spec=["authenticate"])
    provider.authenticate.side_effect = failure()
    monkeypatch.setattr(config_settings.settings, f"AGENTFLOW_{kind.upper()}_AUTH_PROVIDER", "example")
    monkeypatch.setattr(plugin_registry, f"get_{kind}_auth_provider", lambda _name: provider)

    with caplog.at_level(logging.DEBUG):
        refusal = await _refused(TOKEN)

    assert refusal.status_code == status
    _assert_never_quoted(caplog, refusal)


async def test_a_tenant_mappers_own_refusal_keeps_its_status_without_its_cause(admin_provider, monkeypatch, caplog):
    admin_provider.authenticate.return_value = ADMIN.model_copy(update={"tenant_name": None})
    mapper = AsyncMock()
    mapper.resolve_tenant_mapping.side_effect = _refusal_with_a_cause()
    monkeypatch.setattr(plugin_registry, "get_tenant_mapping_provider", lambda _name: mapper)

    with caplog.at_level(logging.DEBUG):
        refusal = await _refused(TOKEN)

    assert refusal.status_code == 429
    _assert_never_quoted(caplog, refusal)


async def test_a_header_pyjwt_quotes_is_not_in_the_refusals_chain(trust, caplog):
    """PyJWT quotes an unknown ``crit`` entry, which the sender of an unverified token chooses."""
    with caplog.at_level(logging.DEBUG):
        refusal = await _refused(jwt.encode({"iss": SIGNER.issuer}, "k" * 32, headers={"crit": [TOKEN]}))

    assert (refusal.status_code, refusal.code) == (401, ErrorCode.USER_TOKEN_INVALID)
    _assert_never_quoted(caplog, refusal)


@pytest.mark.protected_behavior("tenant-mapper-failure-never-logs-the-token")
@pytest.mark.parametrize(
    "failure, status, event, error_type",
    [
        (_caused(), 403, "auth.tenant_override.verification_failed", "QuotedTokenError from ValueError"),
        (
            PluginProviderNotFoundError(kind="tenant_mapping", provider_id=TOKEN, available=()),
            503,
            "auth.tenant_override.provider_unavailable",
            "PluginProviderNotFoundError",
        ),
    ],
    ids=["failed", "unavailable"],
)
async def test_a_tenant_mapper_failure_logs_the_provider_and_error_type_but_not_its_text(
    admin_provider, monkeypatch, caplog, failure, status, event, error_type
):
    """AgentFlow itself hands a tenant mapper the bearer token, as ``metadata["source_token"]``."""
    mapper = AsyncMock()
    mapper.resolve_tenant_mapping.side_effect = failure
    monkeypatch.setattr(plugin_registry, "get_tenant_mapping_provider", lambda _name: mapper)

    with caplog.at_level(logging.DEBUG):
        refusal = await _refused(TOKEN, OVERRIDE_HEADERS)

    assert refusal.status_code == status
    assert _event(caplog, event) == {"provider": "example", "error_type": error_type}
    _assert_never_quoted(caplog, refusal)


@pytest.mark.parametrize(
    "tenant, headers, event",
    [
        (None, {}, "auth.tenant_mapping.failed"),
        (
            "control",
            {**OVERRIDE_HEADERS, "x-agentflow-scope-path": json.dumps([SCOPE])},
            "auth.scope_path.verification_failed",
        ),
    ],
    ids=["admin-tenant-mapper", "scope-resolver"],
)
@pytest.mark.parametrize(
    "failure, status, error_type",
    [
        (_caused(), 403, "QuotedTokenError from ValueError"),
        (
            PluginProviderNotFoundError(kind="example", provider_id=TOKEN, available=()),
            503,
            "PluginProviderNotFoundError",
        ),
    ],
    ids=["failed", "unavailable"],
)
async def test_an_extension_failure_logs_the_provider_and_error_type_but_not_its_text(
    admin_provider, monkeypatch, caplog, tenant, headers, event, failure, status, error_type
):
    admin_provider.authenticate.return_value = ADMIN.model_copy(update={"tenant_name": tenant})
    mapper, resolver = AsyncMock(), AsyncMock()
    mapper.resolve_tenant_mapping.side_effect = failure
    resolver.resolve_validated_scope_path.side_effect = failure
    monkeypatch.setattr(plugin_registry, "get_tenant_mapping_provider", lambda _name: mapper)
    monkeypatch.setattr(plugin_registry, "get_scope_resolver", lambda _name: resolver)

    with caplog.at_level(logging.DEBUG):
        refusal = await _refused(TOKEN, headers)

    assert refusal.status_code == status
    assert _event(caplog, event) == {"provider": "example", "failure": f"raised {error_type}"}
    _assert_never_quoted(caplog, refusal)


@pytest.mark.parametrize(
    "failure, refused, logged",
    [
        (
            _caused(),
            (503, ErrorCode.RUNTIME_SCOPE_UNAVAILABLE),
            {"auth.runtime_scope.verification_failed": "QuotedTokenError from ValueError"},
        ),
        (
            PluginProviderUnavailableError(f"introspection of {TOKEN} failed"),
            (503, ErrorCode.RUNTIME_SCOPE_UNAVAILABLE),
            {"auth.runtime_scope.provider_unavailable": "PluginProviderUnavailableError"},
        ),
        (ValueError(f"introspection of {TOKEN} failed"), (401, ErrorCode.RUNTIME_SCOPE_INVALID), {}),
    ],
    ids=["failed", "unavailable", "denied"],
)
async def test_a_runtime_scope_resolver_failure_logs_the_provider_and_error_type_but_not_its_text(
    trust, monkeypatch, caplog, failure, refused, logged
):
    resolver = AsyncMock()
    resolver.resolve_validated_scope_path.side_effect = failure
    monkeypatch.setattr(plugin_registry, "get_scope_resolver", lambda _name: resolver)

    with caplog.at_level(logging.DEBUG), pytest.raises(ApiError) as error:
        await auth_runtime_session._validate_runtime_snapshot_scope(
            runtime_principal={
                "provider": "example",
                "issuer": "https://identity.example",
                "subject": "person-1",
                "principalType": "user",
                "scopes": [],
            },
            runtime_provider="example",
            scope_path=[SCOPE],
        )

    assert (error.value.status_code, error.value.code) == refused
    assert {record.event: record.data for record in caplog.records} == {
        event: {"provider": "example", "error_type": error_type} for event, error_type in logged.items()
    }
    _assert_never_quoted(caplog, error.value)


@pytest.mark.protected_behavior("token-verifier-failure-never-logs-the-token")
@pytest.mark.parametrize(
    "claims, event, code",
    [
        (
            {"iss": SIGNER.issuer, "sub": "user-1"},
            "auth.user_token.verification_failed",
            ErrorCode.USER_VERIFICATION_UNAVAILABLE,
        ),
        (
            {"iss": SIGNER.issuer, "sub": "svc@clients", "gty": "client-credentials"},
            "auth.machine_token.verification_failed",
            ErrorCode.MACHINE_VERIFICATION_UNAVAILABLE,
        ),
        (
            {"iss": AUTH_SERVICE_ISSUER, "sub": "user-1"},
            "auth.service_token.verification_failed",
            ErrorCode.AUTH_SERVICE_VERIFICATION_UNAVAILABLE,
        ),
    ],
    ids=["user", "machine", "auth-service"],
)
@pytest.mark.parametrize("fetch_fails", [False, True], ids=["unknown-key", "unreachable-keys"])
async def test_a_verifier_failure_logs_the_issuer_and_error_type_but_nothing_from_the_token(
    trust, monkeypatch, caplog, claims, event, code, fetch_fails
):
    """PyJWT quotes the token's ``kid`` in its error, and the sender of an unverified token chooses the ``kid``."""

    async def unreachable(_url: str) -> dict:
        raise httpx.ConnectTimeout(f"introspection of {TOKEN} timed out")

    if fetch_fails:
        monkeypatch.setattr(auth_trust, "fetch_jwks", unreachable)
    token = jwt.encode({"aud": AUDIENCE, **claims}, "k" * 32, algorithm="HS256", headers={"kid": TOKEN})

    with caplog.at_level(logging.DEBUG):
        refusal = await _refused(token)

    assert (refusal.status_code, refusal.code) == (503, code)
    assert _event(caplog, event) == {
        "issuer": claims["iss"],
        "error_type": "PyJWKClientConnectionError from ConnectTimeout" if fetch_fails else "PyJWKClientError",
    }
    _assert_never_quoted(caplog, refusal)


def _unavailable() -> Exception:
    return PluginProviderUnavailableError(f"introspection of {TOKEN} failed")


def _not_registered() -> Exception:
    return PluginProviderNotFoundError(kind="example", provider_id=TOKEN, available=())


@pytest.mark.protected_behavior("runtime-auth-provider-failure-never-logs-the-token")
@pytest.mark.parametrize(
    "failure, refused, logged",
    [
        (
            _caused,
            (401, ErrorCode.AUTH_CHECK_REJECTED),
            ("WARNING", "runtime_auth.authenticate.failed", "QuotedTokenError from ValueError"),
        ),
        (
            lambda: RuntimeError(f"introspection of {TOKEN} failed"),
            (401, ErrorCode.AUTH_CHECK_REJECTED),
            ("WARNING", "runtime_auth.authenticate.rejected", "RuntimeError"),
        ),
        (
            lambda: RuntimeError(f"introspection of {TOKEN} failed: the provider is not configured"),
            (503, ErrorCode.RUNTIME_PROVIDER_UNAVAILABLE),
            ("ERROR", "runtime_auth.provider.config_failed", "RuntimeError"),
        ),
        (
            _unavailable,
            (503, ErrorCode.AUTH_DEPENDENCY_UNAVAILABLE),
            ("WARNING", "runtime_auth.authenticate.rejected", "PluginProviderUnavailableError"),
        ),
        (_refusal_with_a_cause, (429, None), None),
    ],
    ids=["failed", "rejected", "misconfigured", "unavailable", "own-status"],
)
async def test_a_runtime_auth_provider_failure_logs_the_provider_and_error_type_but_not_its_text(
    monkeypatch, caplog, failure, refused, logged
):
    """The runtime auth provider is handed the caller's token."""
    provider = AsyncMock(spec=["authenticate"])
    provider.authenticate.side_effect = failure()
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_RUNTIME_AUTH_PROVIDER", "example")
    monkeypatch.setattr(plugin_registry, "get_runtime_auth_provider", lambda _name: provider)

    with caplog.at_level(logging.DEBUG), pytest.raises(HTTPException) as error:
        await runtime_auth._authenticate_runtime_principal(
            request=Request({"type": "http", "headers": []}),
            body=runtime_auth.RuntimeAuthExchangeRequest(token=TOKEN),
            metadata={},
        )

    assert (error.value.status_code, getattr(error.value, "code", None)) == refused
    assert [(record.levelname, record.event, record.data) for record in caplog.records if hasattr(record, "event")] == (
        [(logged[0], logged[1], {"provider": "example", "error_type": logged[2]})] if logged else []
    )
    _assert_never_quoted(caplog, error.value)


@pytest.mark.protected_behavior("runtime-session-extension-failure-never-logs-the-token")
@pytest.mark.parametrize(
    "fails, failure, scoped, status, event, error_type",
    [
        ("mapper", _caused, True, 503, "runtime_session.tenant_mapping_failed", "QuotedTokenError from ValueError"),
        ("mapper", _caused, False, None, "runtime_session.tenant_mapping.fallback", "QuotedTokenError from ValueError"),
        (
            "mapper",
            _unavailable,
            True,
            503,
            "runtime_session.tenant_mapping.provider_unavailable",
            "PluginProviderUnavailableError",
        ),
        (
            "mapper",
            _not_registered,
            True,
            503,
            "runtime_session.tenant_mapping.provider_missing",
            "PluginProviderNotFoundError",
        ),
        (
            "mapper",
            _not_registered,
            False,
            None,
            "runtime_session.tenant_mapping.provider_not_configured",
            "PluginProviderNotFoundError",
        ),
        ("resolver", _caused, True, 503, "runtime_session.scope.resolve_failed", "QuotedTokenError from ValueError"),
        (
            "resolver",
            _not_registered,
            True,
            503,
            "runtime_session.scope_resolver.not_configured",
            "PluginProviderNotFoundError",
        ),
        (
            "resolver",
            lambda: ValueError(f"introspection of {TOKEN} failed"),
            True,
            400,
            "runtime_session.scope.validation_failed",
            "ValueError",
        ),
        (
            "resolver",
            _unavailable,
            True,
            503,
            "runtime_session.scope_resolver.unavailable",
            "PluginProviderUnavailableError",
        ),
    ],
    ids=[
        "mapper-failed",
        "mapper-fallback",
        "mapper-unavailable",
        "mapper-missing",
        "mapper-not-configured",
        "resolver-failed",
        "resolver-not-configured",
        "resolver-denied",
        "resolver-unavailable",
    ],
)
async def test_a_runtime_session_extension_failure_logs_the_provider_and_error_type_but_not_its_text(
    trust, monkeypatch, caplog, fails, failure, scoped, status, event, error_type
):
    """Launching and refreshing a runtime session both resolve its context here; the principal can carry the token."""
    scope = ScopeRef(provider="example", scope_type="product", scope_id="one")
    mapper, resolver = AsyncMock(), AsyncMock()
    mapper.resolve_tenant_mapping.return_value = TenantMapping(provider="example", scope=scope, tenant_name="control")
    (mapper.resolve_tenant_mapping if fails == "mapper" else resolver.resolve_scope_path).side_effect = failure()
    monkeypatch.setattr(plugin_registry, "get_tenant_mapping_provider", lambda _name: mapper)
    monkeypatch.setattr(plugin_registry, "get_scope_resolver", lambda _name: resolver)

    async def prepared(*, tenant_name, **_context):
        return None, tenant_budget_context(tenant_name)

    monkeypatch.setattr(runtime_sessions, "prepare_runtime_context", prepared)
    refusal: RuntimeSessionError | None = None
    with caplog.at_level(logging.DEBUG):
        try:
            resolved = await runtime_sessions.resolve_runtime_context(
                principal=ADMIN, requested_scope=scope if scoped else None, effective_service=AsyncMock()
            )
        except RuntimeSessionError as error:
            refusal = error

    if status is None:
        assert refusal is None and resolved[0] == "control"
    else:
        assert refusal is not None and refusal.status_code == status
    assert _event(caplog, event) == {"provider": "example", "error_type": error_type}
    _assert_never_quoted(caplog, refusal)


@pytest.mark.protected_behavior("runtime-session-budget-failure-never-logs-the-token")
@pytest.mark.parametrize(
    "extension",
    ["get_budget_primary_context_provider", "get_budget_guardrail_identity_contributor"],
    ids=["primary-context", "guardrail-identity"],
)
async def test_a_runtime_session_budget_failure_logs_the_error_type_but_not_its_text(monkeypatch, caplog, extension):
    """Both budget extensions receive the principal, which can carry the token, at launch and at refresh."""

    async def failing(**_arguments):
        raise _caused()

    monkeypatch.setattr(contributed_context, extension, lambda: failing)
    with caplog.at_level(logging.DEBUG), pytest.raises(RuntimeSessionError) as refusal:
        await runtime_sessions.prepare_runtime_context(
            principal=ADMIN, tenant_name="control", scope_path=None, effective_service=AsyncMock()
        )

    assert refusal.value.status_code == 503
    event = "runtime_session.budget_context.resolve_failed"
    assert [record.levelname for record in caplog.records if getattr(record, "event", None) == event] == ["ERROR"]
    assert _event(caplog, event) == {"error_type": "QuotedTokenError from ValueError"}
    _assert_never_quoted(caplog, refusal.value)
