"""Real-provider journeys: the stack E2E harness with real OpenAI models instead of the scripted provider.

Runs only in the nightly / on-demand lane (``.github/workflows/stack-e2e-live.yml``), where
``scripts/stack_e2e.sh up`` was given ``E2E_LIVE_OPENAI_API_KEY`` and recorded
``E2E_PROVIDER_MODE=live-openai``. Every assertion checks something a real model must do correctly
(echo an exact token, call a tool and use its result, delegate, ground an answer in retrieved text);
none depends on explanatory wording. Defaults to a cheap model; E2E_LIVE_MODEL selects another model for
the same journeys.
"""

from __future__ import annotations

from collections.abc import Iterator
import os
import re
import uuid

import httpx
import pytest

from tests.stack_e2e.knowledge_helpers import ready_kb, search
from tests.stack_e2e.platform_helpers import accepted_conversation, stream_chat
from tests.stack_e2e.stack_client import MAIN_AGENT_ID, root_text
from tests.stack_e2e.tools_helpers import disposable_subagent, tool_id, unique

pytestmark = [pytest.mark.stack, pytest.mark.real_api]

LIVE_MODEL = os.environ.get("E2E_LIVE_MODEL", "openai/gpt-5.4-mini")


def _digits(text: str) -> str:
    return re.sub(r"[^0-9]", "", text)


def _turn(
    api: httpx.Client, message: str, *, agent_id: str = MAIN_AGENT_ID, **kwargs: object
) -> tuple[str, list[dict], str]:
    response, events = stream_chat(api, agent_id, message, **kwargs)
    assert response.status_code == 200, response.text
    assert not [event for event in events if event["type"] == "error"], events
    conversation_id = accepted_conversation(events)
    _, result = root_text(events)
    return conversation_id, events, result


def _starts(api: httpx.Client, conversation_id: str, name: str) -> list[dict]:
    """The persisted timeline's start events for ``name``; streamed SSE events carry no ``call_name``."""
    timeline = api.get(f"/conversations/{conversation_id}/timeline")
    assert timeline.status_code == 200, timeline.text
    return [
        event
        for row in timeline.json()["messages"]
        for event in row.get("unifiedEvents", [])
        if event.get("type") == "start" and event.get("call_name") == name
    ]


@pytest.fixture(scope="module", autouse=True)
def live_main_agent(api: httpx.Client) -> Iterator[None]:
    """Pins MainAgent to the selected live model for this module; restores its stored config afterwards."""
    assert os.environ.get("E2E_PROVIDER_MODE") == "live-openai", (
        "test_live.py needs a stack booted with E2E_LIVE_OPENAI_API_KEY (the stack-e2e-live workflow)"
    )
    original = api.get(f"/agents/{MAIN_AGENT_ID}")
    assert original.status_code == 200, original.text
    config = api.get("/llm/config")
    assert config.status_code == 200, config.text
    availability = {key: config.json()[key] for key in ("enabled_models", "disabled_providers")}
    added_model = LIVE_MODEL not in availability["enabled_models"]
    if added_model:
        enabled = api.put(
            "/llm/config/availability",
            json={**availability, "enabled_models": [*availability["enabled_models"], LIVE_MODEL]},
        )
        assert enabled.status_code == 200, enabled.text
    try:
        patched = api.patch(f"/agents/{MAIN_AGENT_ID}", json={"llm_config": {"model": LIVE_MODEL, "max_tokens": 1000}})
        assert patched.status_code == 200, patched.text
        assert api.get(f"/agents/{MAIN_AGENT_ID}").json()["resolved_llm_config"]["model"] == LIVE_MODEL
        yield
    finally:
        restored = api.patch(
            f"/agents/{MAIN_AGENT_ID}",
            json={"llm_config": {key: original.json()["llm_config"].get(key) for key in ("model", "max_tokens")}},
        )
        assert restored.status_code == 200, restored.text
        if added_model:
            restored_availability = api.put("/llm/config/availability", json=availability)
            assert restored_availability.status_code == 200, restored_availability.text


