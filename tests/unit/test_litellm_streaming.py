import asyncio
from types import SimpleNamespace
import pytest


@pytest.mark.unit
@pytest.mark.asyncio
async def test_streaming_openai_like_chunks(monkeypatch):
    from framework.llm.litellm_service import LiteLLMService

    async def fake_stream():
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Hello"))])
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=", world"))])

    async def fake_acompletion(**kwargs):
        assert kwargs.get("stream") is True
        return fake_stream()

    # Patch litellm.acompletion
    import litellm
    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    # Minimal context collector
    class Ctx:
        def __init__(self):
            self.metrics = []
            self.custom = {}
        def add_llm_metrics(self, in_t, out_t, cost, model, cws, cup):
            self.metrics.append((in_t, out_t, cost, model, cws, cup))
        def add_custom_metric(self, k, v):
            self.custom[k] = v

    service = LiteLLMService(default_model="openai/gpt-4o-mini")
    messages = [{"role": "user", "content": "Say hi"}]

    gen = await service.create_chat_completion(messages, model="openai/gpt-4o-mini", temperature=0.1, stream=True, context=Ctx())

    chunks = []
    async for ch in gen:
        chunks.append(getattr(getattr(ch.choices[0], "delta"), "content", None))

    assert "".join([c or "" for c in chunks]) == "Hello, world"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_streaming_dict_like_chunks(monkeypatch):
    from framework.llm.litellm_service import LiteLLMService

    async def fake_stream():
        yield {"choices": [{"delta": {"content": "A"}}]}
        yield {"choices": [{"delta": {"content": "B"}}]}

    async def fake_acompletion(**kwargs):
        assert kwargs.get("stream") is True
        return fake_stream()

    import litellm
    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    class Ctx:
        def add_llm_metrics(self, *args, **kwargs):
            pass
        def add_custom_metric(self, *args, **kwargs):
            pass

    service = LiteLLMService(default_model="anthropic/claude-3-5-sonnet-20241022")
    messages = [{"role": "user", "content": "AB"}]

    gen = await service.create_chat_completion(messages, model="anthropic/claude-3-5-sonnet-20241022", temperature=0.0, stream=True, context=Ctx())

    out = []
    async for ch in gen:
        # Support dict chunk format passthrough
        if isinstance(ch, dict):
            out.append(ch["choices"][0]["delta"].get("content"))
        else:
            out.append(getattr(getattr(ch.choices[0], "delta"), "content", None))

    assert "".join([c or "" for c in out]) == "AB"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_midstream_error_fallback_to_nonstream(monkeypatch):
    from framework.llm.litellm_service import LiteLLMService

    class MidStreamError(Exception):
        pass

    async def faulty_stream():
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Part1 "))])
        raise MidStreamError("simulated midstream failure")

    async def fake_acompletion(**kwargs):
        # First call is streaming -> return faulty generator
        if kwargs.get("stream") is True:
            return faulty_stream()
        # Fallback call is non-stream -> return minimal non-stream response
        else:
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="Recovered"))]
            )

    import litellm
    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    class Ctx:
        def __init__(self):
            self.metrics = []
        def add_llm_metrics(self, *args, **kwargs):
            self.metrics.append(args)
        def add_custom_metric(self, *args, **kwargs):
            pass

    service = LiteLLMService(default_model="xai/grok-3-mini-beta")
    messages = [{"role": "user", "content": "Test"}]

    gen = await service.create_chat_completion(messages, model="xai/grok-3-mini-beta", temperature=0.2, stream=True, context=Ctx())

    collected = []
    async for ch in gen:
        # After fallback we synthesize OpenAI-like chunk
        if isinstance(ch, dict):
            content = ch["choices"][0]["delta"].get("content")
        else:
            content = getattr(getattr(ch.choices[0], "delta"), "content", None)
        collected.append(content or "")

    # Expect first part emitted before failure + recovered content from non-stream fallback
    assert "".join(collected).endswith("Recovered")
