"""Cancelling a provider stream's close keeps its LLM slot until the provider connection is closed."""

import asyncio
from contextlib import suppress
import json

import httpx
from openai import AsyncOpenAI
import pytest

from framework.llm.litellm_service import _LLMSlotStream

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_CHUNK = (
    b"data: "
    + json.dumps(
        {
            "id": "chatcmpl-local",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "local-test",
            "choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": None}],
        }
    ).encode()
    + b"\n\n"
)


class _LoopbackProvider:
    """Chat-completions SSE server whose streams stay open until the client disconnects."""

    def __init__(self) -> None:
        self.open_connections = 0
        self.max_open_connections = 0
        self.first_disconnected = asyncio.Event()
        self._accepted = 0
        self._handlers: set[asyncio.Task] = set()
        self._errors: list[BaseException] = []

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._handlers.add(asyncio.current_task())
        self._accepted += 1
        connection_number = self._accepted
        self.open_connections += 1
        self.max_open_connections = max(self.max_open_connections, self.open_connections)
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            length = next(
                int(line.split(b":", 1)[1])
                for line in headers.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            )
            await reader.readexactly(length)
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: 1000000\r\n\r\n" + _CHUNK
            )
            await writer.drain()
            await reader.read()
        except ConnectionError:
            pass
        except Exception as exc:  # noqa: BLE001 - surfaced by assert_clean
            self._errors.append(exc)
        finally:
            self.open_connections -= 1
            if connection_number == 1:
                self.first_disconnected.set()
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()
            self._handlers.discard(asyncio.current_task())

    async def assert_clean(self) -> None:
        if self._handlers:
            await asyncio.gather(*self._handlers)
        assert not self._errors, self._errors


@pytest.mark.parametrize("cancellations", [1, 2])
@pytest.mark.parametrize("close_error", [False, True])
async def test_cancelled_close_holds_the_slot_until_the_provider_connection_closes(cancellations, close_error):
    provider = _LoopbackProvider()
    listener = await asyncio.start_server(provider.handle, "127.0.0.1", 0)
    close_entered, allow_close = asyncio.Event(), asyncio.Event()
    closing = successor = None
    try:
        async with asyncio.timeout(10), httpx.AsyncClient(trust_env=False) as transport:
            sdk = AsyncOpenAI(
                api_key="local-test-only",
                base_url=f"http://127.0.0.1:{listener.sockets[0].getsockname()[1]}/v1",
                http_client=transport,
                max_retries=0,
            )

            async def open_stream():
                stream = await sdk.chat.completions.create(
                    model="local-test", messages=[{"role": "user", "content": "Say hello"}], stream=True
                )
                chunk = await stream.__anext__()
                assert chunk.choices[0].delta.content == "hello"
                return stream

            first = await open_stream()
            release_connection = first.response.aclose

            async def slow_provider_close():
                close_entered.set()
                await allow_close.wait()
                await release_connection()
                await provider.first_disconnected.wait()
                if close_error:
                    raise RuntimeError("provider cleanup failed after closing the connection")

            first.response.aclose = slow_provider_close
            slot = asyncio.BoundedSemaphore(1)
            await slot.acquire()
            closing = asyncio.create_task(_LLMSlotStream(first, slot.release).aclose())
            await close_entered.wait()
            for _ in range(cancellations):
                closing.cancel()
                await asyncio.sleep(0)

            assert not closing.done(), "cancellation abandoned provider cleanup"
            assert slot.locked(), "the slot was released while the provider connection was open"

            async def next_call() -> bool:
                async with slot:
                    first_was_closed = provider.first_disconnected.is_set()
                    await (await open_stream()).close()
                    return first_was_closed

            successor = asyncio.create_task(next_call())
            await asyncio.sleep(0)
            allow_close.set()
            [close_outcome] = await asyncio.gather(closing, return_exceptions=True)

            assert isinstance(close_outcome, asyncio.CancelledError)
            assert await successor, "the next call was admitted before the provider connection closed"
            assert provider.max_open_connections == 1
    finally:
        allow_close.set()
        await asyncio.gather(*(task for task in (closing, successor) if task is not None), return_exceptions=True)
        listener.close()
        await listener.wait_closed()
        await provider.assert_clean()
