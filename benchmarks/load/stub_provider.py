#!/usr/bin/env python3
"""A stand-in LLM provider for the chat load profile.

Speaks the Anthropic Messages wire format, so pointing ``ANTHROPIC_API_BASE``
at it replaces the model with a fixed, free, fast reply. Chat turns then
measure AgentFlow's own work instead of a provider's latency, and a load run
cannot spend provider budget.

    uv run python benchmarks/load/stub_provider.py --port 18200
    ANTHROPIC_API_BASE=http://127.0.0.1:18200 ANTHROPIC_API_KEY=stub ...
"""

import argparse
import asyncio
import json
from typing import Any
import uuid

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route
import uvicorn

REPLY_WORD = "pong "
DEFAULT_TOKENS = 40
DEFAULT_FIRST_TOKEN_MS = 300.0
DEFAULT_TOKEN_INTERVAL_MS = 10.0


def expected_reply(tokens: int) -> str:
    """The whole reply for one turn; the chat profile requires exactly this answer."""
    return (REPLY_WORD * tokens).strip()


def create_app(*, first_token_seconds: float, tokens: int, token_interval_seconds: float) -> Starlette:
    def event(name: str, payload: dict[str, Any]) -> str:
        return f"event: {name}\ndata: {json.dumps({'type': name, **payload})}\n\n"

    def input_tokens(body: dict[str, Any]) -> int:
        # A rough size-proportional count so usage accounting sees realistic numbers.
        return max(1, len(json.dumps([body.get("system"), body.get("messages")])) // 4)

    async def messages(request: Request) -> JSONResponse | StreamingResponse:
        body = await request.json()
        model = body.get("model", "stub")
        message = {
            "id": f"msg_{uuid.uuid4().hex}",
            "type": "message",
            "role": "assistant",
            "model": model,
            "stop_sequence": None,
        }
        prompt_tokens = input_tokens(body)

        if not body.get("stream"):
            await asyncio.sleep(first_token_seconds + tokens * token_interval_seconds)
            return JSONResponse(
                {
                    **message,
                    "content": [{"type": "text", "text": expected_reply(tokens)}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": prompt_tokens, "output_tokens": tokens},
                }
            )

        async def events():
            await asyncio.sleep(first_token_seconds)
            start = {
                **message,
                "content": [],
                "stop_reason": None,
                "usage": {"input_tokens": prompt_tokens, "output_tokens": 1},
            }
            yield event("message_start", {"message": start})
            yield event("content_block_start", {"index": 0, "content_block": {"type": "text", "text": ""}})
            for _ in range(tokens):
                yield event("content_block_delta", {"index": 0, "delta": {"type": "text_delta", "text": REPLY_WORD}})
                await asyncio.sleep(token_interval_seconds)
            yield event("content_block_stop", {"index": 0})
            yield event(
                "message_delta",
                {"delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": tokens}},
            )
            yield event("message_stop", {})

        return StreamingResponse(events(), media_type="text/event-stream")

    async def count_tokens(request: Request) -> JSONResponse:
        return JSONResponse({"input_tokens": input_tokens(await request.json())})

    async def models(_request: Request) -> JSONResponse:
        return JSONResponse({"data": [], "has_more": False, "first_id": None, "last_id": None})

    return Starlette(
        routes=[
            Route("/v1/messages", messages, methods=["POST"]),
            Route("/v1/messages/count_tokens", count_tokens, methods=["POST"]),
            Route("/v1/models", models, methods=["GET", "HEAD"]),
        ]
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=18200)
    parser.add_argument("--host", default="127.0.0.1", help="Bind address; the application must be able to reach it")
    parser.add_argument(
        "--first-token-ms", type=float, default=DEFAULT_FIRST_TOKEN_MS, help="Delay before the first token"
    )
    parser.add_argument("--tokens", type=int, default=DEFAULT_TOKENS, help="Tokens in each reply")
    parser.add_argument(
        "--token-interval-ms", type=float, default=DEFAULT_TOKEN_INTERVAL_MS, help="Delay between tokens"
    )
    args = parser.parse_args()
    app = create_app(
        first_token_seconds=args.first_token_ms / 1000,
        tokens=args.tokens,
        token_interval_seconds=args.token_interval_ms / 1000,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
