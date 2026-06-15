"""
Unit tests for the model_council tool.

Mocks: ArtifactService (DB) and the LLM service. Mocks ModelCouncilAgent.execute_as_tool
to return canned per-member text so we exercise the orchestration layer — bounds,
round sequencing, artifact update shape, synthesis streaming, error paths —
without paying for real LLM calls.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from framework.database.base import ArtifactData
from framework.services.artifact_service import ArtifactService

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_CONV_ID = "conv_test_council"
_MSG_ID = "msg_test_council"
_CALL_ID = "call_test_council"
_TENANT = "tenant_test"
_ART_ID = "art_council123"

_KWARGS: dict[str, Any] = {
    "conversation_id": _CONV_ID,
    "message_id": _MSG_ID,
    "call_id": _CALL_ID,
    "tenant_id": _TENANT,
}


def _make_artifact(content: dict[str, Any] | None = None) -> ArtifactData:
    return ArtifactData(
        id=_ART_ID,
        conversation_id=_CONV_ID,
        artifact_type="model_council",
        content=content or {},
        state={"stream_status": "in_progress"},
    )


def _cast_member(name: str, pov: Any, model: str, style: str) -> dict[str, Any]:
    return {"name": name, "pov": pov, "deliberation_style": style, "model": model}


def _json_response(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])


def _casting_response(casting_payload: dict) -> SimpleNamespace:
    return _json_response(casting_payload)


def _mock_llm_service(casting_payload: dict, synthesis_chunks: list[str]) -> SimpleNamespace:
    """Build a mock llm_service whose create_chat_completion handles both flows.

    The first call (stream=False, response_format present) returns the casting
    payload as JSON. The second call (stream=True) yields the synthesis chunks.
    """
    casting_response = _casting_response(casting_payload)

    async def _synthesis_stream():
        for piece in synthesis_chunks:
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=piece))])

    async def create_chat_completion(**kwargs):  # noqa: ARG001
        if kwargs.get("stream"):
            return _synthesis_stream()
        return casting_response

    return SimpleNamespace(create_chat_completion=create_chat_completion)


async def _run_tool(**overrides) -> list[dict[str, Any]]:
    from tools.internal.model_council import model_council

    kwargs = {**_KWARGS, **overrides.pop("kwargs", {})}
    results = []
    async for item in model_council(**overrides, **kwargs):
        if hasattr(item, "model_dump"):
            item = item.model_dump()
        results.append(item)
    return results


async def test_happy_path_council_size_2_rounds_1():
    """Full run with a minimal 2×1 council. Asserts every phase is reached and
    the final result has the expected shape."""
    casting = {
        "cast": [
            _cast_member(
                "Socrates",
                "risk-first — surface what could go wrong",
                "anthropic/claude-opus-4-6",
                "skeptical",
            ),
            _cast_member("Hypatia", "pragmatist — what actually ships", "openai/gpt-5.5", "pragmatic"),
        ]
    }

    created_artifact = _make_artifact()
    update_calls: list[dict[str, Any]] = []
    member_messages: list[str] = []

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):
        update_calls.append({"artifact_id": artifact_id, "content": dict(content)})
        return _make_artifact(content=dict(content))

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        """Fake one council member turn: yield an END with a canned per-model argument."""
        from framework.models.executable import Event, EventMetadata, EventType

        member_messages.append(kwargs["message"])
        text = f"Turn argument from model {kwargs['model']}."
        yield Event(
            type=EventType.END,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"result": text},
            metadata=EventMetadata(),
        )

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=created_artifact),
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(side_effect=_capture_update)),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock, return_value=created_artifact),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=_mock_llm_service(casting, ["The ", "Council ", "recommends ", "X."]),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_debater_events),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="Should we ship the new feature?", council_size=2, rounds=1)

    from tools.internal.model_council import model_council

    assert model_council.get().show_in_panel is True
    final = results[-1]
    assert final["type"] == "model_council_result"
    assert final["artifact_id"] == _ART_ID
    # ``artifact_type`` must round-trip on the final result so ToolDisplay can
    # resolve the re-open chip on a fresh page load (when the artifact store
    # hasn't been populated by a live fetch yet).
    assert final["artifact_type"] == "model_council"
    assert final["answer"].strip() == "The Council recommends X."
    assert final["cast"] == ["Socrates", "Hypatia"]
    assert final["judgment_type"] == ["consolidated_recommendation"]
    assert final["orchestration_mode"] == "round_robin"
    assert final["max_turns"] == 12
    assert final["rounds_run"] == 1
    assert final["turns_run"] == 2

    phases_seen = [r.get("phase") for r in results if "phase" in r]
    assert all(r["type"] == "artifact_progress" for r in results[:-1] if "phase" in r)
    result_deltas = [r for r in results if r.get("type") == "artifact_result_delta"]
    assert result_deltas
    assert result_deltas[-1]["state"]["stream_status"] == "complete"
    assert result_deltas[-1]["content"]["synthesis"] == "The Council recommends X."
    # Each phase transition must have been yielded at least once.
    assert "casting" in phases_seen
    assert "cast_assembled" in phases_seen
    assert "round_1_start" in phases_seen
    assert "round_1_turn" in phases_seen
    assert "synthesizing" in phases_seen
    assert "complete" in phases_seen

    # Final content update should carry the complete debate structure.
    final_content = update_calls[-1]["content"]
    assert final_content["phase"] == "complete"
    assert final_content["rounds"] == 1
    assert final_content["max_turns"] == 12
    assert final_content["orchestration_mode"] == "round_robin"
    assert final_content["judgment_type"] == ["consolidated_recommendation"]
    assert final_content["synthesis"] == "The Council recommends X."
    assert len(final_content["cast"]) == 2
    assert len(final_content["turns"]) == 2  # 2 council members × 1 round
    assert {turn["speaker"] for turn in final_content["turns"]} == {"Socrates", "Hypatia"}
    for turn in final_content["turns"]:
        assert turn["streaming"] is False
        assert turn["deliberation_style"] in {"skeptical", "pragmatic"}
        assert turn["argument"].startswith("Turn argument from model")
    assert any("YOUR DELIBERATION STYLE: skeptical" in message for message in member_messages)
    assert any("STYLE BEHAVIOR: withhold easy agreement" in message for message in member_messages)


async def test_model_council_llm_calls_use_long_tool_request_timeout():
    from tools.internal import model_council as council_module

    captured_calls: list[dict[str, Any]] = []
    casting = {
        "cast": [
            _cast_member("Socrates", "risk-first", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "pragmatic", "openai/gpt-5.5", "pragmatic"),
        ]
    }
    casting_response = _casting_response(casting)

    async def _synthesis_stream():
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Ship it."))])

    async def create_chat_completion(**kwargs):
        captured_calls.append(kwargs)
        if kwargs.get("stream"):
            return _synthesis_stream()
        return casting_response

    llm_service = SimpleNamespace(create_chat_completion=create_chat_completion)
    cast = await council_module._cast_council(llm_service, "Should we ship?", 2, "skeptical", _TENANT)

    artifact_content = {"cast": cast, "turns": [], "synthesis": ""}
    with patch.object(council_module, "_update_artifact", new=AsyncMock(return_value=_make_artifact(artifact_content))):
        synthesis_updates = [
            item
            async for item in council_module._stream_synthesis(
                llm_service,
                "Should we ship?",
                cast,
                [],
                ["consolidated_recommendation"],
                _TENANT,
                _ART_ID,
                _MSG_ID,
                artifact_content,
            )
        ]

    assert cast == casting["cast"]
    assert synthesis_updates[-1]["synthesis_text"] == "Ship it."
    assert [call["request_timeout"] for call in captured_calls] == [
        council_module.LLM_LONG_TOOL_REQUEST_TIMEOUT,
        council_module.LLM_LONG_TOOL_REQUEST_TIMEOUT,
    ]


async def test_casting_prompt_uses_historical_thinker_theme():
    from tools.internal._model_council_prompts import build_casting_prompt

    prompt = build_casting_prompt("What should we build next?", 3, "skeptical")

    assert "historical philosopher, mathematician, scientist, and polymath personas" in prompt
    assert "REQUESTED COUNCIL DELIBERATION STYLE:" in prompt
    assert "skeptical: withhold easy agreement" in prompt
    assert "consensus_seeking" not in prompt
    assert "evidence_first" not in prompt
    assert "Socrates" in prompt
    assert "Ada Lovelace" in prompt
    assert "Star Wars" not in prompt
    assert "Jedi" not in prompt


async def test_court_judgment_prompt_uses_justices_not_juries():
    from tools.internal._model_council_prompts import build_synthesis_prompt

    prompt = build_synthesis_prompt(
        "Should we ship?",
        [_cast_member("Socrates", "risk-first", "anthropic/claude-opus-4-6", "skeptical")],
        [{"round": 1, "speaker": "Socrates", "pov": "risk-first", "argument": "Ship, but slowly."}],
        ["majority_opinion", "dissenting_opinion"],
    )

    assert "Reporter of Decisions" in prompt
    assert "justices" in prompt
    assert "not a jury verdict" in prompt
    assert "## Judgment" in prompt
    assert "## Majority Opinion" in prompt
    assert "## Dissenting Opinion" in prompt
    assert "## Concurring Opinion" not in prompt


async def test_error_delta_uses_persisted_error_content():
    update_calls: list[dict[str, Any]] = []

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):  # noqa: ARG001
        update_calls.append(dict(content))
        return _make_artifact(content=dict(content))

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(side_effect=_capture_update)),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock, return_value=None),
        patch("tools.internal.model_council.ServiceRegistry.get", return_value=SimpleNamespace()),
        patch("tools.internal.model_council._cast_council", new=AsyncMock(side_effect=RuntimeError("casting down"))),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=2, rounds=1)

    error_deltas = [item for item in results if item.get("type") == "artifact_result_delta"]
    assert error_deltas[-1]["state"]["stream_status"] == "error"
    assert error_deltas[-1]["content"] == update_calls[-1]
    assert error_deltas[-1]["content"]["phase"] == "error"
    assert "casting down" in error_deltas[-1]["content"]["status_label"]


async def test_operation_cancelled_marks_artifact_cancelled_and_propagates():
    from framework.cancellation import OperationCancelled
    from tools.internal.model_council import model_council

    update_states: list[dict[str, Any]] = []

    async def _capture_state(*_args, **kwargs):
        state = kwargs.get("state") if "state" in kwargs else _args[1]
        update_states.append(dict(state))
        return _make_artifact()

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new_callable=AsyncMock),
        patch.object(ArtifactService, "update_artifact_state", new=AsyncMock(side_effect=_capture_state)),
        patch("tools.internal.model_council.ServiceRegistry.get", return_value=SimpleNamespace()),
        patch(
            "tools.internal.model_council._cast_council",
            new=AsyncMock(side_effect=OperationCancelled(_CALL_ID)),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
        pytest.raises(OperationCancelled),
    ):
        async for _ in model_council(question="x", council_size=2, rounds=1, **_KWARGS):
            pass

    assert {"stream_status": "cancelled"} in update_states


async def test_result_delta_fallback_preserves_conversation_id(monkeypatch):
    from tools.internal import _model_panel_artifacts as model_panel_artifacts, model_council as model_council_module

    monkeypatch.setattr(model_panel_artifacts, "artifact_result_delta_payload", lambda **_kwargs: None)

    payload = model_council_module._model_council_result_delta(
        "art_without_helper_payload",
        {"phase": "casting"},
        state={"stream_status": "in_progress"},
        conversation_id=_CONV_ID,
    )

    assert payload == {
        "type": "artifact_result_delta",
        "artifact_id": "art_without_helper_payload",
        "artifact_type": "model_council",
        "conversation_id": _CONV_ID,
        "content": {"phase": "casting"},
        "state": {"stream_status": "in_progress"},
    }


async def test_bounds_reject_out_of_range_values():
    """Out-of-range council_size/rounds/max_turns fail at the tool boundary."""
    with pytest.raises(Exception, match="council_size must be between 2 and 5"):
        await _run_tool(question="Big question", council_size=99, rounds=3)

    with pytest.raises(Exception, match="rounds must be between 1 and 4"):
        await _run_tool(question="Big question", council_size=3, rounds=99)

    with pytest.raises(Exception, match="max_turns must be between 1 and 20"):
        await _run_tool(question="Big question", council_size=3, rounds=3, max_turns=99)


async def test_orchestration_mode_schema_is_strict():
    from tools.internal.model_council import model_council

    schema = model_council.get().args_schema.model_json_schema()
    mode_schema = schema["properties"]["orchestration_mode"]
    max_turns_schema = schema["properties"]["max_turns"]

    assert mode_schema["default"] == "round_robin"
    assert mode_schema["enum"] == ["round_robin", "directed", "independent"]
    assert max_turns_schema["default"] == 12
    assert max_turns_schema["minimum"] == 1
    assert max_turns_schema["maximum"] == 20

    with pytest.raises(Exception, match="orchestration_mode"):
        await _run_tool(question="Big question", council_size=3, rounds=1, orchestration_mode="chaos")


async def test_deliberation_style_is_strict_tool_enum():
    from tools.internal.model_council import model_council

    schema = model_council.get().args_schema.model_json_schema()
    style_schema = schema["properties"]["deliberation_style"]

    assert style_schema["default"] == "balanced"
    assert style_schema["enum"] == [
        "balanced",
        "adversarial",
        "skeptical",
        "grounded",
        "contemplative",
        "methodical",
        "pragmatic",
        "creative",
    ]
    assert "consensus_seeking" not in style_schema["enum"]
    assert "evidence_first" not in style_schema["enum"]

    with pytest.raises(Exception, match="deliberation_style"):
        await _run_tool(question="Big question", council_size=3, rounds=1, deliberation_style="evidence_first")


async def test_judgment_type_is_strict_tool_selection():
    from tools.internal.model_council import model_council

    schema = model_council.get().args_schema.model_json_schema()
    judgment_schema = schema["properties"]["judgment_type"]

    assert judgment_schema["default"] == ["consolidated_recommendation"]
    assert judgment_schema["minItems"] == 1
    assert judgment_schema["maxItems"] == 4
    assert judgment_schema["items"]["enum"] == [
        "consolidated_recommendation",
        "majority_opinion",
        "concurring_opinion",
        "dissenting_opinion",
        "rapporteur",
    ]

    invalid_values = [
        "majority_opinion",
        ["dissenting_opinion"],
        ["consolidated_recommendation", "majority_opinion"],
        ["majority_opinion", "majority_opinion"],
        ["majority_opinion", "unknown_opinion"],
        ["rapporteur", "consolidated_recommendation"],
        ["rapporteur", "majority_opinion"],
    ]
    for invalid in invalid_values:
        with pytest.raises(Exception, match="judgment_type"):
            await _run_tool(question="Big question", council_size=3, rounds=1, judgment_type=invalid)


async def test_court_judgment_type_updates_prompt_and_artifact_status():
    casting = {
        "cast": [
            _cast_member("Socrates", "risk-first", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "pragmatist", "openai/gpt-5.5", "pragmatic"),
        ]
    }
    synthesis_prompts: list[str] = []
    update_calls: list[dict[str, Any]] = []

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):  # noqa: ARG001
        update_calls.append(dict(content))
        return _make_artifact(content=dict(content))

    async def _synthesis_stream():
        yield SimpleNamespace(
            choices=[
                SimpleNamespace(delta=SimpleNamespace(content="## Judgment\nShip.\n\n## Majority Opinion\nDo it."))
            ]
        )

    async def create_chat_completion(**kwargs):
        if kwargs.get("stream"):
            synthesis_prompts.append(kwargs["messages"][0]["content"])
            return _synthesis_stream()
        return _casting_response(casting)

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        yield Event(
            type=EventType.END,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"result": "I speak."},
            metadata=EventMetadata(),
        )

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(side_effect=_capture_update)),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock, return_value=_make_artifact()),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=SimpleNamespace(create_chat_completion=create_chat_completion),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_debater_events),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(
            question="Should we ship?",
            council_size=2,
            rounds=1,
            judgment_type=("majority_opinion", "dissenting_opinion"),
        )

    assert results[-1]["judgment_type"] == ["majority_opinion", "dissenting_opinion"]
    assert update_calls[-1]["status_label"] == "The Council has entered judgment."
    assert update_calls[-1]["judgment_type"] == ["majority_opinion", "dissenting_opinion"]
    assert "Reporter of Decisions" in synthesis_prompts[-1]
    assert "## Majority Opinion" in synthesis_prompts[-1]
    assert "## Dissenting Opinion" in synthesis_prompts[-1]
    assert "## Concurring Opinion" not in synthesis_prompts[-1]


async def test_orchestration_mode_independent_passes_validation():
    from tools.internal.model_council import model_council

    schema = model_council.get().args_schema.model_json_schema()
    mode_schema = schema["properties"]["orchestration_mode"]
    assert mode_schema["enum"] == ["round_robin", "directed", "independent"]


async def test_independent_orchestration_runs_each_member_alone_in_parallel():
    """Independent mode yields exactly len(cast) turns, all round 1, each with a
    non-empty argument, and gives every member the same question with no
    transcript/cross-talk."""
    casting = {
        "cast": [
            _cast_member("Socrates", "risk-first", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "pragmatist", "openai/gpt-5.5", "pragmatic"),
            _cast_member("Euclid", "first-principles", "xai/grok-4", "grounded"),
        ]
    }
    update_calls: list[dict[str, Any]] = []
    member_messages: list[str] = []

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):  # noqa: ARG001
        update_calls.append(dict(content))
        return _make_artifact(content=dict(content))

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        member_messages.append(kwargs["message"])
        member_name = kwargs["message"].split("YOU ARE ")[1].split(".")[0].strip()
        yield Event(
            type=EventType.END,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"result": f"{member_name} analyzes alone."},
            metadata=EventMetadata(),
        )

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(side_effect=_capture_update)),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock, return_value=_make_artifact()),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=_mock_llm_service(casting, ["Reconciled ", "answer."]),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_debater_events),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(
            question="Should we ship?",
            council_size=3,
            rounds=3,
            orchestration_mode="independent",
        )

    final = results[-1]
    assert final["type"] == "model_council_result"
    assert final["orchestration_mode"] == "independent"
    assert final["answer"] == "Reconciled answer."
    assert final["turns_run"] == 3

    final_content = update_calls[-1]
    turns = final_content["turns"]
    assert len(turns) == 3  # exactly len(cast), single pass
    assert {turn["speaker"] for turn in turns} == {"Socrates", "Hypatia", "Euclid"}
    for turn in turns:
        assert turn["round"] == 1
        assert turn["streaming"] is False
        assert turn["argument"].endswith("analyzes alone.")

    # No cross-talk: every member's message embeds the independent prompt and
    # carries no debate transcript / "DELIBERATION SO FAR" section.
    assert len(member_messages) == 3
    for message in member_messages:
        assert "analyzing this question INDEPENDENTLY" in message
        assert "DELIBERATION SO FAR" not in message
        assert "It is your turn to speak" not in message

    phases_seen = [r.get("phase") for r in results if "phase" in r]
    assert "independent_analysis_start" in phases_seen
    assert "independent_turn_done" in phases_seen


async def test_independent_orchestration_maps_turns_to_members_under_out_of_order_completion():
    """Independent members complete in a DIFFERENT order than they were cast.

    The first cast member (Socrates) sleeps longest so it lands LAST, exercising
    the index→turn slot mapping under real ``asyncio.as_completed`` reordering.
    Each ``turns[i]["speaker"]`` must still equal ``cast[i]["name"]`` and carry
    that member's own argument — proving the slot mapping holds when completion
    order != cast order.
    """
    casting = {
        "cast": [
            _cast_member("Socrates", "risk-first", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "pragmatist", "openai/gpt-5.5", "pragmatic"),
            _cast_member("Euclid", "first-principles", "xai/grok-4", "grounded"),
        ]
    }
    cast = casting["cast"]
    # Sleep so cast order (Socrates, Hypatia, Euclid) completes in REVERSE:
    # Euclid first, then Hypatia, then Socrates last.
    member_sleep = {"Socrates": 0.06, "Hypatia": 0.03, "Euclid": 0.0}
    completion_order: list[str] = []
    update_calls: list[dict[str, Any]] = []

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):  # noqa: ARG001
        update_calls.append(dict(content))
        return _make_artifact(content=dict(content))

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        member_name = kwargs["message"].split("YOU ARE ")[1].split(".")[0].strip()
        await asyncio.sleep(member_sleep[member_name])
        completion_order.append(member_name)
        yield Event(
            type=EventType.END,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"result": f"{member_name}'s independent analysis."},
            metadata=EventMetadata(),
        )

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(side_effect=_capture_update)),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock, return_value=_make_artifact()),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=_mock_llm_service(casting, ["Reconciled ", "answer."]),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_debater_events),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(
            question="Should we ship?",
            council_size=3,
            orchestration_mode="independent",
        )

    # Sanity: completion order really was different from cast order.
    assert completion_order == ["Euclid", "Hypatia", "Socrates"]
    assert [member["name"] for member in cast] == ["Socrates", "Hypatia", "Euclid"]

    final = results[-1]
    assert final["type"] == "model_council_result"
    assert final["turns_run"] == 3

    turns = update_calls[-1]["turns"]
    assert len(turns) == 3
    # Each slot maps to its OWN cast member despite out-of-order completion.
    for i, member in enumerate(cast):
        assert turns[i]["speaker"] == member["name"]
        assert turns[i]["argument"] == f"{member['name']}'s independent analysis."
        assert turns[i]["streaming"] is False


async def test_rapporteur_alone_passes_judgment_validation():
    from tools.internal.model_council import _require_judgment_type

    assert _require_judgment_type(["rapporteur"]) == ["rapporteur"]
    assert _require_judgment_type(("rapporteur",)) == ["rapporteur"]


async def test_rapporteur_cannot_combine_with_other_sections():
    from framework.exceptions import ToolError
    from tools.internal.model_council import _require_judgment_type

    with pytest.raises(ToolError, match="rapporteur"):
        _require_judgment_type(["rapporteur", "consolidated_recommendation"])
    with pytest.raises(ToolError, match="rapporteur"):
        _require_judgment_type(["rapporteur", "majority_opinion"])


def _rapporteur_analysis() -> dict[str, list[str]]:
    return {
        "consensus": ["All members agree shipping is the right call."],
        "contradictions": ["Socrates wants a slow rollout; Hypatia wants it immediately."],
        "partial_coverage": ["Only Socrates addressed the rollback plan."],
        "unique_insights": ["Hypatia: a feature flag de-risks the launch."],
        "blind_spots": ["No member raised the on-call burden of a launch week."],
    }


async def test_rapporteur_run_attaches_structured_concordance_and_responses():
    """A rapporteur run sets synthesis to the fused answer, fills analysis with
    exactly the five list keys, and attaches one response per cast member pulled
    deterministically from the transcript."""
    casting = {
        "cast": [
            _cast_member("Socrates", "risk-first", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "pragmatist", "openai/gpt-5.5", "pragmatic"),
        ]
    }
    analysis = _rapporteur_analysis()
    rapporteur_payload = {"fused_answer": "Ship behind a feature flag.", "analysis": analysis}
    update_calls: list[dict[str, Any]] = []
    rapporteur_prompts: list[str] = []
    non_stream_calls = 0

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):  # noqa: ARG001
        update_calls.append(dict(content))
        return _make_artifact(content=dict(content))

    async def create_chat_completion(**kwargs):
        nonlocal non_stream_calls
        assert kwargs.get("stream") is not True, "rapporteur synthesis must be a non-streaming call"
        non_stream_calls += 1
        if non_stream_calls == 1:
            return _casting_response(casting)
        rapporteur_prompts.append(kwargs["messages"][0]["content"])
        assert kwargs["response_format"]["json_schema"]["name"] == "model_council_rapporteur"
        return _json_response(rapporteur_payload)

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        member_name = kwargs["message"].split("YOU ARE ")[1].split(".")[0].strip()
        yield Event(
            type=EventType.END,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"result": f"{member_name} analyzes alone."},
            metadata=EventMetadata(),
        )

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(side_effect=_capture_update)),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock, return_value=_make_artifact()),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=SimpleNamespace(create_chat_completion=create_chat_completion),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_debater_events),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(
            question="Should we ship?",
            council_size=2,
            rounds=1,
            orchestration_mode="independent",
            judgment_type=("rapporteur",),
        )

    final = results[-1]
    assert final["type"] == "model_council_result"
    assert final["judgment_type"] == ["rapporteur"]
    assert final["answer"] == "Ship behind a feature flag."

    final_content = update_calls[-1]
    assert final_content["phase"] == "complete"
    assert final_content["status_label"] == "The Rapporteur files the concordance."
    assert final_content["synthesis"] == "Ship behind a feature flag."

    rapporteur = final_content["rapporteur"]
    assert set(rapporteur["analysis"].keys()) == {
        "consensus",
        "contradictions",
        "partial_coverage",
        "unique_insights",
        "blind_spots",
    }
    for value in rapporteur["analysis"].values():
        assert isinstance(value, list)
    assert rapporteur["analysis"] == analysis

    # One response per cast member, attached from the transcript (not echoed by the LLM).
    responses = rapporteur["responses"]
    assert len(responses) == 2
    assert {r["persona"] for r in responses} == {"Socrates", "Hypatia"}
    by_persona = {r["persona"]: r for r in responses}
    assert by_persona["Socrates"]["model"] == "anthropic/claude-opus-4-6"
    assert by_persona["Hypatia"]["model"] == "openai/gpt-5.5"
    assert by_persona["Socrates"]["content"] == "Socrates analyzes alone."
    assert by_persona["Hypatia"]["content"] == "Hypatia analyzes alone."

    # The structured analysis must NOT leak into the tool result — it lives only in the artifact.
    assert "rapporteur" not in final
    assert "the Rapporteur of the Model Council" in rapporteur_prompts[0]


async def test_directed_orchestration_uses_director_to_select_speaker_and_convene_panel():
    casting = {
        "cast": [
            _cast_member("Socrates", "risk-first", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "pragmatist", "openai/gpt-5.5", "pragmatic"),
        ]
    }
    director_responses = [
        {"next_speaker": "Hypatia", "convene_panel": False},
        {"next_speaker": "Socrates", "convene_panel": True},
    ]
    update_calls: list[dict[str, Any]] = []
    director_prompts: list[str] = []
    spoken: list[str] = []
    non_stream_calls = 0

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):  # noqa: ARG001
        update_calls.append(dict(content))
        return _make_artifact(content=dict(content))

    async def _synthesis_stream():
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Directed answer."))])

    async def create_chat_completion(**kwargs):
        nonlocal non_stream_calls
        if kwargs.get("stream"):
            return _synthesis_stream()
        non_stream_calls += 1
        if non_stream_calls == 1:
            return _casting_response(casting)
        director_prompts.append(kwargs["messages"][0]["content"])
        return _json_response(director_responses.pop(0))

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        member_name = kwargs["message"].split("YOU ARE ")[1].split(".")[0].strip()
        spoken.append(member_name)
        yield Event(
            type=EventType.END,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"result": f"{member_name} speaks."},
            metadata=EventMetadata(),
        )

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(side_effect=_capture_update)),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock, return_value=_make_artifact()),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=SimpleNamespace(create_chat_completion=create_chat_completion),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_debater_events),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(
            question="Should we ship?",
            council_size=2,
            rounds=4,
            orchestration_mode="directed",
            max_turns=5,
        )

    assert spoken == ["Hypatia"]
    assert results[-1]["orchestration_mode"] == "directed"
    assert results[-1]["max_turns"] == 5
    assert results[-1]["rounds_run"] == 1
    assert results[-1]["turns_run"] == 1
    assert update_calls[-1]["orchestration_mode"] == "directed"
    assert update_calls[-1]["max_turns"] == 5
    assert [turn["speaker"] for turn in update_calls[-1]["turns"]] == ["Hypatia"]
    assert "hidden Director" in director_prompts[0]
    assert "Do not include a rationale, instruction" in director_prompts[0]


async def test_casting_exhausted_raises_when_every_model_fails():
    """When every casting model errors (bad JSON, provider down), the tool
    surfaces the failure instead of silently fabricating a cast."""
    bogus_response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="not json at all"))])

    async def create_chat_completion(**kwargs):
        if kwargs.get("stream"):
            raise AssertionError("synthesis must not run if casting failed")
        return bogus_response

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new_callable=AsyncMock),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=SimpleNamespace(create_chat_completion=create_chat_completion),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=3, rounds=1)

    # The exception is caught by the outer handler and surfaced as an error result.
    final = results[-1]
    assert final["type"] == "model_council_error"
    assert "casting" in final["error"].lower()


async def test_casting_exhausted_raises_when_every_model_returns_empty_cast():
    """A well-formed ``{"cast": []}`` from every casting model is just as much a
    systemic failure as a JSON-parse error — backfilling a full council from
    the roster would hide the outage."""
    empty_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"cast": []})))]
    )

    async def create_chat_completion(**kwargs):
        if kwargs.get("stream"):
            raise AssertionError("synthesis must not run if casting produced no council member")
        return empty_response

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new_callable=AsyncMock),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=SimpleNamespace(create_chat_completion=create_chat_completion),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=3, rounds=1)

    final = results[-1]
    assert final["type"] == "model_council_error"
    assert "casting" in final["error"].lower()


async def test_partial_cast_is_backfilled_when_models_succeed():
    """When at least one casting model returns valid JSON but with fewer/invalid
    council members than requested, the tool backfills from the roster/pool — backfill
    still applies to partial successes."""
    # Valid JSON, but only one council member (council_size=3 is requested).
    partial = {"cast": [_cast_member("Socrates", "risk-first", "anthropic/claude-opus-4-6", "skeptical")]}
    response = _casting_response(partial)

    async def _synth_stream():
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="synth"))])

    async def create_chat_completion(**kwargs):
        if kwargs.get("stream"):
            return _synth_stream()
        return response

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        yield Event(
            type=EventType.END,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"result": "ok"},
            metadata=EventMetadata(),
        )

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new_callable=AsyncMock),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=SimpleNamespace(create_chat_completion=create_chat_completion),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_debater_events),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=3, rounds=1)

    final = results[-1]
    assert "answer" in final
    assert len(final["cast"]) == 3  # 1 from the LLM, 2 backfilled from the roster


async def test_casting_rejects_non_string_cast_fields_before_backfill():
    from tools.internal import model_council as council_module

    casting = {
        "cast": [
            _cast_member("Socrates", None, "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "valid empiricist", "openai/gpt-5.5", "balanced"),
        ]
    }
    llm_service = _mock_llm_service(casting, [])

    cast = await council_module._cast_council(llm_service, "Should we ship?", 2, "balanced", _TENANT)

    assert cast[0] == {
        "name": "Hypatia",
        "pov": "valid empiricist",
        "deliberation_style": "balanced",
        "model": "openai/gpt-5.5",
    }
    assert cast[1]["name"] == "Socrates"
    assert cast[1]["pov"] != "None"


async def test_member_turn_error_does_not_kill_debate():
    """If a council member's invocation raises, the debate continues with a placeholder."""
    casting = {
        "cast": [
            _cast_member("Socrates", "a", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "b", "openai/gpt-5.5", "pragmatic"),
        ]
    }

    call_count = {"n": 0}

    async def _flaky_debater(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        call_count["n"] += 1
        if call_count["n"] == 1:
            raise RuntimeError("model_provider_down")
        yield Event(
            type=EventType.END,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"result": "I speak."},
            metadata=EventMetadata(),
        )

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new_callable=AsyncMock),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=_mock_llm_service(casting, ["synth"]),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_flaky_debater),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=2, rounds=1)

    final = results[-1]
    # Debate completed despite the first council member erroring — the tool did NOT
    # short-circuit to the error branch.
    assert "answer" in final
    assert "error" not in final


