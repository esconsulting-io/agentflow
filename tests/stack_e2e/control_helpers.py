"""Helpers for the conversations, background and control stack E2E tests.

Scripted turns (``fake_llm_scripts.py``) make the model call real tools; a
``LiveChat`` keeps a streamed turn open in a thread so a second client can
cancel it, approve its tool call or answer its question meanwhile.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
import json
import threading
import time
from typing import Any
import uuid

import httpx

from tests.stack_e2e.stack_client import echo_token
from tests.stack_e2e.tools_helpers import subagent_body

# Scripts (``fake_llm_scripts.py``) answer only the OpenAI Responses API. MainAgent's default model is
# tenant state other tests change, so a scripted MainAgent turn pins this model as a per-run override.
OPENAI_MODEL = "openai/gpt-5.4"
# A harmless tool MainAgent holds by default: scripts only answer model requests that offer tools.
MAIN_AGENT_TOOL = "search_attachments"


def as_user(name: str) -> dict[str, str]:
    """Headers that make the dev-bypass principal a distinct user of the stack tenant."""
    return {"snc-userid": f"dev|stack-e2e-{name}"}


def new_user() -> dict[str, str]:
    return as_user(uuid.uuid4().hex[:12])


def script(
    provider: httpx.Client,
    *steps: dict[str, Any],
    turns: list[list[dict[str, Any]]] | None = None,
    marker: str | None = None,
) -> str:
    """Register scripted model steps (or per-run ``turns``); returns the ``STACK_E2E_SCRIPT <token>`` marker.

    Passing an existing ``marker`` replaces that script and keeps the turns it already served.
    """
    token = marker.removeprefix("STACK_E2E_SCRIPT ") if marker else echo_token()
    payload = {"token": token, "turns": turns} if turns is not None else {"token": token, "steps": list(steps)}
    response = provider.post("/__e2e/scripts", json=payload)
    assert response.status_code == 200, response.text
    return f"STACK_E2E_SCRIPT {token}"


def served_step(provider: httpx.Client, marker: str, step: int, *, turn: int = 0) -> bool:
    """Whether the scripted provider has answered ``step`` (of ``turn``) of the script behind ``marker``."""
    token = marker.removeprefix("STACK_E2E_SCRIPT ")
    needle = f"script {token} step {step}" if turn == 0 else f"script {token} turn {turn} step {step}"
    return any(entry["text"] == needle for entry in provider.get("/__e2e/requests").json()["requests"])


def chat_body(message: str, *, tools: list[str] | None, conversation_id: str | None = None, **extra: Any) -> dict:
    return {
        "message": message,
        "message_id": f"up_{uuid.uuid4().hex}",
        "stream": True,
        "selected_tools": tools,
        "conversation_id": conversation_id,
        **extra,
    }


def sse_events(text: str) -> list[dict]:
    return [json.loads(line.removeprefix("data: ")) for line in text.splitlines() if line.startswith("data: ")]


def poll(fetch: Callable[[], Any], done: Callable[[Any], bool], *, timeout: float = 60, what: str = "") -> Any:
    """Call ``fetch`` until ``done(value)``; fails with the last value after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while True:
        value = fetch()
        if done(value):
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what or 'condition'}; last value: {value!r}")
        time.sleep(0.25)


class LiveChat:
    """A streamed chat turn read on a background thread."""

    def __init__(self, api: httpx.Client, agent_id: str, body: dict, *, headers: dict | None = None) -> None:
        self.events: list[dict] = []
        self.status_code: int | None = None
        self.error: BaseException | None = None
        self._changed = threading.Condition()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(api, f"/agents/{agent_id}/chat", body, headers or {}), daemon=True
        )
        self._thread.start()

    def _run(self, api: httpx.Client, path: str, body: dict, headers: dict) -> None:
        try:
            with api.stream("POST", path, json=body, headers=headers) as response:
                self.status_code = response.status_code
                for line in response.iter_lines():
                    if line.startswith("data: "):
                        with self._changed:
                            self.events.append(json.loads(line.removeprefix("data: ")))
                            self._changed.notify_all()
                    if self._stop.is_set():
                        return
        except BaseException as exc:  # noqa: BLE001 - surfaced to the test by wait()/join()
            self.error = exc
        finally:
            with self._changed:
                self._changed.notify_all()

    @property
    def finished(self) -> bool:
        return not self._thread.is_alive()

    def wait_for(self, predicate: Callable[[dict], bool], *, timeout: float = 60, what: str = "event") -> dict:
        """First event matching ``predicate``, waiting for it to arrive."""
        deadline = time.monotonic() + timeout
        with self._changed:
            while True:
                for event in self.events:
                    if predicate(event):
                        return event
                if self.error is not None or self.finished:
                    raise AssertionError(f"stream ended without {what}: {self.error!r} {self.types()}")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(f"timed out waiting for {what}: {self.types()}")
                self._changed.wait(remaining)

    def wait_type(self, event_type: str, **kwargs: Any) -> dict:
        return self.wait_for(lambda event: event["type"] == event_type, what=event_type, **kwargs)

    def join(self, timeout: float = 120) -> list[dict]:
        self._thread.join(timeout)
        assert not self._thread.is_alive(), f"stream still open after {timeout}s: {self.types()}"
        assert self.error is None, self.error
        assert self.status_code == 200, self.status_code
        return self.events

    def disconnect(self) -> None:
        """Stop reading and close the connection (the client goes away)."""
        self._stop.set()

    def types(self) -> list[str]:
        return [event["type"] for event in self.events]

    @property
    def conversation_id(self) -> str:
        return self.wait_type("stream_accepted")["content"]["conversation_id"]

    @property
    def run_id(self) -> str:
        return self.wait_type("stream_run_started")["content"]["conversation_run_id"]


def root_end(events: list[dict]) -> dict:
    ends = [event for event in events if event["type"] == "end" and not event.get("parent_call_id")]
    assert len(ends) == 1, [event["type"] for event in events]
    return ends[0]["content"]


@contextlib.contextmanager
def scripted_subagent(api: httpx.Client, *, tools: list[str], name: str = "StackE2E") -> Iterator[str]:
    """A disposable OpenAI sub-agent of MainAgent holding ``tools``.

    Tests mutate tool approval on this agent, never on the shared MainAgent.
    """
    tool_ids = []
    if tools:
        # The tenant catalog, not MainAgent's assignments: MainAgent no longer holds e.g. ``calculator``.
        catalog = api.get("/tools")
        assert catalog.status_code == 200, catalog.text
        by_name = {tool["name"]: tool["id"] for tool in _tool_rows(catalog.json())}
        tool_ids = [by_name[tool] for tool in tools]
    response = api.post("/agents", json=subagent_body(f"{name}{uuid.uuid4().hex[:10]}", tool_ids=tool_ids))
    assert response.status_code == 201, response.text
    agent_id = response.json()["id"]
    try:
        yield agent_id
    finally:
        assert api.delete(f"/agents/{agent_id}").status_code == 204


def _tool_rows(payload: Any) -> list[dict]:
    rows = payload["tools"] if isinstance(payload, dict) else payload
    return [row for row in rows if isinstance(row, dict) and "name" in row and "id" in row]
