"""Live plan-lifecycle integration suite driving the real HTTP API.

This replaces two dead suites (``test_planning_workflow.py`` and
``test_plan_update_scenario.py``) that POSTed routes which no longer exist and
so 404'd unconditionally: they hit ``/agent/{id}/chat`` (missing the ``/api/v1``
mount), ``/agent/{id}/tools/planning/run`` (never a route), invented ad-hoc
``conversation_id``s where ``/chat`` now requires a pre-created conversation, and
hardcoded a MainAgent UUID.

Everything here goes through the shipping surface:

- resolve MainAgent's id from ``GET /api/v1/agents`` (no hardcoded UUID),
- create a conversation via ``POST /api/v1/conversations``,
- chat via ``POST /api/v1/agent/{id}/chat`` with ``stream=false, verbose=true``,
- edit a plan via ``PATCH /api/v1/artifacts/{id}/content``,
- read the plan back via ``GET /api/v1/artifacts/conversation/{id}``.

The assertions are about structure — a plan exists, statuses advanced, ids are
``step_N``, orders equal their index, the content version increments, a
user-removed step stays removed — never about the LLM's prose.

Runs only against a live local backend (``BASE_URL``, default
``http://localhost:8000``) started with dev-auth bypass
(``DEV_AUTH_BYPASS=true`` and ``DEV_TENANT_NAME`` set, e.g.
``DEV_TENANT_NAME=syncly``). With the bypass on and no ``Authorization`` header,
requests run as the ``dev|local-dev-user`` principal. When no backend is
reachable the whole module skips (never errors), matching the other
``integration``/``slow`` HTTP suites.
"""

from __future__ import annotations

import os
import re
from typing import Any
import uuid

import pytest
import requests

pytestmark = [pytest.mark.integration, pytest.mark.slow, pytest.mark.streaming]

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
        f"/api/v1/agent/{agent_id}/chat",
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
    artifacts = _get(f"/api/v1/artifacts/conversation/{conversation_id}")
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


