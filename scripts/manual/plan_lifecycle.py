"""Manually exercise the live plan-lifecycle HTTP workflow.

This replaces two dead suites (``test_planning_workflow.py`` and
``test_plan_update_scenario.py``) that POSTed routes which no longer exist and
so 404'd unconditionally: they hit ``/agents/{id}/chat`` (missing the ``/api/v1``
mount), ``/agent/{id}/tools/planning/run`` (never a route), invented ad-hoc
``conversation_id``s where ``/chat`` now requires a pre-created conversation, and
hardcoded a MainAgent UUID.

Everything here goes through the shipping surface:

- resolve MainAgent's id from ``GET /api/v1/agents`` (no hardcoded UUID),
- create a conversation via ``POST /api/v1/conversations``,
- chat via ``POST /api/v1/agents/{id}/chat`` with ``stream=false, verbose=true``,
- edit a plan via ``PATCH /api/v1/artifacts/{id}/content``,
- read the plan back via ``GET /api/v1/conversations/{id}/artifacts``.

The checks are about structure — a plan exists, ids are ``step_N``, orders
equal their index, the content version increments, and a user-removed step
stays removed — never about the LLM's prose.

Runs only against a live local backend (``BASE_URL``, default
``http://localhost:8000``) started with dev-auth bypass
(``DEV_AUTH_BYPASS=true`` and ``DEV_TENANT_NAME`` set, e.g.
``DEV_TENANT_NAME=agentflow``). With the bypass on and no ``Authorization`` header,
requests run as the ``dev|local-dev-user`` principal. This is intentionally a
manual diagnostic because plan creation depends on live model tool selection.
"""

from __future__ import annotations

import os
import re
from typing import Any
import uuid

import requests

BASE_URL = os.environ.get("AGENTFLOW_BASE_URL", "http://localhost:8000").rstrip("/")

# A non-stream chat turn blocks until the whole agent run (real LLM + tools)
# finishes; the rest of the calls are cheap CRUD.
_CHAT_TIMEOUT_SEC = 300.0
_CRUD_TIMEOUT_SEC = 30.0

_STEP_ID_RE = re.compile(r"^step_\d+$")
_PLAN_STATUSES = {"pending", "in_progress", "completed"}


# --------------------------------------------------------------------------- #
# HTTP helpers                                                                 #
# --------------------------------------------------------------------------- #
def _url(path: str) -> str:
    return f"{BASE_URL}{path}"


def _get(path: str, *, timeout: float = _CRUD_TIMEOUT_SEC) -> Any:
    response = requests.get(_url(path), timeout=timeout)
    response.raise_for_status()
    return response.json()


def _post(path: str, payload: dict[str, Any], *, timeout: float = _CRUD_TIMEOUT_SEC) -> Any:
    response = requests.post(_url(path), json=payload, timeout=timeout)
    response.raise_for_status()
    return response.json()


def _patch(path: str, payload: dict[str, Any], *, timeout: float = _CRUD_TIMEOUT_SEC) -> Any:
    response = requests.patch(_url(path), json=payload, timeout=timeout)
    response.raise_for_status()
    return response.json()


def _new_message_id() -> str:
    return f"up_{uuid.uuid4().hex[:12]}"


# --------------------------------------------------------------------------- #
# API operations                                                              #
# --------------------------------------------------------------------------- #
def _create_conversation(agent_id: str, title: str) -> str:
    body = _post("/api/v1/conversations", {"agent_id": agent_id, "title": title})
    conversation = body["conversation"]
    conversation_id = conversation["id"]
    assert isinstance(conversation_id, str) and conversation_id.startswith("conv_"), conversation
    return conversation_id


def _chat(agent_id: str, conversation_id: str, message: str) -> list[dict[str, Any]]:
    body = _post(
        f"/api/v1/agents/{agent_id}/chat",
        {
            "message": message,
            "conversation_id": conversation_id,
            "message_id": _new_message_id(),
            "stream": False,
            "verbose": True,
        },
        timeout=_CHAT_TIMEOUT_SEC,
    )
    events = body["events"]
    assert isinstance(events, list), body
    return events