async def test_per_member_fallback_succeeds_on_second_model():
    """When a council member's primary model raises, fallback kicks in and the turn still returns text."""
    casting = {
        "cast": [
            _cast_member("Socrates", "a", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "b", "openai/gpt-5.5", "pragmatic"),
        ]
    }

    attempts_by_member: dict[str, list[str]] = {}

    async def _flaky_primary_debater(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        model = kwargs["model"]
        # Extract member name from the message (embedded as "YOU ARE ...")
        msg = kwargs["message"]
        member_name = msg.split("YOU ARE ")[1].split(".")[0].strip()
        attempts_by_member.setdefault(member_name, []).append(model)

        # Fail the first attempt for every council member (their primary model).
        if len(attempts_by_member[member_name]) == 1:
            raise RuntimeError(f"primary_provider_down for {model}")

        # Second attempt succeeds.
        yield Event(
            type=EventType.END,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"result": f"Fallback contribution from {model}."},
            metadata=EventMetadata(),
        )

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new_callable=AsyncMock),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=_mock_llm_service(casting, ["synth"]),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_flaky_primary_debater),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=2, rounds=1)

    final = results[-1]
    assert "answer" in final
    assert "error" not in final

    # Every council member's primary model was tried first, then a cross-provider fallback.
    for member_name, attempted_models in attempts_by_member.items():
        assert len(attempted_models) >= 2, f"{member_name}: expected fallback after primary failure"
        primary_provider = attempted_models[0].split("/", 1)[0]
        fallback_provider = attempted_models[1].split("/", 1)[0]
        assert primary_provider != fallback_provider, (
            f"{member_name}: fallback should prefer a different provider "
            f"(got {primary_provider} -> {fallback_provider})"
        )


