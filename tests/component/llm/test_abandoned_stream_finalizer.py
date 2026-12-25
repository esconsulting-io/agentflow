"""Freeing an abandoned provider stream never writes into the Context that happens to free it.

On CPython 3.11 the cyclic collector can run inside another ``ContextVar.set``. A finalizer that sets a variable in
that same Context frees the HAMT the outer ``set`` is still walking and corrupts the request's ContextVars.
"""

import contextvars
import gc

from aiohttp import web
import litellm
import pytest

from agentflow_core.llm.http_client import close_shared_http_client
from agentflow_core.llm.providers.litellm_transport import shared_request_client

pytestmark = [pytest.mark.asyncio]

_SSE = (
    b'data: {"id":"chatcmpl-local","object":"chat.completion.chunk","created":0,"model":"gpt-4o-mini",'
    b'"choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":null}]}\n\n'
    b"data: [DONE]\n\n"
)


async def test_abandoned_stream_is_freed_without_setting_context_vars():
    async def stream(request):
        await request.read()
        return web.Response(body=_SSE, content_type="text/event-stream")

    app = web.Application()
    app.router.add_post("/{tail:.*}", stream)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    await close_shared_http_client()
    try:
        model = "openai/gpt-4o-mini"
        client = shared_request_client(path="chat_completion", model=model)
        response = await litellm.acompletion(
            model=model,
            messages=[{"role": "user", "content": "hi"}],
            api_base=f"http://127.0.0.1:{runner.addresses[0][1]}",
            api_key="sk-test",
            stream=True,
            num_retries=0,
            timeout=2,
            **({"client": client} if client is not None else {}),
        )
        first = await response.__anext__()
        assert first.choices[0].delta.content == "hello"
        abandoned = [response]
        del response, first

        def free_the_stream() -> None:
            abandoned.clear()
            gc.collect()

        freeing_context = contextvars.Context()
        freeing_context.run(free_the_stream)
        assert list(freeing_context.items()) == []
    finally:
        await close_shared_http_client()
        await runner.cleanup()