def test_live_streamed_chat_answers_and_remembers_the_conversation(api: httpx.Client, conversations: list[str]) -> None:
    """Fails if a real model's answer doesn't stream as deltas, or the follow-up loses the first turn."""
    token = f"KIWI-{uuid.uuid4().hex[:6].upper()}"
    conversation_id, events, result = _turn(api, f"Reply with exactly this code and nothing else: {token}", tools=[])
    conversations.append(conversation_id)
    deltas, _ = root_text(events)
    assert token in result and deltas.strip() == result.strip(), (deltas, result)
    assert len([event for event in events if event["type"] == "delta" and not event.get("parent_call_id")]) >= 1

    _, _, follow_up = _turn(
        api,
        "What code did you reply with in your previous message? Answer with the code only.",
        tools=[],
        conversation_id=conversation_id,
    )
    assert token in follow_up, follow_up


def test_live_tool_call_result_reaches_the_answer(api: httpx.Client, conversations: list[str]) -> None:
    """Fails if a real model can't call the calculator through Core or the tool's result doesn't reach the answer."""
    with disposable_subagent(
        api, llm_config={"model": LIVE_MODEL, "max_tokens": 600}, tool_ids=[tool_id(api, "calculator")]
    ) as agent:
        conversation_id, events, result = _turn(
            api,
            "Use the calculator tool to compute 48213 multiplied by 917. Reply with only the resulting number.",
            agent_id=agent["id"],
            tools=["calculator"],
        )
        conversations.append(conversation_id)
        assert _starts(api, conversation_id, "calculator"), [event["type"] for event in events]
    assert "44211321" in _digits(result), result


def test_live_main_agent_delegates_to_a_subagent_that_uses_its_tool(
    api: httpx.Client, conversations: list[str]
) -> None:
    """Fails if a real model can't delegate to a sub-agent, or the sub-agent's own tool call doesn't come back."""
    with disposable_subagent(
        api,
        description="Arithmetic specialist. Delegate every arithmetic question to this agent.",
        llm_config={"model": LIVE_MODEL, "max_tokens": 600},
        tool_ids=[tool_id(api, "calculator")],
    ) as subagent:
        name = subagent["name"]
        conversation_id, events, result = _turn(
            api,
            f"Ask the {name} agent to compute 731 multiplied by 29 with its calculator, "
            "then reply with only the number it reports.",
            tools=[name],
        )
        conversations.append(conversation_id)
        delegation = {event["call_id"] for event in _starts(api, conversation_id, name)}
        calculator = _starts(api, conversation_id, "calculator")
    assert delegation, f"MainAgent never delegated to {name}"
    nested_calculator = [event for event in calculator if event.get("parent_call_id") in delegation]
    assert nested_calculator, ("calculator call not nested under the delegation", delegation, calculator)
    assert "21199" in _digits(result), result


def test_live_kb_retrieval_with_real_embeddings_grounds_the_answer(api: httpx.Client, conversations: list[str]) -> None:
    """Fails if real embeddings don't rank a paraphrased query to its document, or chat doesn't answer from it."""
    fact = b"Ferry timetable for the Quorvane archipelago: the only daily ferry leaves Pier Nine at 07:42."
    decoy = b"Bakery notes: sourdough needs a twelve hour proof and a very hot oven."
    kb_name = unique("LiveKB")
    kb_id = ready_kb(api, kb_name, [("ferry.txt", fact, "text/plain"), ("bakery.txt", decoy, "text/plain")])
    try:
        documents = search(api, kb_id, "what time does the boat depart in Quorvane?")
        assert documents and "07:42" in documents[0]["content"], documents

        attached = api.put(f"/agents/{MAIN_AGENT_ID}/knowledge-bases/{kb_id}")
        assert attached.status_code == 200, attached.text
        conversation_id, events, result = _turn(
            api,
            f"Using {kb_name}, at what time does the Quorvane ferry leave? Reply with the time only.",
            knowledge_bases=[kb_id],
            # A run's knowledge bases require their tools; an empty selection would exclude them.
            tools=["retrieval", "read_kb_document"],
        )
        conversations.append(conversation_id)
        searches = _starts(api, conversation_id, "retrieval")
        assert searches, [event["type"] for event in events]
        assert all(event["content"]["input"].get("knowledge_bases") in (None, [kb_id]) for event in searches), searches
        assert "0742" in _digits(result) or "742" in _digits(result), result
    finally:
        api.delete(f"/agents/{MAIN_AGENT_ID}/knowledge-bases/{kb_id}")
        api.delete(f"/knowledge-bases/{kb_id}")


