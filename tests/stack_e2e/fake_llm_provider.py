"""Scripted LLM provider for the per-PR stack E2E suite (tests/stack_e2e).

The stack started by ``scripts/stack_e2e.sh`` points the core API and worker at
this server instead of OpenAI (Responses and Chat Completions APIs) and
Anthropic (Messages API), so
nothing leaves the host and nothing is billed.

Replies are deterministic:

* a user message containing ``STACK_E2E_ECHO <token>`` is answered with
  ``STACK_E2E_REPLY <token>``, so a test can prove its own turn reached the
  model and came back through the stream and the stored timeline;
* a structured-output request gets the reply a test queued for its JSON schema
  name (``fake_llm_scripts.register``), else ``{}`` (enough for helpers such as title
  generation to fail closed rather than hang);
* anything else (titles, summaries, helpers) gets ``OK.``;
* ``/v1/embeddings`` returns a hashed bag-of-words vector per input, so
  knowledge-base ingestion and search run offline and rank by shared words;
* ``GET /v1/models`` (provider model discovery, reached through
  ``fake_internet.py``'s forwarding of ``api.openai.com`` / ``api.anthropic.com``)
  lists every OpenAI and Anthropic catalog model plus the embedding models. A key
  containing ``-rejected-`` gets 401 and one containing ``-limited-`` gets the
  list without ``gpt-5.4-mini``, so key validation can fail both ways.

``GET /__e2e/requests`` returns every request seen so far (api, model, user
text tail), which tests use to prove a call reached the scripted provider;
unscripted Responses requests also carry ``continues``, the scripted
``[token, turn, step]`` whose response their ``previous_response_id`` names,
and ``history``, the assistant message texts replayed in their input.

Run: ``uvicorn --app-dir tests/stack_e2e fake_llm_provider:app``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
from pathlib import Path
import re
import struct
import time
from typing import Any
import uuid

import fake_llm_scripts
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

ECHO = re.compile(r"STACK_E2E_ECHO ([A-Za-z0-9_-]+)")
USAGE = {"input_tokens": 1200, "output_tokens": 80}
seen: list[dict[str, Any]] = []


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""


def _answer(user_text: str, *, structured: bool) -> str:
    if structured:
        return "{}"
    match = ECHO.search(user_text)
    return f"STACK_E2E_REPLY {match.group(1)}" if match else "OK."


def _log(api: str, model: str, user_text: str, answer: str, **extra: Any) -> None:
    entry = {"api": api, "model": model, "text": user_text[-200:], "answer": answer, **extra}
    seen.append(entry)
    # Keep assertions available through requests_seen without writing question or answer text to CI logs.
    print(json.dumps({"api": api, "model": model}), flush=True)


# --------------------------------------------------------------------------- OpenAI Responses
async def responses(request: Request) -> Response:
    body = await request.json()
    if scripted := fake_llm_scripts.select(body):
        _log("responses", body["model"], fake_llm_scripts.label(*scripted[:3]), json.dumps(scripted[3])[:200])
        return await fake_llm_scripts.respond(body, *scripted, usage=USAGE)
    items = body["input"] if isinstance(body["input"], list) else [{"role": "user", "content": body["input"]}]
    user_text = next((_text(item.get("content")) for item in reversed(items) if item.get("role") == "user"), "")
    text_format = (body.get("text") or {}).get("format") or {}
    structured = text_format.get("type") == "json_schema"
    answer = fake_llm_scripts.structured_reply(text_format.get("name")) or _answer(user_text, structured=structured)
    images = sum(
        1
        for item in items
        if isinstance(item.get("content"), list)
        for part in item["content"]
        if isinstance(part, dict) and part.get("type") == "input_image"
    )
    # ``continues``: the scripted (token, turn, step) whose response this request's previous_response_id names.
    continues = fake_llm_scripts.served.get(body.get("previous_response_id"))
    # ``history``: the replayed assistant messages (Core resends the conversation instead of chaining responses).
    history = [_text(item.get("content"))[:200] for item in items if item.get("role") == "assistant"]
    _log("responses", body["model"], user_text, answer, images=images, continues=continues, history=history)
    item = {
        "id": f"msg_{uuid.uuid4().hex}",
        "type": "message",
        "status": "completed",
        "role": "assistant",
        "content": [{"type": "output_text", "text": answer, "annotations": []}],
    }
    completed = {
        "id": f"resp_{uuid.uuid4().hex}",
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "model": body["model"],
        "output": [item],
        "parallel_tool_calls": True,
        "tool_choice": body.get("tool_choice", "auto"),
        "tools": body.get("tools", []),
        "usage": {
            **USAGE,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": USAGE["input_tokens"] + USAGE["output_tokens"],
        },
        "error": None,
        "incomplete_details": None,
    }
    if not body.get("stream"):
        return JSONResponse(completed)

    async def events():
        in_progress = {**completed, "status": "in_progress", "output": [], "usage": None}
        location = {"item_id": item["id"], "output_index": 0, "content_index": 0}
        stream: list[dict[str, Any]] = [
            {"type": "response.created", "response": in_progress},
            {"type": "response.output_item.added", "output_index": 0, "item": {**item, "status": "in_progress"}},
            {"type": "response.output_text.delta", **location, "delta": answer},
            {"type": "response.output_text.done", **location, "text": answer},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": completed},
        ]
        for sequence, payload in enumerate(stream):
            yield f"event: {payload['type']}\ndata: {json.dumps({**payload, 'sequence_number': sequence})}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")


# --------------------------------------------------------------------------- OpenAI Chat Completions
async def chat_completions(request: Request) -> Response:
    """Helper calls (title generation, batches) that go through ``create_chat_completion``."""
    body = await request.json()
    user_text = next(
        (_text(message.get("content")) for message in reversed(body["messages"]) if message.get("role") == "user"),
        "",
    )
    response_format = body.get("response_format") or {}
    structured = response_format.get("type") == "json_schema"
    schema_name = (response_format.get("json_schema") or {}).get("name")
    answer = fake_llm_scripts.structured_reply(schema_name) or _answer(user_text, structured=structured)
    _log("chat.completions", body["model"], user_text, answer)
    base = {"id": f"chatcmpl-{uuid.uuid4().hex}", "created": int(time.time()), "model": body["model"]}
    usage = {
        "prompt_tokens": USAGE["input_tokens"],
        "completion_tokens": USAGE["output_tokens"],
        "total_tokens": USAGE["input_tokens"] + USAGE["output_tokens"],
    }
    if not body.get("stream"):
        return JSONResponse(
            {
                **base,
                "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}],
                "usage": usage,
            }
        )

    async def events():
        chunk = {**base, "object": "chat.completion.chunk"}
        for choice in (
            {"index": 0, "delta": {"role": "assistant", "content": answer}, "finish_reason": None},
            {"index": 0, "delta": {}, "finish_reason": "stop"},
        ):
            yield f"data: {json.dumps({**chunk, 'choices': [choice]})}\n\n"
        yield f"data: {json.dumps({**chunk, 'choices': [], 'usage': usage})}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")


# --------------------------------------------------------------------------- Anthropic Messages
async def anthropic_messages(request: Request) -> Response:
    body = await request.json()
    user_text = next(
        (_text(message.get("content")) for message in reversed(body["messages"]) if message.get("role") == "user"),
        "",
    )
    answer = _answer(user_text, structured=False)
    _log("messages", body["model"], user_text, answer)
    message = {
        "id": f"msg_{uuid.uuid4().hex}",
        "type": "message",
        "role": "assistant",
        "model": body["model"],
        "content": [{"type": "text", "text": answer}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {**USAGE, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
    }
    if not body.get("stream"):
        return JSONResponse(message)

    async def events():
        stream = [
            {"type": "message_start", "message": {**message, "content": [], "stop_reason": None}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": answer}},
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": USAGE["output_tokens"]},
            },
            {"type": "message_stop"},
        ]
        for payload in stream:
            yield f"event: {payload['type']}\ndata: {json.dumps(payload)}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")


# --------------------------------------------------------------------------- OpenAI Embeddings
EMBEDDING_DIMENSIONS = 1536
WORD = re.compile(r"[a-z0-9]+")


def _embed(text: str, dimensions: int) -> list[float]:
    """Deterministic hashed bag of words: texts sharing words get nearby vectors, so KB search ranks."""
    vector = [0.0] * dimensions
    for word in WORD.findall(text.lower()):
        digest = hashlib.blake2b(word.encode(), digest_size=8).digest()
        vector[int.from_bytes(digest[:4], "big") % dimensions] += 1.0 if digest[4] % 2 else -1.0
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    if not any(vector):
        vector[0] = 1.0
    return [value / norm for value in vector]


async def embeddings(request: Request) -> Response:
    body = await request.json()
    inputs = body["input"] if isinstance(body["input"], list) else [body["input"]]
    dimensions = body.get("dimensions") or EMBEDDING_DIMENSIONS
    data = []
    for index, text in enumerate(inputs):
        vector = _embed(str(text), dimensions)
        if body.get("encoding_format") == "base64":
            embedding: Any = base64.b64encode(struct.pack(f"<{dimensions}f", *vector)).decode()
        else:
            embedding = vector
        data.append({"object": "embedding", "index": index, "embedding": embedding})
    _log("embeddings", body["model"], " | ".join(str(text) for text in inputs), f"{len(inputs)} vectors")
    tokens = sum(len(str(text).split()) for text in inputs) or 1
    return JSONResponse(
        {
            "object": "list",
            "model": body["model"],
            "data": data,
            "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
        }
    )


# --------------------------------------------------------------------------- provider model discovery
CATALOG = Path(__file__).resolve().parents[2] / "agentflow_core" / "llm" / "catalog" / "models.json"
LISTED_MODELS = sorted(
    {
        model_id.split("/", 1)[1]
        for model_id, entry in json.loads(CATALOG.read_text())["models"].items()
        if entry["spec"]["provider"] in {"openai", "anthropic"}
    }
    | {"text-embedding-3-small", "text-embedding-3-large"}
)
LIMITED_OUT = "gpt-5.4-mini"


async def models(request: Request) -> Response:
    """Model discovery for OpenAI (Bearer) and Anthropic (x-api-key); the key's marker picks the answer."""
    bearer = request.headers.get("authorization", "").removeprefix("Bearer ")
    scheme, key = ("x-api-key", request.headers["x-api-key"]) if "x-api-key" in request.headers else ("bearer", bearer)
    rejected, limited = "-rejected-" in key, "-limited-" in key
    listed = [model for model in LISTED_MODELS if not (limited and model == LIMITED_OUT)]
    _log("models", "", "", "401" if rejected else f"{len(listed)} models", auth=scheme, key_last_four=key[-4:])
    if rejected:
        return JSONResponse({"error": {"message": "Incorrect API key provided", "code": "invalid_api_key"}}, 401)
    return JSONResponse({"object": "list", "data": [{"id": model, "object": "model"} for model in listed]})


