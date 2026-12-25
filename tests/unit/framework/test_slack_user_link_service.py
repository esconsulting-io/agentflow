from __future__ import annotations

import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit
import uuid

import pytest

from agentflow_core.database.connection import get_current_tenant
from agentflow_core.slack import user_links as service_module
from agentflow_core.slack.slack_integration_service import SlackIntegrationService
from agentflow_core.slack.user_links import (
    SLACK_OPENID_SCOPES,
    SlackUserLinkRedirectUriError,
    SlackUserLinkService,
    SlackUserLinkStateError,
    SlackUserLinkVerificationError,
    _ConsumedSlackUserLinkState,
    _openid_access_token_hash,
    _sha256_hex,
    validate_slack_user_link_redirect_uri,
)
from tests.fixtures.principals import canonical_test_user_id

PRINCIPAL_ID = canonical_test_user_id("auth0|alice")
REDIRECT_URI = "https://app.example.com/settings/slack/user-callback"
WORKSPACE_BOT_ID = uuid.uuid4()


class _Result:
    def __init__(self, *, row=None, scalars=None):
        self._row = row
        self._scalars = scalars or []

    def one_or_none(self):
        return self._row

    def scalar_one_or_none(self):
        return self._row

    def scalars(self):
        return self

    def all(self):
        return self._scalars


class _Session:
    def __init__(self, results: list[_Result] | None = None):
        self.results = list(results or [])
        self.statements = []
        self.added = []
        self.commits = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def execute(self, statement):
        self.statements.append(statement)
        return self.results.pop(0) if self.results else _Result()

    def add(self, value):
        self.added.append(value)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        return None

    async def refresh(self, _value):
        return None

    async def flush(self):
        return None

    @contextlib.asynccontextmanager
    async def begin(self):
        # An owned transaction commits on clean exit; a raise rolls it back without committing.
        try:
            yield self
        except BaseException:
            await self.rollback()
            raise
        await self.commit()


class _Database:
    def __init__(self, session: _Session):
        self._session = session

    def async_session_factory(self):
        return self._session


def _bind_database(service: SlackUserLinkService, session: _Session) -> None:
    @contextlib.asynccontextmanager
    async def database_for_tenant(tenant_id: str):
        assert tenant_id == "tenant-a"
        yield _Database(session)

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]


def test_redirect_uri_requires_exact_allowlist_match(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_module.settings, "SLACK_USER_LINK_REDIRECT_URIS", REDIRECT_URI)
    assert validate_slack_user_link_redirect_uri(REDIRECT_URI) == REDIRECT_URI

    with pytest.raises(SlackUserLinkRedirectUriError, match="not allowlisted"):
        validate_slack_user_link_redirect_uri(f"{REDIRECT_URI}/attacker")


async def test_admin_bot_install_rejects_openid_scopes(monkeypatch: pytest.MonkeyPatch) -> None:
    integration_service = SlackIntegrationService()

    async def credentials(**_kwargs):
        return SimpleNamespace(client_id="123.client")

    async def bot(**_kwargs):
        return SimpleNamespace(bot_scopes=["chat:write"])

    monkeypatch.setattr(integration_service, "get_app_credentials", credentials)
    monkeypatch.setattr(integration_service, "require_bot", bot)
    monkeypatch.setattr(service_module.settings, "SLACK_USER_SCOPES", "openid,profile,email")

    with pytest.raises(ValueError, match="separate Slack user-linking"):
        await integration_service.build_oauth_authorize_url(tenant_id="tenant-a", state="state")


async def test_start_uses_separate_openid_scopes_pkce_and_hashed_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_module.settings, "SLACK_USER_LINK_REDIRECT_URIS", REDIRECT_URI)
    monkeypatch.setattr(
        service_module,
        "get_encryption_service",
        lambda: SimpleNamespace(encrypt=lambda value: f"encrypted:{value}"),
    )

    class FakeIntegrationService:
        async def get_app_credentials(self, **_kwargs):
            return SimpleNamespace(client_id="123.client", client_secret="secret")

    async def resolve_bot(**_kwargs):
        return WORKSPACE_BOT_ID

    def integration_service(bot_id):
        assert bot_id == WORKSPACE_BOT_ID
        return FakeIntegrationService()

    monkeypatch.setattr(service_module, "resolve_workspace_slack_bot_id", resolve_bot)
    monkeypatch.setattr(service_module, "get_slack_integration_service", integration_service)
    session = _Session()
    service = SlackUserLinkService()
    _bind_database(service, session)

    result = await service.start(
        tenant_id="tenant-a",
        principal_id=PRINCIPAL_ID,
        slack_team_id="T123",
        redirect_uri=REDIRECT_URI,
    )

    query = parse_qs(urlsplit(result.authorization_url).query)
    assert query["scope"] == [SLACK_OPENID_SCOPES]
    assert query["team"] == ["T123"]
    assert query["code_challenge_method"] == ["S256"]
    assert "user_scope" not in query
    assert session.commits == 1
    assert len(session.added) == 1
    persisted = session.added[0]
    assert persisted.bot_id == WORKSPACE_BOT_ID
    assert persisted.state_hash == _sha256_hex(result.state)
    assert persisted.state_hash != result.state


