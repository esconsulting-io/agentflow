import pytest
import asyncio
from types import SimpleNamespace


@pytest.mark.unit
@pytest.mark.asyncio
async def test_agent_consumes_litellm_dict_chunks(monkeypatch):
    # Arrange: fake LiteLLM stream yielding object-shaped chunks
    async def fake_stream():
        from types import SimpleNamespace
        
        def make_chunk(content, finish_reason=None):
            delta = SimpleNamespace()
            delta.content = content
            delta.tool_calls = None
            
            choice = SimpleNamespace()
            choice.delta = delta
            choice.finish_reason = finish_reason
            
            chunk = SimpleNamespace()
            chunk.choices = [choice]
            return chunk
        
        yield make_chunk("Hi")
        yield make_chunk(" there")
        yield make_chunk("!", "stop")

    async def fake_acompletion(**kwargs):
        # Accept any model for flexibility in tests
        assert kwargs.get("stream") is True
        return fake_stream()

    import litellm
    monkeypatch.setenv("LLM_PROVIDER", "litellm")
    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    # Import here to pick up env
    from framework.llm.litellm_service import LiteLLMService
    from framework.agents.agent import Agent
    from framework.models.executable import ExecutionContext

    # Use agent with LiteLLM service directly
    service = LiteLLMService(default_model="xai/grok-4")
    agent = Agent(name="TestAgent", llm_service=service)

    ctx = ExecutionContext(
        call_id="call1",
        parent_call_id=None,
        root_call_id=None,
        stream=True,
        verbose=True,
        conversation_id="conv1",
        message_id="msg1",
        conversation_history=[{"role": "user", "content": "Hi"}],
    )

    # Act: run a single chat turn with model_override like frontend payload
    chunks = []
    async for event in agent.chat(
        messages=ctx.conversation_history.copy(),
        context=ctx,
        model_override="xai/grok-4",
        temperature_override=0.1,
    ):
        if getattr(event, "type", None) and event.type.value == "delta":
            # Only accumulate raw string content chunks (ignore final summary dict)
            if isinstance(event.content, str):
                chunks.append(event.content)

    # Assert: concatenated content is non-empty and ends with '!'
    combined = "".join(chunks)
    assert combined.endswith("!") and len(combined) >= 3