async def register_script(request: Request) -> Response:
    fake_llm_scripts.register(await request.json())
    return JSONResponse({"ok": True})


async def release_script(request: Request) -> Response:
    fake_llm_scripts.releases[request.path_params["token"]].set()
    return JSONResponse({"ok": True})


async def requests_seen(_request: Request) -> Response:
    return JSONResponse({"requests": seen})


async def health(_request: Request) -> Response:
    return JSONResponse({"status": "ok"})


async def unrouted(request: Request) -> Response:
    print(json.dumps({"api": "unrouted", "method": request.method, "path": request.url.path}), flush=True)
    return JSONResponse({"error": {"message": f"unscripted provider route {request.url.path}"}}, status_code=404)


app = Starlette(
    routes=[
        Route("/health", health),
        Route("/__e2e/requests", requests_seen),
        Route("/__e2e/scripts", register_script, methods=["POST"]),
        Route("/__e2e/release/{token}", release_script, methods=["POST"]),
        Route("/v1/responses", responses, methods=["POST"]),
        Route("/v1/chat/completions", chat_completions, methods=["POST"]),
        Route("/v1/messages", anthropic_messages, methods=["POST"]),
        Route("/v1/embeddings", embeddings, methods=["POST"]),
        Route("/v1/models", models),
        Route("/{path:path}", unrouted, methods=["GET", "POST"]),
    ]
)