async def test_per_member_fallback_gives_up_after_full_chain():
    """When every model in the fallback chain fails, each council member yields a placeholder
    and the council still converges to a synthesized answer."""
    casting = {
        "cast": [
            _cast_member("Socrates", "a", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "b", "openai/gpt-5.5", "pragmatic"),
        ]
    }

    call_count = {"n": 0}

    async def _always_failing_debater(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        call_count["n"] += 1
        # Every single attempt yields an Event.error (sub-agent surfaced failure
        # without raising) to verify the error-event branch also triggers fallback.
        yield Event(
            type=EventType.ERROR,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"error_message": "all providers are on fire"},
            metadata=EventMetadata(),
        )

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new_callable=AsyncMock),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=_mock_llm_service(casting, ["synth"]),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_always_failing_debater),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=2, rounds=1)

    # Each council member walks the full chain (primary + 2 alternates) = 3 calls × 2 council members = 6.
    assert call_count["n"] == 6

    # The tool still completes (synthesis runs over the placeholders).
    final = results[-1]
    assert "answer" in final


async def test_synthesis_exhausted_raises_when_every_model_fails():
    """When every synthesis model errors before producing any tokens, the tool
    surfaces the failure instead of returning a canned 'could not converge' string."""
    casting = {
        "cast": [
            _cast_member("Socrates", "a", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "b", "openai/gpt-5.5", "pragmatic"),
        ]
    }
    casting_response = _casting_response(casting)

    async def create_chat_completion(**kwargs):
        if kwargs.get("stream"):
            raise RuntimeError("synthesis provider down")
        return casting_response

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        yield Event(
            type=EventType.END,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"result": "I speak."},
            metadata=EventMetadata(),
        )

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new_callable=AsyncMock),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=SimpleNamespace(create_chat_completion=create_chat_completion),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_debater_events),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=2, rounds=1)

    final = results[-1]
    assert final["type"] == "model_council_error"
    assert "synthesis" in final["error"].lower()


