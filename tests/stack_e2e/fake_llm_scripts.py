"""Per-test scripted turns for ``fake_llm_provider.py`` (OpenAI Responses API).

A test registers a script and puts ``STACK_E2E_SCRIPT <token>`` in its chat message::

    provider.post("/__e2e/scripts", json={"token": token, "steps": [
        {"tool": "calculator", "arguments": {"number1": 2, "number2": 3, "operator": "+"}},
        {"text": "STACK_E2E_DONE {tool_output}"},
    ]})

Each model request that carries tools and whose input holds that marker in a
user message is answered with step ``n``, where ``n`` is the number of
assistant tool-call rounds already in the input after that message (or, for a
``previous_response_id`` continuation carrying tool results, one more than the
step that answered the previous response). So step 0
answers the user turn, step 1 answers after the first round of tool results,
and so on; past the last step the model says ``OK.``. Requests without tools
(titles, summaries) never consume a step.

A run that starts over from the marker (a goal's background resume turn sees
the objective again) replays ``steps``. Register ``"turns": [[...], [...]]``
instead to script each such run separately: every fresh step-0 request starts
the next turn, and turns past the last one answer ``OK.``. Registering a token
again replaces its steps but keeps its turn count, so a test can script a later
turn once it knows server-assigned ids.

Step shapes:

* ``{"tool": name, "arguments": {...}}`` or ``{"tool_calls": [{"name", "arguments"}, ...]}``
  — call tools (the tool must be offered in the request, else the model answers
  ``STACK_E2E_SCRIPT_ERROR``);
* ``{"text": "...", "chunks": n, "delay": seconds}`` — stream the text in ``n``
  deltas with ``delay`` seconds before each one (a slow, cancellable turn).
  ``{tool_output}`` in the text is replaced by the latest tool result, and
  ``{user_text}`` by the latest user message after the scripted one (empty if none),
  such as a follow-up turn's hidden prompt.
  Add ``"fail_after_chunks": k`` to stream only the first ``k`` deltas and then
  drop the connection (a provider failing mid-stream; retries fail the same way).
  Add ``"hold_after_chunks": k`` to stream the first ``k`` deltas and send the rest only after
  ``POST /__e2e/release/<token>``, so a test can look at a half-streamed answer without a race.

A structured-output reply is queued with ``{"schema": <json_schema name>, "content": {...}}``
instead of ``token``/``steps``: the next request asking for that schema (Responses
or Chat Completions, tools or not) gets ``content`` as its JSON answer, once.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
import json
import re
import time
from typing import Any
import uuid

from starlette.responses import JSONResponse, Response, StreamingResponse

SCRIPT = re.compile(r"STACK_E2E_SCRIPT ([A-Za-z0-9_-]+)")
ECHO = re.compile(r"STACK_E2E_ECHO ([A-Za-z0-9_-]+)")
scripts: dict[str, list[list[dict[str, Any]]] | list[dict[str, Any]]] = {}
turns_started: dict[str, int] = {}
structured: dict[str, list[Any]] = {}  # json_schema name -> queued one-shot replies
served: dict[str, tuple[str, int, int]] = {}  # response id -> (token, turn, step) for previous_response_id chains
releases: defaultdict[str, asyncio.Event] = defaultdict(asyncio.Event)  # token -> its held stream may finish


def register(payload: dict[str, Any]) -> None:
    if "schema" in payload:
        structured.setdefault(payload["schema"], []).append(payload["content"])
        return
    token = payload["token"]
    assert isinstance(token, str) and SCRIPT.fullmatch(f"STACK_E2E_SCRIPT {token}"), token
    if "turns" in payload:
        turns = payload["turns"]
        assert isinstance(turns, list) and turns and all(isinstance(t, list) and t for t in turns), turns
        scripts[token] = turns
    else:
        steps = payload["steps"]
        assert isinstance(steps, list) and steps, steps
        scripts[token] = steps
    turns_started.setdefault(token, 0)


def structured_reply(schema_name: str | None) -> str | None:
    """The queued JSON reply for a structured-output request with this schema name, if any."""
    queue = structured.get(schema_name or "")
    return json.dumps(queue.pop(0)) if queue else None


def label(token: str, turn: int, index: int) -> str:
    return f"script {token} step {index}" if turn == 0 else f"script {token} turn {turn} step {index}"


def _steps(token: str, turn: int) -> list[dict[str, Any]]:
    script = scripts[token]
    if script and isinstance(script[0], list):
        return script[turn] if turn < len(script) else [{"text": "OK."}]
    return script


def _item_text(item: dict[str, Any]) -> str:
    content = item.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(part.get("text", "") for part in content if isinstance(part, dict))
    return ""


def _tool_names(tools: list[dict[str, Any]]) -> set[str]:
    return {tool.get("name") or (tool.get("function") or {}).get("name") for tool in tools}


def select(body: dict[str, Any]) -> tuple[str, int, int, dict[str, Any]] | None:
    """(token, turn, step index, step) for a scripted Responses request, else None."""
    tools = body.get("tools") or []
    items = body["input"] if isinstance(body["input"], list) else []
    if not tools or not items:
        return None
    start, token = None, None
    for index, item in enumerate(items):
        if item.get("role") == "user":
            match = SCRIPT.search(_item_text(item))
            if match and match.group(1) in scripts:
                start, token = index, match.group(1)
    if token is not None and any(
        item.get("role") == "user" and ECHO.search(_item_text(item)) and not SCRIPT.search(_item_text(item))
        for item in items[start + 1 :]
    ):
        # A later user message asks for a plain echo: a replayed history must not rerun an older script.
        return None
    has_tool_output = any(item.get("type") == "function_call_output" for item in items)
    if token is None and has_tool_output and body.get("previous_response_id") in served:
        # Stateful continuation: the input carries only the new tool results.
        token, turn, served_index = served[body["previous_response_id"]]
        start, rounds = -1, served_index + 1
    elif token is None:
        return None
    else:
        rounds, previous = 0, None
        for item in items[start + 1 :]:
            kind = item.get("type")
            if kind == "function_call" and previous != "function_call":
                rounds += 1
            previous = kind
        if rounds == 0:
            turns_started[token] += 1
        turn = turns_started[token] - 1
    steps = _steps(token, turn)
    step = steps[rounds] if rounds < len(steps) else {"text": "OK."}
    missing = sorted({call["name"] for call in _calls(step)} - _tool_names(tools))
    if missing:
        step = {"text": f"STACK_E2E_SCRIPT_ERROR tools not offered: {missing}; offered: {sorted(_tool_names(tools))}"}
    if "text" in step:
        outputs = [item.get("output") for item in items[start + 1 :] if item.get("type") == "function_call_output"]
        latest = outputs[-1] if outputs else ""
        latest = latest if isinstance(latest, str) else json.dumps(latest)
        step = {**step, "text": step["text"].replace("{tool_output}", latest)}
        if "{user_text}" in step["text"]:
            later = [_item_text(item) for item in items[start + 1 :] if item.get("role") == "user"]
            step["text"] = step["text"].replace("{user_text}", later[-1] if later else "")
    return token, turn, rounds, step


def _calls(step: dict[str, Any]) -> list[dict[str, Any]]:
    if "tool" in step:
        return [{"name": step["tool"], "arguments": step["arguments"]}]
    return step.get("tool_calls") or []


def function_call_items(step: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": f"fc_{uuid.uuid4().hex}",
            "type": "function_call",
            "status": "completed",
            "call_id": f"call_{uuid.uuid4().hex[:24]}",
            "name": call["name"],
            "arguments": json.dumps(call["arguments"]),
        }
        for call in _calls(step)
    ]


def text_chunks(step: dict[str, Any]) -> list[str]:
    text, count = step["text"], max(1, int(step.get("chunks", 1)))
    size = -(-len(text) // count)
    return [text[i : i + size] for i in range(0, len(text), size)] or [text]


async def respond(
    body: dict[str, Any], token: str, turn: int, index: int, step: dict[str, Any], *, usage: dict[str, int]
) -> Response:
    """Responses API answer (JSON or SSE) for one scripted step."""
    if "text" in step:
        chunks = text_chunks(step)
        items = [
            {
                "id": f"msg_{uuid.uuid4().hex}",
                "type": "message",
                "status": "completed",
                "role": "assistant",
                "content": [{"type": "output_text", "text": step["text"], "annotations": []}],
            }
        ]
    else:
        chunks, items = [], function_call_items(step)
    delay = float(step.get("delay", 0))
    response_id = f"resp_{uuid.uuid4().hex}"
    served[response_id] = (token, turn, index)
    completed = {
        "id": response_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": "completed",
        "model": body["model"],
        "output": items,
        "parallel_tool_calls": True,
        "tool_choice": body.get("tool_choice", "auto"),
        "tools": body.get("tools", []),
        "usage": {
            **usage,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": usage["input_tokens"] + usage["output_tokens"],
        },
        "error": None,
        "incomplete_details": None,
    }
    if not body.get("stream"):
        await asyncio.sleep(delay * len(chunks))
        return JSONResponse(completed)

    async def events():
        in_progress = {**completed, "status": "in_progress", "output": [], "usage": None}
        stream: list[dict[str, Any]] = [{"type": "response.created", "response": in_progress}]
        for output_index, item in enumerate(items):
            added = {**item, "status": "in_progress"}
            if item["type"] == "function_call":
                added["arguments"] = ""  # As OpenAI does: the arguments arrive only as deltas.
            stream.append({"type": "response.output_item.added", "output_index": output_index, "item": added})
            if item["type"] == "function_call":
                location = {"item_id": item["id"], "output_index": output_index}
                arguments = item["arguments"]
                stream.append({"type": "response.function_call_arguments.delta", **location, "delta": arguments})
                stream.append({"type": "response.function_call_arguments.done", **location, "arguments": arguments})
            else:
                location = {"item_id": item["id"], "output_index": output_index, "content_index": 0}
                stream.extend({"type": "response.output_text.delta", **location, "delta": chunk} for chunk in chunks)
                stream.append({"type": "response.output_text.done", **location, "text": step["text"]})
            stream.append({"type": "response.output_item.done", "output_index": output_index, "item": item})
        stream.append({"type": "response.completed", "response": completed})
        deltas = 0
        for sequence, payload in enumerate(stream):
            if payload["type"] == "response.output_text.delta":
                if deltas == step.get("fail_after_chunks"):
                    raise ConnectionAbortedError("scripted mid-stream provider failure")
                if deltas == step.get("hold_after_chunks"):
                    await releases[token].wait()
                deltas += 1
                if delay:
                    await asyncio.sleep(delay)
            yield f"event: {payload['type']}\ndata: {json.dumps({**payload, 'sequence_number': sequence})}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream")
