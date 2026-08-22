import pytest

from framework.services.bedrock_llm import _is_supported_bedrock_model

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