def _draft_plan_artifact(conversation_id: str) -> dict[str, Any]:
    artifacts = _get(f"/api/v1/conversations/{conversation_id}/artifacts")
    plans = [a for a in artifacts if a.get("artifact_type") == "draft_plan"]
    assert plans, f"no draft_plan artifact found for {conversation_id}: {[a.get('artifact_type') for a in artifacts]}"
    # Most-recently-updated plan is the active one (matches the SPA's chrome).
    plans.sort(key=lambda a: (a.get("updated_at") or "", a.get("created_at") or ""))
    return plans[-1]


# --------------------------------------------------------------------------- #
# Verbose-event readers (identity comes from the START event's ``content.name``,
# which is the canonical tool name regardless of display label overrides)      #
# --------------------------------------------------------------------------- #
def _tool_starts(events: list[dict[str, Any]], tool_name: str) -> list[dict[str, Any]]:
    return [
        e
        for e in events
        if e.get("type") == "start" and isinstance(e.get("content"), dict) and e["content"].get("name") == tool_name
    ]


def _end_result_for_call(events: list[dict[str, Any]], call_id: str) -> Any:
    for e in events:
        if e.get("type") == "end" and e.get("call_id") == call_id and isinstance(e.get("content"), dict):
            return e["content"].get("result")
    return None