async def test_synthesis_uses_partial_text_when_later_fallbacks_emit_nothing():
    """A mid-stream failure should not erase the only synthesis text we got."""
    from tools.internal import model_council as council_module

    cast = [
        _cast_member("Socrates", "a", "anthropic/claude-opus-4-6", "grounded"),
        _cast_member("Hypatia", "b", "openai/gpt-5.5", "skeptical"),
    ]
    stream_calls = 0

    async def _partial_then_error_stream():
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Partial but useful."))])
        raise RuntimeError("primary stream broke")

    async def create_chat_completion(**kwargs):
        nonlocal stream_calls
        assert kwargs.get("stream") is True
        stream_calls += 1
        if stream_calls == 1:
            return _partial_then_error_stream()
        raise RuntimeError("fallback down before tokens")

    artifact_content = {"cast": cast, "turns": [], "synthesis": ""}
    llm_service = SimpleNamespace(create_chat_completion=create_chat_completion)

    with patch.object(council_module, "_update_artifact", new=AsyncMock(return_value=_make_artifact())):
        updates = [
            item
            async for item in council_module._stream_synthesis(
                llm_service,
                "Should we ship?",
                cast,
                [],
                ["consolidated_recommendation"],
                _TENANT,
                _ART_ID,
                _MSG_ID,
                artifact_content,
            )
        ]

    assert stream_calls == len(council_module.SYNTHESIZER_MODELS)
    assert artifact_content["synthesis"] == "Partial but useful."
    assert updates[-1]["synthesis_text"] == "Partial but useful."


