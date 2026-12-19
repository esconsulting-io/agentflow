import argparse

import httpx
import pytest

from scripts.eval import auth as run_module


class _FakeMintResponse:
    status_code = 200
    text = ""

    @staticmethod
    def json() -> dict:
        return {"access_token": "token-123"}


class _FakeMintClient:
    def __init__(self) -> None:
        self.last_post: dict | None = None

    async def post(self, url: str, **kwargs):
        # Accept either `json=` (json encoding) or `data=` (form encoding);
        # whichever caller used, surface the body under the key actually sent
        # so tests can assert wire-format choice.
        body = kwargs.get("json") if "json" in kwargs else kwargs.get("data")
        encoding = "json" if "json" in kwargs else "form"
        self.last_post = {
            "url": url,
            "body": body,
            "encoding": encoding,
            "headers": kwargs.get("headers"),
            "timeout": kwargs.get("timeout"),
        }
        return _FakeMintResponse()


_TOKEN_URL = "https://auth.example.com/oauth/token"


async def test_mint_m2m_token_form_encoded_omits_optional_fields():
    client = _FakeMintClient()

    token = await run_module._mint_m2m_token(
        client,
        token_url=_TOKEN_URL,
        client_id="cid",
        client_secret="secret",
        audience="https://agent.example.com",
    )

    assert token == "token-123"
    assert client.last_post is not None
    assert client.last_post["encoding"] == "form"
    body = client.last_post["body"]
    assert body["grant_type"] == "client_credentials"
    assert "scope" not in body
    assert "tenant" not in body


async def test_mint_m2m_token_form_encoded_forwards_scope():
    client = _FakeMintClient()

    await run_module._mint_m2m_token(
        client,
        token_url=_TOKEN_URL,
        client_id="cid",
        client_secret="secret",
        audience="https://agent.example.com",
        scope="agentflow:evals:agents agentflow:evals:chat",
    )

    assert client.last_post is not None
    assert client.last_post["body"]["scope"] == "agentflow:evals:agents agentflow:evals:chat"


async def test_mint_m2m_token_json_encoding_includes_extra_payload():
    client = _FakeMintClient()

    await run_module._mint_m2m_token(
        client,
        token_url=_TOKEN_URL,
        client_id="cid",
        client_secret="secret",
        audience="https://agent.example.com",
        extra_payload={"tenant": "contoso"},
        encoding="json",
    )

    assert client.last_post is not None
    assert client.last_post["encoding"] == "json"
    assert client.last_post["body"]["tenant"] == "contoso"


async def test_mint_m2m_token_raises_on_non_200():
    class _ErrorResponse:
        status_code = 401
        text = "unauthorized"

        @staticmethod
        def json() -> dict:
            return {}

    class _ErrorClient:
        async def post(self, url: str, **kwargs):
            return _ErrorResponse()

    with pytest.raises(ValueError, match="HTTP 401"):
        await run_module._mint_m2m_token(
            _ErrorClient(),
            token_url=_TOKEN_URL,
            client_id="cid",
            client_secret="secret",
            audience="aud",
        )


async def test_mint_m2m_token_raises_on_httpx_error():
    class _RaisingClient:
        async def post(self, url: str, **kwargs):
            raise httpx.ConnectError("dns failure")

    with pytest.raises(ValueError, match="dns failure"):
        await run_module._mint_m2m_token(
            _RaisingClient(),
            token_url=_TOKEN_URL,
            client_id="cid",
            client_secret="secret",
            audience="aud",
        )


async def test_mint_m2m_token_raises_when_access_token_missing():
    class _NoTokenResponse:
        status_code = 200
        text = ""

        @staticmethod
        def json() -> dict:
            return {"id_token": "irrelevant"}

    class _NoTokenClient:
        async def post(self, url: str, **kwargs):
            return _NoTokenResponse()

    with pytest.raises(ValueError, match="missing access_token"):
        await run_module._mint_m2m_token(
            _NoTokenClient(),
            token_url=_TOKEN_URL,
            client_id="cid",
            client_secret="secret",
            audience="aud",
        )