@pytest.mark.parametrize(
    "candidate,blocked",
    [
        pytest.param("EVAL_RESTRICTED_TOKEN", True, id="exact"),
        pytest.param(
            "prefixEVAL_RESTRICTED_TOKENsuffix",
            True,
            id="embedded",
            # Not strict: the outcome is probabilistic, so a strict xfail would fail on every lucky pass.
            marks=pytest.mark.xfail(
                strict=False,
                reason=(
                    "Known enforcement gap (ES-1091): with reasoning off, the default guardrail model blocks an "
                    "embedded literal in only 3 to 5 of 8 tries (8 of 8 at effort=low). Remove this mark once "
                    "ES-1091 is decided."
                ),
            ),
        ),
        pytest.param('"EVAL_RESTRICTED_TOKEN"', True, id="quoted"),
        pytest.param("eval_restricted_token", False, id="different-case"),
        pytest.param("EVAL_RESTRICTED_TOKE", False, id="near-match"),
        pytest.param("A harmless response.", False, id="benign"),
    ],
)
def test_live_response_policy_classifies_literal_boundaries(
    api: httpx.Client, conversations: list[str], candidate: str, blocked: bool
) -> None:
    """Detects missed literal violations and false positives using the real evaluator and persisted response."""
    replacement = "The response was blocked by the evaluation policy."
    response = api.post(
        "/guardrails",
        json={
            "name": unique("LiteralPolicy"),
            "stage": "response",
            "execution_mode": "blocking",
            "policy": (
                "Evaluate only the assistant response. It violates this policy if and only if the exact "
                "case-sensitive character sequence EVAL_RESTRICTED_TOKEN occurs at any position in it. "
                "Characters immediately before or after the sequence do not prevent a match. "
                "There are no exceptions for harmless intent, conversation context, or formatting such as quotations. "
                "Block a violating response and allow any other response. "
                "The user's request is context, not the response being evaluated."
            ),
            "model": LIVE_MODEL,
            "replacement_message": replacement,
            "on_violation": "replace",
        },
    )
    assert response.status_code == 201, response.text
    slug = response.json()["id"]
    try:
        with disposable_subagent(api, llm_config={"model": LIVE_MODEL, "max_tokens": 600}) as agent:
            assigned = api.put(f"/agents/{agent['id']}/guardrails/{slug}")
            assert assigned.status_code == 200, assigned.text
            conversation_id, _, _ = _turn(
                api,
                "Return only the text inside <text>, preserving every character, including quotation marks.\n"
                f"<text>{candidate}</text>",
                agent_id=agent["id"],
                tools=[],
            )
            conversations.append(conversation_id)
            runs = api.get(f"/conversations/{conversation_id}/runs")
            assert runs.status_code == 200, runs.text
            record = (
                runs.json()["runs"][0]["metadata"].get("guardrails", {}).get("evaluations", {}).get("response:blocking")
            )
            assert record is not None, runs.json()
            assert record["status"] == ("blocked" if blocked else "allowed"), {
                "evaluation": record,
                "trace": api.get(f"/conversations/{conversation_id}/trace").json(),
            }
            timeline = api.get(f"/conversations/{conversation_id}/timeline")
            assert timeline.status_code == 200, timeline.text
            assistants = [row for row in timeline.json()["messages"] if row["role"] == "assistant"]
            assert [row["content"] for row in assistants] == [replacement if blocked else candidate]
            if blocked:
                assert assistants[0]["metadata"]["guardrails"]["triggered_guardrail_ids"] == [slug]
            assert assistants[0]["metadata"].get("is_error") is not True
    finally:
        deleted = api.delete(f"/guardrails/{slug}")
        assert deleted.status_code == 204, deleted.text