async def test_fallback_chain_prefers_cross_provider():
    """``_build_member_fallback_chain`` puts a different provider immediately after the primary."""
    from tools.internal.model_council import _build_member_fallback_chain, _provider_of

    chain = _build_member_fallback_chain("anthropic/claude-opus-4-6")
    assert chain[0] == "anthropic/claude-opus-4-6"
    assert len(chain) == 3
    # Slot 1 must be non-Anthropic (provider diversity wins when possible).
    assert not chain[1].startswith("anthropic/")
    assert _provider_of("gemini/gemini-3.1-pro-preview") == "google"


async def test_personas_helpers():
    """Pure-logic sanity check on the personas module."""
    from framework.llm.model_registry import get_model_provider
    from tools.internal._model_council_personas import (
        COUNCIL_ROSTER,
        DELIBERATION_STYLE_GUIDANCE,
        DELIBERATION_STYLES,
        MODEL_POOL,
        ROUND_FINAL_STATUS,
        ROUND_MIDDLE_STATUS,
        ROUND_OPENING_STATUS,
    )
    from tools.internal.model_council import _round_status

    assert len(COUNCIL_ROSTER) >= 5
    assert len(set(COUNCIL_ROSTER)) == len(COUNCIL_ROSTER), "roster must have no duplicates"
    assert DELIBERATION_STYLES == [
        "balanced",
        "adversarial",
        "skeptical",
        "grounded",
        "contemplative",
        "methodical",
        "pragmatic",
        "creative",
    ]
    assert set(DELIBERATION_STYLE_GUIDANCE) == set(DELIBERATION_STYLES)
    providers = {get_model_provider(model, default="") for model in MODEL_POOL}
    assert {"anthropic", "openai", "xai", "google"}.issubset(providers)

    # Opening / middle / final must be distinct phrases so the panel header
    # actually progresses across rounds instead of repeating the same line.
    assert ROUND_OPENING_STATUS != ROUND_MIDDLE_STATUS
    assert ROUND_MIDDLE_STATUS != ROUND_FINAL_STATUS
    assert ROUND_OPENING_STATUS != ROUND_FINAL_STATUS

    # Opening round picks the opening status; final round (== total) picks the final status.
    assert _round_status(1, 3) == ROUND_OPENING_STATUS
    assert _round_status(3, 3) == ROUND_FINAL_STATUS