def _planning_result(events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The plan payload from the planning tool's end-event, or ``None``."""
    for start in _tool_starts(events, "planning"):
        result = _end_result_for_call(events, start.get("call_id"))
        if isinstance(result, dict) and "steps" in result:
            return result
    return None


def _assert_step_structure(steps: list[dict[str, Any]]) -> None:
    assert isinstance(steps, list) and steps
    for index, step in enumerate(steps):
        assert _STEP_ID_RE.fullmatch(step["id"]), step
        assert step["order"] == index, step
        assert step["status"] in _PLAN_STATUSES, step
        assert isinstance(step["content"], str) and step["content"].strip(), step


def _edit_remove_pending_add_new(
    content: dict[str, Any],
    *,
    removed_id: str,
    added_content: str,
) -> tuple[dict[str, Any], str]:
    """Build a whole-content edit that drops ``removed_id`` and appends a new step.

    Mirrors the sidebar's persist payload: full content, ``version = base + 1``,
    ``order`` re-normalized to the list index, a fresh unique ``step_N`` id.
    """
    surviving = [dict(step) for step in content["steps"] if step["id"] != removed_id]
    existing_numbers = [int(step["id"].split("_")[1]) for step in content["steps"]]
    added_id = f"step_{max(existing_numbers) + 1}"
    surviving.append({"id": added_id, "content": added_content, "status": "pending", "order": 0})
    for index, step in enumerate(surviving):
        step["order"] = index
    edited = {
        "plan_uuid": content["plan_uuid"],
        "version": content["version"] + 1,
        "original_query": content["original_query"],
        "steps": surviving,
    }
    return edited, added_id


# --------------------------------------------------------------------------- #
# Live prerequisites                                                           #
# --------------------------------------------------------------------------- #
def _require_live_backend() -> None:
    """Fail clearly when no backend answers ``/health``."""
    try:
        response = requests.get(_url("/health"), timeout=5.0)
    except requests.RequestException as exc:
        raise RuntimeError(f"No AgentFlow backend reachable at {BASE_URL} ({exc}).") from exc
    if response.status_code != 200:
        raise RuntimeError(f"AgentFlow backend at {BASE_URL} is unhealthy (HTTP {response.status_code}).")


def _main_agent_id() -> str:
    agents = _get("/api/v1/agents")
    main = next((a for a in agents if a.get("name") == "MainAgent"), None)
    if main is None:
        raise RuntimeError("MainAgent is not present; bootstrap the target tenant before running this diagnostic.")
    agent_id = main["id"]
    assert isinstance(agent_id, str) and agent_id, main
    return agent_id


def _create_pending_plan(agent_id: str, title: str) -> tuple[str, dict[str, Any], list[dict[str, Any]]]:
    """Create a conversation whose plan exists with every step still pending.

    Returns ``(conversation_id, draft_plan_artifact, creation_turn_events)``.
    """
    conversation_id = _create_conversation(agent_id, title)
    events = _chat(
        agent_id,
        conversation_id,
        "Use the planning tool to create a 4-step plan for preparing a quarterly "
        "business review for a customer account. Only create the plan — do not "
        "start, execute, complete, or update any steps yet.",
    )
    artifact = _draft_plan_artifact(conversation_id)
    return conversation_id, artifact, events


# --------------------------------------------------------------------------- #
# Scenario A (deterministic half) — a plan is created and reaches the sidebar   #
# --------------------------------------------------------------------------- #
def _check_plan_creation_produces_wellformed_artifact(main_agent_id: str) -> None:
    """The planning tool emits a well-formed plan end-event and a draft_plan
    artifact appears for the conversation.

    This is the route/creation sentinel: it drives the full surface the two
    deleted suites got wrong — create-conversation, ``/api/v1`` chat, verbose
    tool events, and the artifacts read — so any of those routes 404'ing again
    fails here hard (not silently).
    """
    _conversation_id, artifact, events = _create_pending_plan(main_agent_id, "Plan lifecycle — creation")

    plan = _planning_result(events)
    assert plan is not None, "planning tool must emit an end-event with a steps payload"
    assert plan["plan_uuid"]
    assert plan["version"] == 1
    _assert_step_structure(plan["steps"])
    assert all(step["status"] == "pending" for step in plan["steps"]), "a fresh, unexecuted plan starts all-pending"

    content = artifact["content"]
    _assert_step_structure(content["steps"])
    assert content["plan_uuid"] == plan["plan_uuid"], "the sidebar artifact must be the plan the tool just produced"
    assert {step["id"] for step in content["steps"]} == {step["id"] for step in plan["steps"]}


# --------------------------------------------------------------------------- #
# Scenario B (deterministic half) — a user edit persists and supersedes a step #
# --------------------------------------------------------------------------- #
def _check_user_edit_persists_and_supersedes_pending_step(main_agent_id: str) -> None:
    conversation_id, artifact, _events = _create_pending_plan(main_agent_id, "Plan edit — persistence")
    content = artifact["content"]
    base_version = content["version"]
    _assert_step_structure(content["steps"])

    pending = [step for step in content["steps"] if step["status"] == "pending"]
    assert pending, "a freshly created, unexecuted plan must have pending steps to edit"
    removed = pending[-1]

    edited, added_id = _edit_remove_pending_add_new(
        content,
        removed_id=removed["id"],
        added_content="Draft an executive summary the user asked for",
    )
    patched = _patch(
        f"/api/v1/artifacts/{artifact['id']}/content",
        {"content": edited, "expectedVersion": base_version},
    )

    patched_content = patched["content"]
    assert patched_content["version"] == base_version + 1, "the optimistic version must increment by one"
    _assert_step_structure(patched_content["steps"])
    patched_ids = {step["id"] for step in patched_content["steps"]}
    assert removed["id"] not in patched_ids, "the user-removed step must be gone from the plan"
    assert added_id in patched_ids, "the user-added step must be present in the plan"

    # The edit is durable, not just echoed in the PATCH response.
    refetched = _draft_plan_artifact(conversation_id)["content"]
    assert refetched["version"] == base_version + 1
    assert removed["id"] not in {step["id"] for step in refetched["steps"]}
    assert added_id in {step["id"] for step in refetched["steps"]}


def main() -> None:
    _require_live_backend()
    main_agent_id = _main_agent_id()
    _check_plan_creation_produces_wellformed_artifact(main_agent_id)
    _check_user_edit_persists_and_supersedes_pending_step(main_agent_id)
    print("Plan lifecycle manual checks passed.")


if __name__ == "__main__":
    main()
