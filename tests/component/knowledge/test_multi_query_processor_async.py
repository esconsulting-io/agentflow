import json
import types

import pytest

# Mark all tests in this module
pytestmark = [
    pytest.mark.core,
    pytest.mark.mock_only,
    pytest.mark.slow,
    pytest.mark.streaming,
]


class FakeChoice:
    def __init__(self, content: str):
        self.message = types.SimpleNamespace(content=content)


class FakeCompletion:
    def __init__(self, content: str):
        self.choices = [FakeChoice(content)]


class FakeLLMService:
    async def create_chat_completion(self, messages, model, temperature, **kwargs):
        # MultiQueryProcessor constrains the model with a strict JSON-schema
        # response_format; the parser expects {"queries": [...]}.
        return FakeCompletion(json.dumps({"queries": ["Alt one", "Alt two", "Alt three"]}))


@pytest.mark.asyncio
async def test_multi_query_processor_generates_queries():
    from framework.knowledge.query_processors.base import QueryProcessorConfig
    from framework.knowledge.query_processors.multi_query import MultiQueryProcessor

    # Build processor with fake llm
    cfg = QueryProcessorConfig(
        enabled=True,
        parallel=True,
        priority=50,
        config={"num_queries": 2, "include_original": True},
    )
    mqp = MultiQueryProcessor(llm_service=FakeLLMService(), config=cfg)

    result = await mqp.process_query("What is ML?")
    # Should include original + 2 variants
    assert len(result.queries) == 3
    assert result.queries[0] == "What is ML?"
    assert "Alt one" in result.queries[1]