_ALL_M2M_ENV = (
    "EVAL_AUTH_MODE",
    "EVAL_AUTH_TOKEN",
    "BEARER_TOKEN",
    "EVAL_M2M_TOKEN",
    "EVAL_M2M_TOKEN_URL",
    "EVAL_M2M_TOKEN_ENCODING",
    "EVAL_M2M_CLIENT_ID",
    "EVAL_M2M_CLIENT_SECRET",
    "EVAL_M2M_AUDIENCE",
    "EVAL_M2M_SCOPE",
    "EVAL_M2M_TENANT",
    "EVAL_M2M_USER_ID",
    "EVAL_M2M_TENANT_PARAM_NAME",
    "AGENTFLOW_M2M_AUTH0_DOMAIN",
    "AGENTFLOW_M2M_AUTH0_CLIENT_ID",
    "AGENTFLOW_M2M_AUTH0_CLIENT_SECRET",
    "AGENTFLOW_M2M_AUTH0_AUDIENCE",
    "AGENTFLOW_M2M_TENANT_PARAM_NAME",
    "AUTH0_M2M_TOKEN_URL",
    "AUTH0_M2M_ISSUER",
    "AUTH0_M2M_DOMAIN",
    "AUTH0_M2M_CLIENT_ID",
    "AUTH0_M2M_CLIENT_SECRET",
    "AUTH0_M2M_AUDIENCE",
    "AUTH0_M2M_REQUIRED_SCOPE",
    "AUTH0_ISSUER",
    "AUTH0_DOMAIN",
    "AUTH0_CLIENT_ID",
    "AUTH0_CLIENT_SECRET",
    "AUTH0_AUDIENCE",
)


@pytest.fixture
def m2m_env(monkeypatch):
    for key in _ALL_M2M_ENV:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("EVAL_M2M_TENANT", "contoso")
    monkeypatch.setenv("EVAL_M2M_USER_ID", "svc-evals")
    return monkeypatch


async def test_canonical_eval_m2m_env_mints_rfc6749_form_without_provider_extras(m2m_env, capsys):
    m2m_env.setenv("EVAL_M2M_TOKEN_URL", "https://idp.example.com/realms/acme/protocol/openid-connect/token")
    m2m_env.setenv("EVAL_M2M_CLIENT_ID", "cid")
    m2m_env.setenv("EVAL_M2M_CLIENT_SECRET", "secret")
    client = _FakeMintClient()

    auth = await run_module._resolve_eval_auth(client, argparse.Namespace(auth_mode="auto"))

    assert auth.mode == "m2m"
    assert auth.token == "token-123"
    assert auth.headers == {"x-agentflow-tenant": "contoso", "x-agentflow-user-id": "svc-evals"}
    assert client.last_post is not None
    assert client.last_post["url"] == "https://idp.example.com/realms/acme/protocol/openid-connect/token"
    assert client.last_post["encoding"] == "form"
    assert client.last_post["body"] == {
        "grant_type": "client_credentials",
        "client_id": "cid",
        "client_secret": "secret",
    }
    assert capsys.readouterr().err == ""


async def test_canonical_tenant_param_and_json_encoding_reproduce_the_tenant_scoped_grant(m2m_env):
    m2m_env.setenv("EVAL_M2M_TOKEN_URL", "https://tenant.example.com/oauth/token")
    m2m_env.setenv("EVAL_M2M_TOKEN_ENCODING", "json")
    m2m_env.setenv("EVAL_M2M_TENANT_PARAM_NAME", "tenant")
    m2m_env.setenv("EVAL_M2M_CLIENT_ID", "cid")
    m2m_env.setenv("EVAL_M2M_CLIENT_SECRET", "secret")
    m2m_env.setenv("EVAL_M2M_AUDIENCE", "https://api.example.com")
    m2m_env.setenv("EVAL_M2M_SCOPE", "agentflow:evals:agents")
    client = _FakeMintClient()

    await run_module._resolve_eval_auth(client, argparse.Namespace(auth_mode="m2m"))

    assert client.last_post is not None
    assert client.last_post["encoding"] == "json"
    assert client.last_post["body"] == {
        "grant_type": "client_credentials",
        "client_id": "cid",
        "client_secret": "secret",
        "audience": "https://api.example.com",
        "scope": "agentflow:evals:agents",
        "tenant": "contoso",
    }


async def test_legacy_domain_env_keeps_its_grant_and_warns(m2m_env, capsys):
    m2m_env.setenv("AGENTFLOW_M2M_AUTH0_DOMAIN", "tenant.example.com")
    m2m_env.setenv("AGENTFLOW_M2M_AUTH0_CLIENT_ID", "cid")
    m2m_env.setenv("AGENTFLOW_M2M_AUTH0_CLIENT_SECRET", "secret")
    m2m_env.setenv("AGENTFLOW_M2M_AUTH0_AUDIENCE", "https://api.example.com")
    client = _FakeMintClient()

    auth = await run_module._resolve_eval_auth(client, argparse.Namespace(auth_mode="auto"))

    assert auth.mode == "m2m"
    assert client.last_post is not None
    assert client.last_post["url"] == "https://tenant.example.com/oauth/token"
    assert client.last_post["encoding"] == "json"
    assert client.last_post["body"] == {
        "grant_type": "client_credentials",
        "client_id": "cid",
        "client_secret": "secret",
        "audience": "https://api.example.com",
        "tenant": "contoso",
    }
    warning = capsys.readouterr().err
    assert warning.count("WARNING: deprecated eval M2M auth variables in use") == 1
    assert "AGENTFLOW_M2M_AUTH0_DOMAIN (use EVAL_M2M_TOKEN_URL)" in warning
    assert "AGENTFLOW_M2M_AUTH0_CLIENT_SECRET (use EVAL_M2M_CLIENT_SECRET)" in warning