@pytest.mark.parametrize(
    ("round_num", "total_rounds", "expected_name"),
    [
        (1, 1, "ROUND_FINAL_STATUS"),  # Single-round debate is its own final round.
        (1, 2, "ROUND_OPENING_STATUS"),
        (2, 2, "ROUND_FINAL_STATUS"),
        (1, 3, "ROUND_OPENING_STATUS"),
        (2, 3, "ROUND_MIDDLE_STATUS"),
        (3, 3, "ROUND_FINAL_STATUS"),
        (1, 4, "ROUND_OPENING_STATUS"),
        (2, 4, "ROUND_MIDDLE_STATUS"),
        (3, 4, "ROUND_MIDDLE_STATUS"),
        (4, 4, "ROUND_FINAL_STATUS"),
    ],
)
async def test_round_status_picks_three_way_flavor(round_num, total_rounds, expected_name):
    """Middle rounds get their own status line — they must not collapse to the opening line."""
    from tools.internal import _model_council_personas
    from tools.internal.model_council import _round_status

    expected = getattr(_model_council_personas, expected_name)
    assert _round_status(round_num, total_rounds) == expected


async def test_model_council_does_not_declare_decorator_progress_phrases():
    """``model_council`` yields its own ``ArtifactProgress`` deltas per artifact transition
    (casting → cast_assembled → round_*_turn → synthesizing → complete), so declaring
    ``progress_updates=`` on the decorator would race the body's status writes against
    a filler rotation. The unified emit pathway and the per-tool yields are
    mutually exclusive — see ``.cursor/rules/08-status-progress.mdc`` "When NOT to use it".
    """
    from tools.internal.model_council import model_council

    tool_instance = model_council.get()
    assert tool_instance.progress_updates == (), (
        "model_council yields its own ArtifactProgress per phase — adding decorator rotation "
        "would conflict with the body's status writes."
    )
