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