def _update_plan_inputs(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The ``input`` arg (``{plan_uuid, updates:[...]}``) of every update_plan call."""
    inputs: list[dict[str, Any]] = []
    for start in _tool_starts(events, "update_plan"):
        payload = start["content"].get("input")
        if isinstance(payload, dict):
            inputs.append(payload)
    return inputs


def _targeted_step_ids(update_inputs: list[dict[str, Any]]) -> list[str]:
    ids: list[str] = []
    for payload in update_inputs:
        for update in payload.get("updates") or []:
            step_id = update.get("step_id") if isinstance(update, dict) else None
            if isinstance(step_id, str):
                ids.append(step_id)
    return ids


def _error_messages(events: list[dict[str, Any]]) -> list[str]:
    messages: list[str] = []
    for e in events:
        if e.get("type") == "error" and isinstance(e.get("content"), dict):
            message = e["content"].get("error_message")
            if isinstance(message, str):
                messages.append(message)
    return messages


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
# Fixtures                                                                     #
# --------------------------------------------------------------------------- #
@pytest.fixture(scope="session", autouse=True)
def _live_backend() -> None:
    """Skip the whole module cleanly when no backend answers ``/health``."""
    try:
        response = requests.get(_url("/health"), timeout=5.0)
    except requests.RequestException as exc:
        pytest.skip(f"No agentflow backend reachable at {BASE_URL} ({exc}).")
    if response.status_code != 200:
        pytest.skip(f"agentflow backend at {BASE_URL} is unhealthy (HTTP {response.status_code}).")


@pytest.fixture(scope="session")
def main_agent_id() -> str:
    agents = _get("/api/v1/agents")
    main = next((a for a in agents if a.get("name") == "MainAgent"), None)
    if main is None:
        pytest.skip("MainAgent is not present — tenant is not bootstrapped.")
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
def test_plan_creation_produces_wellformed_artifact(main_agent_id: str) -> None:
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
# Scenario A (behavioral half) — statuses advance DURING the turn, not at the   #
# end. Discipline is prompt-only with no server-side enforcement               #
# (tickets/plan-tool/09), so a healthy agent advances statuses (verified live)  #
# but a given turn may skip update_plan; xfail(strict=False) keeps that         #
# nondeterminism green-or-xfail instead of a flaky red.                         #
# --------------------------------------------------------------------------- #
@pytest.mark.xfail(
    strict=False,
    reason=(
        "tickets/plan-tool/09: advancing step statuses during work is prompt-only with no "
        "server-side enforcement, so whether the agent calls update_plan mid-turn is "
        "nondeterministic across live runs. Assertions stay strict; xfail(strict=False) "
        "tolerates the skip-runs without going red and xpasses when the agent tracks properly."
    ),
)
def test_plan_statuses_advance_during_work(main_agent_id: str) -> None:
    conversation_id = _create_conversation(main_agent_id, "Plan lifecycle — advancement")
    events = _chat(
        main_agent_id,
        conversation_id,
        "I am verifying the live plan tracker end to end, so I need every step "
        "tracked explicitly. First, use the planning tool to create a 3-step plan "
        "to draft a short blog-post outline about the benefits of automated "
        "testing. Then execute the plan one step at a time in THIS SAME TURN, and "
        "keep the tracker in sync as you go: before you work a step you MUST call "
        "update_plan with start_step for that step, and the moment you finish it "
        "you MUST call update_plan with complete_step for that step. Do the "
        "outline writing yourself directly in your reply. Keeping the plan's "
        "statuses current with update_plan is the whole point of this request, so "
        "do not skip those calls, do not batch them all at the end, and do not "
        "delegate or use any other tools.",
    )

    plan = _planning_result(events)
    assert plan is not None, "planning tool must emit an end-event with a steps payload"

    # update_plan was called at least once DURING the turn, targeting real ids.
    update_inputs = _update_plan_inputs(events)
    assert update_inputs, "agent must call update_plan during the turn to advance step statuses"
    plan_step_ids = {step["id"] for step in plan["steps"]}
    targeted = _targeted_step_ids(update_inputs)
    assert targeted, "update_plan calls must target concrete step ids"
    assert set(targeted) <= plan_step_ids, f"update_plan targeted unknown step ids: {targeted} not in {plan_step_ids}"

    # The persisted plan shows advancement, not an untouched v1 snapshot.
    content = _draft_plan_artifact(conversation_id)["content"]
    _assert_step_structure(content["steps"])
    assert content["version"] > 1, "advancing statuses must bump the plan version past the initial v1"
    assert any(step["status"] in {"in_progress", "completed"} for step in content["steps"]), (
        "at least one executed step must be in_progress/completed after the turn"
    )


# --------------------------------------------------------------------------- #
# Scenario B (deterministic half) — a user edit persists and supersedes a step #
# --------------------------------------------------------------------------- #
def test_user_edit_persists_and_supersedes_pending_step(main_agent_id: str) -> None:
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


# --------------------------------------------------------------------------- #
# Scenario B (behavioral half) — the edit must reach the agent's next turn      #
# --------------------------------------------------------------------------- #
@pytest.mark.xfail(
    strict=False,
    reason=(
        "P0 (tickets/plan-tool/01 and /03): a mid-conversation user edit is delivered "
        "as a status-less, unattributed, single in-place summary the running turn never "
        "re-reads, so the agent ToolErrors on and re-adds the user-removed step. Companion "
        "PRs fix the delivery; this xfail flips to xpass once they land."
    ),
)
def test_user_edit_reaches_agent_on_next_turn(main_agent_id: str) -> None:
    conversation_id, artifact, _events = _create_pending_plan(main_agent_id, "Plan edit — next turn")
    content = artifact["content"]
    base_version = content["version"]

    pending = [step for step in content["steps"] if step["status"] == "pending"]
    assert len(pending) >= 3, "need enough pending steps to remove a middle one and still have work"
    # Remove a MIDDLE pending step: the stale-view bug shows up when the agent
    # walks the plan from its own (pre-edit) tool-result memory and hits the
    # deleted step. Removing an end step lets natural first/last ordering dodge
    # it; a middle removal forces the collision if the agent's view is stale.
    removed = pending[len(pending) // 2]

    edited, _added_id = _edit_remove_pending_add_new(
        content,
        removed_id=removed["id"],
        added_content="Compile a one-paragraph executive summary",
    )
    _patch(
        f"/api/v1/artifacts/{artifact['id']}/content",
        {"content": edited, "expectedVersion": base_version},
    )

    # Force the agent to walk EVERY current step and set its status — this is
    # where a stale view bites (it references the deleted step from memory). We
    # forbid research/other tools so the turn stays cheap and the plan-tracking
    # signal surfaces without an open-ended run timing the request out.
    events = _chat(
        main_agent_id,
        conversation_id,
        "Continue the plan without doing any research, delegation, or other "
        "tools. Go through the plan's current steps in order and use update_plan "
        "to mark each step's status accurately: start the next unfinished step "
        "with start_step. Work only the steps that are in the plan right now; do "
        "not recreate the plan or re-add any step that is no longer in it.",
    )

    # No ToolError mentioning the user-removed step id (the stale-view symptom).
    errors = _error_messages(events)
    assert not any(removed["id"] in message for message in errors), (
        f"agent hit a ToolError on the user-removed step {removed['id']}: {errors}"
    )

    # Every update_plan the agent issued this turn targets a surviving id.
    for payload in _update_plan_inputs(events):
        for update in payload.get("updates") or []:
            step_id = update.get("step_id") if isinstance(update, dict) else None
            assert step_id != removed["id"], f"agent targeted the user-removed step {removed['id']}"

    # The removed step is not resurrected — neither its id nor its exact text.
    final = _draft_plan_artifact(conversation_id)["content"]
    final_ids = {step["id"] for step in final["steps"]}
    final_text = " ".join(step["content"] for step in final["steps"])
    assert removed["id"] not in final_ids, "the removed step id reappeared in the plan"
    assert removed["content"] not in final_text, "the removed step's text was re-added under a new id"
