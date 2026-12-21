"""Controlled LLM provider at the HTTP boundary for the multi-tenant budget load lab.

Serves the three wire protocols AgentFlow dispatches through LiteLLM:

* OpenAI Responses API (``POST /v1/responses``), streaming SSE and JSON;
* OpenAI-compatible chat completions (``POST /v1/chat/completions``);
* Anthropic Messages (``POST /v1/messages``), streaming SSE and JSON.

Behaviour is chosen from the latest user text so an evaluation question fully
determines what its provider calls do:

* ``[tool]``  - the first call returns a ``calculator`` tool call, the follow-up answers;
* ``[hang]``  - the request is accepted and never answered (the caller must time out);
* ``[error]`` - HTTP 500 before any output;
* ``[slow]``  - the answer is delayed by ``FAKE_LLM_SLOW_SECONDS`` (default 8).

Structured-output requests (the evaluation judge) receive a strict verdict. Every
request appends one JSON line to ``FAKE_LLM_LOG`` with its allowlisted synthetic credential label,
its correlation id and the exact usage returned, so a harness can compare what the
provider billed against what AgentFlow settled. No request ever leaves this host.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
import json
import os
import threading
import time
from typing import Any
import uuid

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

LOG_PATH = os.environ.get("FAKE_LLM_LOG")
DELAY_SECONDS = float(os.environ.get("FAKE_LLM_DELAY_SECONDS", "0"))
SLOW_SECONDS = float(os.environ.get("FAKE_LLM_SLOW_SECONDS", "8"))
INPUT_TOKENS = int(os.environ.get("FAKE_LLM_INPUT_TOKENS", "1200"))
OUTPUT_TOKENS = int(os.environ.get("FAKE_LLM_OUTPUT_TOKENS", "80"))
VERDICT = (
    '{"verdict":"pass","reason":"Matches the expected answer.",'
    '"turns":[{"turn":1,"verdict":"pass","reason":"The answer is 42."}]}'
)
_log_lock = threading.Lock()


def _log(entry: dict[str, Any]) -> None:
    if LOG_PATH is None:
        return
    line = json.dumps({"t": time.time(), **entry}, sort_keys=True)
    with _log_lock, open(LOG_PATH, "a") as handle:
        handle.write(line + "\n")


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(
            part.get("text", "") if isinstance(part, dict) else str(part) for part in content if part is not None
        )
    return ""


def _latest_user_text(items: list[Any]) -> str:
    for item in reversed(items):
        if isinstance(item, dict) and item.get("role") == "user":
            return _text_of(item.get("content"))
    return ""


def _mode(user_text: str, *, has_tool_result: bool, structured: bool) -> str:
    if structured:
        return "verdict"
    if "[hang]" in user_text:
        return "hang"
    if "[error]" in user_text:
        return "error"
    if "[tool]" in user_text and not has_tool_result:
        return "tool"
    return "answer"


async def _delay(user_text: str) -> None:
    if DELAY_SECONDS:
        await asyncio.sleep(DELAY_SECONDS)
    if "[slow]" in user_text:
        await asyncio.sleep(SLOW_SECONDS)


async def _hang() -> None:
    # Held open until the client gives up; the provider never produces output.
    await asyncio.sleep(3600)


def _credential(request: Request) -> str:
    # Only synthetic fixture keys become labels. Never persist arbitrary credentials.
    key = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not key:
        key = request.headers.get("x-api-key", "")
    if key not in {"budget-lab-core", "budget-lab-qa", "budget-lab-byo"}:
        return "unrecognized"
    return key


_CALC_ARGS = json.dumps({"number1": 6, "number2": 7, "operator": "*"})


# --------------------------------------------------------------------------- OpenAI Responses
async def responses(request: Request) -> Response:
    body = await request.json()
    items = body.get("input") if isinstance(body.get("input"), list) else []
    if isinstance(body.get("input"), str):
        items = [{"role": "user", "content": body["input"]}]
    fmt = (body.get("text") or {}).get("format") or {}
    has_tool_result = any(isinstance(item, dict) and item.get("type") == "function_call_output" for item in items)
    user_text = _latest_user_text(items)
    mode = _mode(user_text, has_tool_result=has_tool_result, structured=fmt.get("type") == "json_schema")
    usage = {"input_tokens": INPUT_TOKENS, "output_tokens": OUTPUT_TOKENS}
    entry = {
        "api": "responses",
        "credential": _credential(request),
        "model": body.get("model"),
        "stream": bool(body.get("stream")),
        "request_id": request.headers.get("x-client-request-id"),
        "mode": mode,
        "text": user_text[:120],
        "usage": usage if mode not in {"hang", "error"} else None,
    }
    _log(entry)
    await _delay(user_text)
    if mode == "hang":
        await _hang()
    if mode == "error":
        return JSONResponse({"error": {"message": "controlled failure", "type": "server_error"}}, status_code=500)

    response_id = f"resp_{uuid.uuid4().hex}"
    created = int(time.time())
    if mode == "tool":
        item: dict[str, Any] = {
            "id": f"fc_{uuid.uuid4().hex}",
            "type": "function_call",
            "status": "completed",
            "call_id": f"call_{uuid.uuid4().hex[:24]}",
            "name": "calculator",
            "arguments": _CALC_ARGS,
        }
    else:
        text = VERDICT if mode == "verdict" else "The answer is 42."
        item = {
            "id": f"msg_{uuid.uuid4().hex}",
            "type": "message",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        }
    full_usage = {
        "input_tokens": INPUT_TOKENS,
        "input_tokens_details": {"cached_tokens": 0},
        "output_tokens": OUTPUT_TOKENS,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": INPUT_TOKENS + OUTPUT_TOKENS,
    }
    completed = {
        "id": response_id,
        "object": "response",
        "created_at": created,
        "status": "completed",
        "model": body.get("model"),
        "output": [item],
        "parallel_tool_calls": True,
        "tool_choice": body.get("tool_choice", "auto"),
        "tools": body.get("tools", []),
        "usage": full_usage,
        "error": None,
        "incomplete_details": None,
    }
    if not body.get("stream"):
        return JSONResponse(completed)

    def event(payload: dict[str, Any]) -> str:
        return f"event: {payload['type']}\ndata: {json.dumps(payload)}\n\n"

    async def events():
        sequence = 0

        def next_event(payload: dict[str, Any]) -> str:
            nonlocal sequence
            payload = {**payload, "sequence_number": sequence}
            sequence += 1
            return event(payload)

        in_progress = {**completed, "status": "in_progress", "output": [], "usage": None}
        yield next_event({"type": "response.created", "response": in_progress})
        yield next_event({"type": "response.in_progress", "response": in_progress})
        if item["type"] == "function_call":
            yield next_event(
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {**item, "arguments": "", "status": "in_progress"},
                }
            )
            yield next_event(
                {
                    "type": "response.function_call_arguments.delta",
                    "item_id": item["id"],
                    "output_index": 0,
                    "delta": item["arguments"],
                }
            )
            yield next_event(
                {
                    "type": "response.function_call_arguments.done",
                    "item_id": item["id"],
                    "output_index": 0,
                    "arguments": item["arguments"],
                }
            )
        else:
            text = item["content"][0]["text"]
            yield next_event(
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {**item, "status": "in_progress", "content": []},
                }
            )
            yield next_event(
                {
                    "type": "response.content_part.added",
                    "item_id": item["id"],
                    "output_index": 0,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": "", "annotations": []},
                }
            )
            yield next_event(
                {
                    "type": "response.output_text.delta",
                    "item_id": item["id"],
                    "output_index": 0,
                    "content_index": 0,
                    "delta": text,
                }
            )
            yield next_event(
                {
                    "type": "response.output_text.done",
                    "item_id": item["id"],
                    "output_index": 0,
                    "content_index": 0,
                    "text": text,
                }
            )
            yield next_event(
                {
                    "type": "response.content_part.done",
                    "item_id": item["id"],
                    "output_index": 0,
                    "content_index": 0,
                    "part": item["content"][0],
                }
            )
        yield next_event({"type": "response.output_item.done", "output_index": 0, "item": item})
        yield next_event({"type": "response.completed", "response": completed})

    return StreamingResponse(events(), media_type="text/event-stream")


# --------------------------------------------------------------------------- Chat completions
async def chat_completions(request: Request) -> Response:
    body = await request.json()
    # Preserve the existing header-controlled counter-engine fixture contract.
    if (
        body == {"input": "fixed"}
        or "x-budget-lab-outcome" in request.headers
        or "x-budget-lab-latency-ms" in request.headers
    ):
        latency = request.headers.get("x-budget-lab-latency-ms", "0")
        if not latency.isdecimal() or not 0 <= int(latency) <= 30_000:
            return JSONResponse({"detail": "invalid deterministic latency"}, status_code=422)
        await asyncio.sleep(int(latency) / 1000)
        outcome = request.headers.get("x-budget-lab-outcome", "success")
        if outcome != "success":
            status = 503 if outcome == "error" else 400
            return JSONResponse({"detail": "deterministic provider failure"}, status_code=status)
        return JSONResponse(
            {
                "id": "budget-lab-completion",
                "model": "local/fixed-price",
                "usage": {"prompt_tokens": 10, "completion_tokens": 10, "total_tokens": 20},
                "cost": {"total_usd": format(Decimal("0.00500000"), "f"), "pricing_version": "budget-lab-v1"},
            }
        )
    messages = body.get("messages") or []
    has_tool_result = any(isinstance(m, dict) and m.get("role") == "tool" for m in messages)
    structured = (body.get("response_format") or {}).get("type") == "json_schema"
    user_text = _latest_user_text(messages)
    mode = _mode(user_text, has_tool_result=has_tool_result, structured=structured)
    usage = {"prompt_tokens": INPUT_TOKENS, "completion_tokens": OUTPUT_TOKENS}
    _log(
        {
            "api": "chat_completions",
            "credential": _credential(request),
            "model": body.get("model"),
            "stream": bool(body.get("stream")),
            "request_id": request.headers.get("x-client-request-id") or body.get("user"),
            "mode": mode,
            "text": user_text[:120],
            "usage": {"input_tokens": INPUT_TOKENS, "output_tokens": OUTPUT_TOKENS}
            if mode not in {"hang", "error"}
            else None,
        }
    )
    await _delay(user_text)
    if mode == "hang":
        await _hang()
    if mode == "error":
        return JSONResponse({"error": {"message": "controlled failure", "type": "server_error"}}, status_code=500)
    completion_id = f"chatcmpl-{uuid.uuid4().hex}"
    created = int(time.time())
    model = body.get("model")
    full_usage = {**usage, "total_tokens": INPUT_TOKENS + OUTPUT_TOKENS}
    if mode == "tool":
        tool_call = {
            "id": f"call_{uuid.uuid4().hex[:24]}",
            "type": "function",
            "function": {"name": "calculator", "arguments": _CALC_ARGS},
        }
        message: dict[str, Any] = {"role": "assistant", "content": None, "tool_calls": [tool_call]}
        finish = "tool_calls"
    else:
        message = {"role": "assistant", "content": VERDICT if mode == "verdict" else "The answer is 42."}
        finish = "stop"
    if not body.get("stream"):
        return JSONResponse(
            {
                "id": completion_id,
                "object": "chat.completion",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                "usage": full_usage,
            }
        )

    async def events():
        base = {"id": completion_id, "object": "chat.completion.chunk", "created": created, "model": model}
        if mode == "tool":
            delta = {"role": "assistant", "tool_calls": [{"index": 0, **message["tool_calls"][0]}]}
        else:
            delta = {"role": "assistant", "content": message["content"]}
        yield f"data: {json.dumps({**base, 'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]})}\n\n"
        yield f"data: {json.dumps({**base, 'choices': [{'index': 0, 'delta': {}, 'finish_reason': finish}]})}\n\n"
        yield f"data: {json.dumps({**base, 'choices': [], 'usage': full_usage})}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")


# --------------------------------------------------------------------------- Anthropic Messages
async def anthropic_messages(request: Request) -> Response:
    body = await request.json()
    messages = body.get("messages") or []
    has_tool_result = any(
        isinstance(m, dict)
        and isinstance(m.get("content"), list)
        and any(isinstance(part, dict) and part.get("type") == "tool_result" for part in m["content"])
        for m in messages
    )
    tools = body.get("tools") or []
    output_config = body.get("output_config") or {}
    structured = (output_config.get("format") or {}).get("type") == "json_schema" or any(
        isinstance(tool, dict) and tool.get("name") in {"json_tool_call", "response_format"} for tool in tools
    )
    user_text = ""
    for m in reversed(messages):
        if isinstance(m, dict) and m.get("role") == "user":
            parts = m.get("content")
            if isinstance(parts, list) and all(
                isinstance(p, dict) and p.get("type") == "tool_result" for p in parts if p is not None
            ):
                continue
            user_text = _text_of(parts)
            break
    mode = _mode(user_text, has_tool_result=has_tool_result, structured=structured)
    usage = {
        "input_tokens": INPUT_TOKENS,
        "output_tokens": OUTPUT_TOKENS,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
    }
    _log(
        {
            "api": "anthropic_messages",
            "credential": _credential(request),
            "model": body.get("model"),
            "stream": bool(body.get("stream")),
            "request_id": None,
            "mode": mode,
            "text": user_text[:120],
            "usage": {"input_tokens": INPUT_TOKENS, "output_tokens": OUTPUT_TOKENS}
            if mode not in {"hang", "error"}
            else None,
        }
    )
    await _delay(user_text)
    if mode == "hang":
        await _hang()
    if mode == "error":
        return JSONResponse({"type": "error", "error": {"type": "api_error", "message": "controlled"}}, 500)
    message_id = f"msg_{uuid.uuid4().hex}"
    if mode == "tool":
        block: dict[str, Any] = {
            "type": "tool_use",
            "id": f"toolu_{uuid.uuid4().hex[:24]}",
            "name": "calculator",
            "input": json.loads(_CALC_ARGS),
        }
        stop_reason = "tool_use"
    elif mode == "verdict" and any(isinstance(t, dict) and t.get("name") == "json_tool_call" for t in tools):
        block = {
            "type": "tool_use",
            "id": f"toolu_{uuid.uuid4().hex[:24]}",
            "name": "json_tool_call",
            "input": json.loads(VERDICT),
        }
        stop_reason = "tool_use"
    else:
        block = {"type": "text", "text": VERDICT if mode == "verdict" else "The answer is 42."}
        stop_reason = "end_turn"
    message = {
        "id": message_id,
        "type": "message",
        "role": "assistant",
        "model": body.get("model"),
        "content": [block],
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage,
    }
    if not body.get("stream"):
        return JSONResponse(message)

    def event(name: str, data: dict[str, Any]) -> str:
        return f"event: {name}\ndata: {json.dumps(data)}\n\n"

    async def events():
        yield event(
            "message_start",
            {
                "type": "message_start",
                "message": {**message, "content": [], "stop_reason": None, "usage": {**usage, "output_tokens": 1}},
            },
        )
        if block["type"] == "tool_use":
            yield event(
                "content_block_start",
                {"type": "content_block_start", "index": 0, "content_block": {**block, "input": {}}},
            )
            yield event(
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": json.dumps(block["input"])},
                },
            )
        else:
            yield event(
                "content_block_start",
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            )
            yield event(
                "content_block_delta",
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": block["text"]}},
            )
        yield event("content_block_stop", {"type": "content_block_stop", "index": 0})
        yield event(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                "usage": {"output_tokens": OUTPUT_TOKENS},
            },
        )
        yield event("message_stop", {"type": "message_stop"})

    return StreamingResponse(events(), media_type="text/event-stream")


async def health(_request: Request) -> Response:
    return JSONResponse({"status": "ok"})


async def unrouted(request: Request) -> Response:
    # Any other provider surface is still a dispatch: record it so it is counted.
    _log({"api": "unrouted", "path": request.url.path, "credential": _credential(request), "mode": "unrouted"})
    return JSONResponse({"error": {"message": "unsupported controlled route"}}, status_code=404)


app = Starlette(
    routes=[
        Route("/health", health),
        Route("/v1/responses", responses, methods=["POST"]),
        Route("/responses", responses, methods=["POST"]),
        Route("/v1/chat/completions", chat_completions, methods=["POST"]),
        Route("/chat/completions", chat_completions, methods=["POST"]),
        Route("/v1/messages", anthropic_messages, methods=["POST"]),
        Route("/{path:path}", unrouted, methods=["GET", "POST"]),
    ]
)
