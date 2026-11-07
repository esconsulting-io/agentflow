import httpx
import pytest

from framework.services.bedrock_llm import (
    BEDROCK_AUTH_MODE_API_KEY,
    BedrockCredentialPayload,
    BedrockModelDiscovery,
    BedrockModelDiscoveryError,
    _is_supported_bedrock_model,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("model_id", "expected"),
    [
        ("bedrock/amazon.titan-embed-text-v2:0", True),
        ("bedrock/anthropic.claude-3-5-haiku-20241022-v1:0", True),
        ("openai/text-embedding-3-small", False),
    ],
)
def test_bedrock_discovery_accepts_supported_embedding_and_chat_models(model_id: str, expected: bool) -> None:
    assert _is_supported_bedrock_model(model_id) is expected


@pytest.mark.asyncio
async def test_bedrock_api_key_inventory_failure_is_typed_as_upstream_error(monkeypatch) -> None:
    response = httpx.Response(
        503,
        request=httpx.Request("GET", "https://bedrock-mantle.us-west-2.api.aws/v1/models"),
    )

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, *_args, **_kwargs):
            return response

    discovery = BedrockModelDiscovery()
    credentials = BedrockCredentialPayload(
        auth_mode=BEDROCK_AUTH_MODE_API_KEY,
        aws_region="us-west-2",
        api_key="test-key",
    )

    with monkeypatch.context() as scoped:
        scoped.setattr("framework.services.bedrock_llm.httpx.AsyncClient", lambda **_kwargs: Client())
        with pytest.raises(BedrockModelDiscoveryError, match="HTTP 503") as raised:
            await discovery.discover_from_payload(credentials)

    assert raised.value.status_code == 502


@pytest.mark.asyncio
async def test_bedrock_api_key_transport_timeout_is_gateway_timeout(monkeypatch) -> None:
    class TimedOutClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def get(self, *_args, **_kwargs):
            raise httpx.ReadTimeout("timed out")

    monkeypatch.setattr("framework.services.bedrock_llm.httpx.AsyncClient", lambda **_kwargs: TimedOutClient())
    credentials = BedrockCredentialPayload(auth_mode=BEDROCK_AUTH_MODE_API_KEY, aws_region="us-west-2", api_key="key")

    with pytest.raises(BedrockModelDiscoveryError, match="timed out") as exc_info:
        await BedrockModelDiscovery()._discover_bedrock_api_key_models(credentials)

    assert exc_info.value.status_code == 504
