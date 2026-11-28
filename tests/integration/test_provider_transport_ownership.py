import asyncio

from aiohttp import web
import litellm
import pytest

from framework.llm.http_client import capture_request_timing, close_shared_http_client
from framework.llm.litellm_service import _install_shared_http_client_for_request

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.mark.parametrize(
    "model",
    [
        "openai/gpt-4o-mini",
        "xai/grok-3-mini",
        "anthropic/claude-sonnet-4-5",
        "gemini/gemini-3.5-flash-lite",
        "openrouter/deepseek/deepseek-v4-flash",
    ],
)
@pytest.mark.parametrize("stream", [False, True])
async def test_provider_dispatch_uses_owned_pool_and_shutdown_closes_its_connection(model, stream):
    transports = []

    async def refuse(request):
        await request.read()
        transports.append(request.transport)
        return web.json_response({"error": {"message": "scripted refusal", "code": 404}}, status=404)

    app = web.Application()
    app.router.add_post("/{tail:.*}", refuse)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    await close_shared_http_client()
    try:
        for _ in range(2):
            client = _install_shared_http_client_for_request(path="chat_completion", model=model)
            client_kwargs = {"client": client} if client is not None else {}
            with capture_request_timing() as timing, pytest.raises(litellm.NotFoundError):
                response = await litellm.acompletion(
                    model=model,
                    messages=[{"role": "user", "content": "hi"}],
                    api_base=f"http://127.0.0.1:{port}",
                    api_key="sk-test",
                    stream=stream,
                    num_retries=0,
                    timeout=2,
                    **client_kwargs,
                )
                if stream:
                    async for _ in response:
                        pass
            assert timing.get("first_http_status") == 404, "Provider dispatch bypassed the owned HTTP pool"
        assert len(transports) == 2
        assert transports[0] is transports[1], "Consecutive provider calls did not reuse their connection"
        assert not transports[0].is_closing()
        await close_shared_http_client()
        async with asyncio.timeout(2):
            while not transports[0].is_closing():
                await asyncio.sleep(0)
    finally:
        await close_shared_http_client()
        await runner.cleanup()