async def test_legacy_issuer_env_derives_form_encoded_token_url(m2m_env, capsys):
    m2m_env.setenv("AUTH0_M2M_ISSUER", "https://tenant.example.com/")
    m2m_env.setenv("EVAL_M2M_CLIENT_ID", "cid")
    m2m_env.setenv("EVAL_M2M_CLIENT_SECRET", "secret")
    client = _FakeMintClient()

    await run_module._resolve_eval_auth(client, argparse.Namespace(auth_mode="m2m"))

    assert client.last_post is not None
    assert client.last_post["url"] == "https://tenant.example.com/oauth/token"
    assert client.last_post["encoding"] == "form"
    assert "AUTH0_M2M_ISSUER (use EVAL_M2M_TOKEN_URL)" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("canonical", "legacy"),
    [
        ("EVAL_M2M_TOKEN_URL", "AGENTFLOW_M2M_AUTH0_DOMAIN"),
        ("EVAL_M2M_TOKEN_URL", "AUTH0_ISSUER"),
        ("EVAL_M2M_CLIENT_ID", "AGENTFLOW_M2M_AUTH0_CLIENT_ID"),
        ("EVAL_M2M_CLIENT_SECRET", "AUTH0_CLIENT_SECRET"),
        ("EVAL_M2M_AUDIENCE", "AUTH0_M2M_AUDIENCE"),
        ("EVAL_M2M_SCOPE", "AUTH0_M2M_REQUIRED_SCOPE"),
        ("EVAL_M2M_TENANT_PARAM_NAME", "AGENTFLOW_M2M_TENANT_PARAM_NAME"),
    ],
)
async def test_canonical_and_legacy_names_together_fail_naming_both(m2m_env, canonical, legacy):
    m2m_env.setenv(canonical, "https://same.example.com")
    m2m_env.setenv(legacy, "https://same.example.com")
    client = _FakeMintClient()

    with pytest.raises(ValueError, match=f"both canonical and deprecated names: {canonical} and {legacy}\\."):
        await run_module._resolve_eval_auth(client, argparse.Namespace(auth_mode="auto"))

    assert client.last_post is None


async def test_user_mode_ignores_m2m_variables(m2m_env):
    m2m_env.setenv("EVAL_M2M_TOKEN_URL", "https://idp.example.com/token")
    m2m_env.setenv("AUTH0_DOMAIN", "tenant.example.com")
    m2m_env.setenv("EVAL_AUTH_TOKEN", "user-token")

    auth = await run_module._resolve_eval_auth(_FakeMintClient(), argparse.Namespace(auth_mode="user"))

    assert auth == run_module.EvalRequestAuth(mode="user", token="user-token")


async def test_unknown_token_encoding_fails(m2m_env):
    m2m_env.setenv("EVAL_M2M_TOKEN_URL", "https://idp.example.com/token")
    m2m_env.setenv("EVAL_M2M_TOKEN_ENCODING", "JSON")

    with pytest.raises(ValueError, match="EVAL_M2M_TOKEN_ENCODING must be 'form' or 'json', not 'JSON'"):
        await run_module._resolve_eval_auth(_FakeMintClient(), argparse.Namespace(auth_mode="m2m"))


async def test_missing_minting_config_hint_is_provider_neutral(m2m_env):
    with pytest.raises(ValueError) as excinfo:
        await run_module._resolve_eval_auth(_FakeMintClient(), argparse.Namespace(auth_mode="m2m"))

    message = str(excinfo.value)
    assert message.startswith("M2M auth mode requires: token_url, client_id, client_secret.")
    assert "auth0" not in message.lower()


async def test_pre_minted_token_is_not_blocked_by_unused_minting_variables(m2m_env, capsys):
    m2m_env.setenv("EVAL_M2M_TOKEN", "pre-minted")
    m2m_env.setenv("EVAL_M2M_SCOPE", "agentflow:evals:chat")
    m2m_env.setenv("AUTH0_M2M_REQUIRED_SCOPE", "agentflow:m2m")
    m2m_env.setenv("EVAL_M2M_TOKEN_ENCODING", "unsupported")

    auth = await run_module._resolve_eval_auth(_FakeMintClient(), argparse.Namespace(auth_mode="m2m"))

    assert auth.token == "pre-minted"
    assert capsys.readouterr().err == ""