async def test_consume_state_is_atomic_and_bound_to_every_identity_dimension(monkeypatch: pytest.MonkeyPatch) -> None:
    row = SimpleNamespace(
        bot_id=WORKSPACE_BOT_ID,
        redirect_uri=REDIRECT_URI,
        payload={"expected_slack_team_id": "T123", "nonce_hash": "n" * 64, "encrypted_code_verifier": "ciphertext"},
    )
    session = _Session([_Result(row=row), _Result(row=None)])
    service = SlackUserLinkService()
    _bind_database(service, session)
    monkeypatch.setattr(
        service_module,
        "get_encryption_service",
        lambda: SimpleNamespace(decrypt=lambda value: "verifier" if value == "ciphertext" else None),
    )

    consumed = await service._consume_state(
        tenant_id="tenant-a",
        principal_id=PRINCIPAL_ID,
        state="one-time-state",
        redirect_uri=REDIRECT_URI,
    )
    assert consumed.code_verifier == "verifier"

    # The tenant dimension is the database itself: _bind_database only serves tenant-a's.
    compiled = str(session.statements[0].compile(compile_kwargs={"literal_binds": False}))
    for required_column in (
        "state_hash",
        "flow_kind",
        "payload",
        "user_id",
        "redirect_uri",
        "expires_at",
        "consumed_at IS NULL",
    ):
        assert required_column in compiled
    assert compiled.lstrip().startswith("UPDATE oauth_flow_states")

    with pytest.raises(SlackUserLinkStateError, match="already used"):
        await service._consume_state(
            tenant_id="tenant-a",
            principal_id=PRINCIPAL_ID,
            state="one-time-state",
            redirect_uri=REDIRECT_URI,
        )


async def test_link_state_database_is_the_named_tenants_own(monkeypatch: pytest.MonkeyPatch) -> None:
    # Slack link states carry no tenant filter: isolation is the database _database_for_tenant opens.
    databases = {"tenant-a": object(), "tenant-b": object()}

    async def get_database():
        return databases[get_current_tenant()]

    monkeypatch.setattr(service_module, "get_database", get_database)
    service = SlackUserLinkService()
    async with service._database_for_tenant("tenant-a") as db_a, service._database_for_tenant("tenant-b") as db_b:
        assert db_a is databases["tenant-a"]
        assert db_b is databases["tenant-b"]
    assert get_current_tenant() is None


def test_oidc_identity_requires_matching_signed_and_userinfo_subjects() -> None:
    claims = {
        "sub": "U123",
        "https://slack.com/user_id": "U123",
        "https://slack.com/team_id": "T123",
    }
    userinfo = {
        "ok": True,
        "sub": "U999",
        "https://slack.com/user_id": "U999",
        "https://slack.com/team_id": "T123",
    }
    with pytest.raises(SlackUserLinkVerificationError, match="do not match"):
        SlackUserLinkService._require_consistent_identity(id_claims=claims, userinfo=userinfo)


async def test_id_token_verification_pins_slack_issuer_audience_nonce_and_access_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    access_token = "access-token"
    nonce = "nonce"
    decode_arguments = {}

    def decode(token, key, **kwargs):
        decode_arguments.update({"token": token, "key": key, **kwargs})
        return {
            "iss": "https://slack.com",
            "sub": "U123",
            "aud": "123.client",
            "exp": 1_900_000_000,
            "iat": 1_800_000_000,
            "nonce": nonce,
            "at_hash": _openid_access_token_hash(access_token),
            "https://slack.com/user_id": "U123",
            "https://slack.com/team_id": "T123",
        }

    monkeypatch.setattr(
        service_module,
        "slack_jwks",
        SimpleNamespace(signing_key=AsyncMock(return_value=SimpleNamespace(key="signing-key"))),
    )
    monkeypatch.setattr(service_module.jwt, "decode", decode)

    claims = await SlackUserLinkService()._verify_id_token(
        id_token="signed-id-token",
        access_token=access_token,
        client_id="123.client",
        nonce_hash=_sha256_hex(nonce),
    )

    assert claims["sub"] == "U123"
    assert decode_arguments["algorithms"] == ["RS256"]
    assert decode_arguments["audience"] == "123.client"
    assert decode_arguments["issuer"] == "https://slack.com"
    assert set(decode_arguments["options"]["require"]) == {
        "iss",
        "sub",
        "aud",
        "exp",
        "iat",
        "nonce",
        "at_hash",
    }


async def test_complete_rejects_workspace_mismatch_before_persistence(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_module.settings, "SLACK_USER_LINK_REDIRECT_URIS", REDIRECT_URI)

    class FakeIntegrationService:
        async def get_app_credentials(self, **_kwargs):
            return SimpleNamespace(client_id="123.client", client_secret="secret")

    monkeypatch.setattr(service_module, "get_slack_integration_service", lambda _bot_id: FakeIntegrationService())
    service = SlackUserLinkService()

    async def consume(**_kwargs):
        return _ConsumedSlackUserLinkState(
            bot_id=WORKSPACE_BOT_ID,
            expected_slack_team_id="T123",
            redirect_uri=REDIRECT_URI,
            nonce_hash="n" * 64,
            code_verifier="verifier",
        )

    async def exchange(**_kwargs):
        return service_module.VerifiedSlackIdentity(slack_team_id="T999", slack_user_id="U123")

    async def establish(**_kwargs):
        raise AssertionError("mismatched workspace must not reach persistence")

    monkeypatch.setattr(service, "_consume_state", consume)
    monkeypatch.setattr(service, "_exchange_and_verify_identity", exchange)
    monkeypatch.setattr(service, "_establish_link", establish)

    with pytest.raises(SlackUserLinkVerificationError, match="different workspace"):
        await service.complete(
            tenant_id="tenant-a",
            principal_id=PRINCIPAL_ID,
            code="code",
            state="state",
            redirect_uri=REDIRECT_URI,
        )


def test_access_token_hash_matches_oidc_rs256_half_hash_contract() -> None:
    assert _openid_access_token_hash("access-token") == "Pxa-1wifRlPl7yG_0oJNfw"
