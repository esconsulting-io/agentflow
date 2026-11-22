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
from framework.tools.runtime_context import build_tool_runtime_context

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_CONV_ID = "conv_test_council"
_MSG_ID = "msg_test_council"
_CALL_ID = "call_test_council"
_TENANT = "tenant_test"
_ART_ID = "art_council123"

_KWARGS: dict[str, Any] = {
    "runtime": build_tool_runtime_context(
        call_id=_CALL_ID,
        conversation_id=_CONV_ID,
        message_id=_MSG_ID,
        tenant_id=_TENANT,
    )
}


def _make_artifact(content: dict[str, Any] | None = None) -> ArtifactData:
    return ArtifactData(
        id=_ART_ID,
        conversation_id=_CONV_ID,
        artifact_type="model_council",
        content=content or {},
        state={"stream_status": "in_progress"},
    )


def _artifact_update_mock() -> AsyncMock:
    return AsyncMock(return_value=_make_artifact())


def _cast_member(name: str, pov: Any, model: str, style: str) -> dict[str, Any]:
    return {"name": name, "pov": pov, "deliberation_style": style, "model": model}


def _json_response(payload: dict) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])


def _stream_chunk(piece: str) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=piece))])


def _json_chunks(payload: dict, *, stride: int = 24) -> list[str]:
    """Serialize ``payload`` to JSON and slice it into stride-sized stream pieces.

    The rapporteur path streams structured JSON; chunking it forces the
    incremental partial-JSON surfacing in ``_stream_rapporteur_synthesis`` to
    run across multiple ticks (the fused answer grows, arrays fill) instead of
    arriving whole.
    """
    text = json.dumps(payload)
    return [text[i : i + stride] for i in range(0, len(text), stride)]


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

    assert model_council.get().show_in_panel is False
    final = results[-1]
    assert final["type"] == "model_council_result"
    assert final["artifact_ids"] == [_ART_ID]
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
    assert {delta["artifact_type"] for delta in result_deltas} == {"model_council"}
    progress_deltas = [r for r in results if r.get("type") == "artifact_progress"]
    assert progress_deltas
    assert {delta["artifact_type"] for delta in progress_deltas} == {"model_council"}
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
        assert turn["failed"] is False
        assert turn["deliberation_style"] in {"skeptical", "pragmatic"}
        assert turn["argument"].startswith("Turn argument from model")
    assert final["turns_failed"] == 0
    assert any("YOUR DELIBERATION STYLE: skeptical" in message for message in member_messages)
    assert any("STYLE BEHAVIOR: withhold easy agreement" in message for message in member_messages)


async def test_run_panel_deliberation_yields_same_turn_shape_for_both_panels():
    """The shared driver produces identical cast/turn/round structure regardless of
    which tool's injected delta/progress fns it runs under, so council and election
    stay in lockstep on the deliberation phase."""
    from tools.internal import model_council as council_module
    from tools.internal.model_council import run_panel_deliberation

    casting = {
        "cast": [
            _cast_member("Socrates", "risk-first", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "pragmatist", "openai/gpt-5.5", "pragmatic"),
        ]
    }

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        member_name = kwargs["message"].split("YOU ARE ")[1].split(".")[0].strip()
        yield Event(
            type=EventType.END,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"result": f"{member_name} speaks."},
            metadata=EventMetadata(),
        )

    async def _drive(progress_phases_out: list[str]) -> dict[str, Any]:
        content: dict[str, Any] = {"cast": [], "turns": []}

        def _progress(_aid, phase, **_extra):
            progress_phases_out.append(phase)
            return SimpleNamespace(type="artifact_progress", phase=phase)

        def _delta(_aid, _content, **_extra):
            return {"type": "artifact_result_delta"}

        async def _update(_aid, _content, _mid):
            return _make_artifact(content=dict(_content))

        async for _ in run_panel_deliberation(
            llm_service=_mock_llm_service(casting, []),
            question="Should we ship?",
            council_size=2,
            deliberation_style="balanced",
            rounds=2,
            max_turns=10,
            orchestration_mode="round_robin",
            content=content,
            artifact_id=_ART_ID,
            message_id=_MSG_ID,
            conversation_id=_CONV_ID,
            parent_call_id=_CALL_ID,
            tenant_id=_TENANT,
            cancellation_token=None,
            memory_enabled=False,
            update_artifact_fn=_update,
            result_delta_fn=_delta,
            progress_fn=_progress,
            tool_name="t",
            event_prefix="e",
            panel_label="P",
            convene_destination="synthesis",
            allow_independent=False,
        ):
            pass
        return content

    with (
        patch.object(ArtifactService, "update_artifact_content", new=_artifact_update_mock()),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_debater_events),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        council_phases: list[str] = []
        election_phases: list[str] = []
        content_a = await _drive(council_phases)
        content_b = await _drive(election_phases)

    # The same constants/primitives drive both: identical cast, turn count, round
    # spread, and per-turn key shape — only the injected fns differ.
    assert [m["name"] for m in content_a["cast"]] == [m["name"] for m in content_b["cast"]]
    assert len(content_a["turns"]) == len(content_b["turns"]) == 4  # 2 members × 2 rounds
    assert [t["round"] for t in content_a["turns"]] == [t["round"] for t in content_b["turns"]] == [1, 1, 2, 2]
    for ta, tb in zip(content_a["turns"], content_b["turns"], strict=True):
        assert ta.keys() == tb.keys()
        assert set(ta.keys()) == {
            "round",
            "speaker",
            "pov",
            "deliberation_style",
            "model",
            "argument",
            "failed",
            "streaming",
        }
        assert ta["failed"] is tb["failed"] is False
    assert council_phases == election_phases
    assert council_module is not None  # module import sanity


async def test_member_turn_fallback_ignores_reasoning_deltas():
    from framework.models.executable import Event, EventMetadata, EventType
    from tools.internal.model_council import _run_member_turn_with_model

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        yield Event.delta(
            call_id="sub",
            parent_call_id=_CALL_ID,
            content="I should reason about this.",
            metadata=EventMetadata(content_type="reasoning"),
        )
        yield Event.delta(call_id="sub", parent_call_id=_CALL_ID, content="Visible member answer.")
        yield Event(type=EventType.END, call_id="sub", parent_call_id=_CALL_ID, content={"result": None})

    with (
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_debater_events),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        text, error = await _run_member_turn_with_model(
            model="anthropic/claude-opus-4-6",
            message="Debate this.",
            conversation_id=None,
            message_id=None,
            parent_call_id=_CALL_ID,
            cancellation_token=None,
            memory_enabled=False,
        )

    assert error is None
    assert text == "Visible member answer."


async def test_member_turn_inherits_kb_selection_owner_authority_and_memory_switch():
    from framework.context.tool_context import clear_context, set_knowledge_base_scope, set_knowledge_bases
    from framework.knowledge.scope_policy import KnowledgeBaseScopeAuthority, KnowledgeBaseScopeProjection
    from framework.models.executable import Event, EventType
    from framework.plugins.contracts import ScopeRef
    from tools.internal.model_council import _run_member_turn_with_model

    projection = KnowledgeBaseScopeProjection(
        authority=KnowledgeBaseScopeAuthority(
            selected_path=(ScopeRef(provider="fabrikam", scope_type="account", scope_id="account-a"),),
        ),
    )
    captured_contexts = []

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        captured_contexts.append(kwargs["request_context"])
        yield Event(type=EventType.END, call_id="sub", parent_call_id=_CALL_ID, content={"result": "Scoped"})

    set_knowledge_bases(["kb-a"])
    set_knowledge_base_scope(projection)
    try:
        with (
            patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_debater_events),
            patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
        ):
            text, error = await _run_member_turn_with_model(
                model="anthropic/claude-opus-4-6",
                message="Debate this.",
                conversation_id=None,
                message_id=None,
                parent_call_id=_CALL_ID,
                cancellation_token=None,
                memory_enabled=False,
            )
    finally:
        clear_context()

    assert error is None
    assert text == "Scoped"
    assert captured_contexts[0].knowledge_bases == ["kb-a"]
    assert captured_contexts[0].knowledge_base_scope == projection
    assert captured_contexts[0].memory_enabled is False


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


async def test_error_delta_uses_persisted_error_content():
    update_calls: list[dict[str, Any]] = []

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):  # noqa: ARG001
        update_calls.append(dict(content))
        return _make_artifact(content=dict(content))

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(side_effect=_capture_update)),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock, return_value=_make_artifact()),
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
        patch.object(ArtifactService, "update_artifact_content", new=_artifact_update_mock()),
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


async def test_error_path_emits_in_voice_terminal_progress():
    """The top-level except handler must yield an ``artifact_progress`` whose
    ``status`` is the in-voice ``COUNCIL_ERROR_STATUS`` so the inline chip lands
    on a terminal line instead of freezing on the last live phase. The raw error
    stays confined to the result delta and the panel header, never the chip."""
    from tools.internal._model_council_personas import COUNCIL_ERROR_STATUS

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock, return_value=_make_artifact()),
        patch("tools.internal.model_council.ServiceRegistry.get", return_value=SimpleNamespace()),
        patch("tools.internal.model_council._cast_council", new=AsyncMock(side_effect=RuntimeError("casting down"))),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=2, rounds=1)

    error_progress = [r for r in results if r.get("type") == "artifact_progress" and r.get("phase") == "error"]
    assert error_progress, "the error path must yield a terminal artifact_progress"
    assert error_progress[-1]["status"] == COUNCIL_ERROR_STATUS
    assert "casting down" not in error_progress[-1]["status"], "the chip must not surface the raw error"


async def test_cancelled_path_emits_stood_down_progress_before_propagating():
    """A real cancellation (``OperationCancelled``, not ``aclose``) yields an
    in-voice ``cancelled`` progress before re-raising so the inline chip lands on
    a 'stood down' line rather than freezing on the last live phase."""
    from framework.cancellation import OperationCancelled
    from tools.internal._model_council_personas import COUNCIL_CANCELLED_STATUS
    from tools.internal.model_council import model_council

    progress_statuses: list[str] = []

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new=_artifact_update_mock()),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock, return_value=_make_artifact()),
        patch("tools.internal.model_council.ServiceRegistry.get", return_value=SimpleNamespace()),
        patch(
            "tools.internal.model_council._cast_council",
            new=AsyncMock(side_effect=OperationCancelled(_CALL_ID)),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
        pytest.raises(OperationCancelled),
    ):
        async for item in model_council(question="x", council_size=2, rounds=1, **_KWARGS):
            payload = item.model_dump() if hasattr(item, "model_dump") else item
            if payload.get("type") == "artifact_progress" and payload.get("phase") == "cancelled":
                progress_statuses.append(payload["status"])

    assert progress_statuses == [COUNCIL_CANCELLED_STATUS]


async def test_bounds_reject_out_of_range_values():
    """Out-of-range council_size/rounds/max_turns fail at the tool boundary."""
    with pytest.raises(Exception, match="council_size must be between 2 and 5"):
        await _run_tool(question="Big question", council_size=99, rounds=3)

    with pytest.raises(Exception, match="rounds must be between 1 and 4"):
        await _run_tool(question="Big question", council_size=3, rounds=99)

    with pytest.raises(Exception, match="max_turns must be between 1 and 20"):
        await _run_tool(question="Big question", council_size=3, rounds=3, max_turns=99)


async def test_model_council_schema_states_which_orchestration_modes_use_rounds_and_max_turns():
    """Fails when the provider-facing schema stops stating which orchestration_mode uses rounds and max_turns."""
    from tools.internal.model_council import model_council

    properties = model_council.get().get_tool_definition()["function"]["parameters"]["properties"]

    assert {name: properties[name] for name in ("rounds", "orchestration_mode", "max_turns")} == {
        "rounds": {
            "default": 3,
            "description": (
                "How many debate rounds. Must be between 1 and 4. Default 3. Each\n"
                "round, each council member speaks once, in order. The final round nudges\n"
                "them toward convergence. Used only when orchestration_mode is 'round_robin';\n"
                "'directed' and 'independent' ignore it."
            ),
            "maximum": 4,
            "minimum": 1,
            "type": "integer",
        },
        "orchestration_mode": {
            "default": "round_robin",
            "description": (
                'Speaker scheduling mode. "round_robin" preserves the\n'
                'fixed rounds behavior. "directed" uses a hidden Director to choose\n'
                "only who speaks next and when to convene the panel for synthesis.\n"
                '"independent" has each council member analyze the question alone, in\n'
                "parallel, with no visibility into the others \u2014 a single pass \u2014 and\n"
                "then synthesis reconciles their separate answers."
            ),
            "enum": ["round_robin", "directed", "independent"],
            "type": "string",
        },
        "max_turns": {
            "default": 12,
            "description": (
                "Maximum speaker turns before synthesis. Used only when\n"
                "orchestration_mode is 'directed'; 'round_robin' and 'independent' ignore it."
            ),
            "maximum": 20,
            "minimum": 1,
            "type": "integer",
        },
    }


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


async def test_court_judgment_type_updates_artifact_status():
    casting = {
        "cast": [
            _cast_member("Socrates", "risk-first", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "pragmatist", "openai/gpt-5.5", "pragmatic"),
        ]
    }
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
    assert final["artifact_ids"] == [_ART_ID]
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
        assert turn["failed"] is False
        assert turn["argument"].endswith("analyzes alone.")
    assert final["turns_failed"] == 0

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


async def test_rapporteur_run_attaches_structured_concordance():
    """A rapporteur run sets synthesis to the fused answer and fills analysis with
    exactly the five list keys. The per-member statements live in content.turns, so
    the rapporteur payload is analysis-only (no responses[])."""
    casting = {
        "cast": [
            _cast_member("Socrates", "risk-first", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "pragmatist", "openai/gpt-5.5", "pragmatic"),
        ]
    }
    analysis = _rapporteur_analysis()
    rapporteur_payload = {"fused_answer": "Ship behind a feature flag.", "analysis": analysis}
    update_calls: list[dict[str, Any]] = []
    casting_calls = 0
    # Capture the artifact content snapshot at every persist so we can prove the
    # fused answer and analysis filled in INCREMENTALLY, not all at once.
    synthesis_progression: list[Any] = []

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):  # noqa: ARG001
        update_calls.append(dict(content))
        synthesis_progression.append(content.get("synthesis"))
        return _make_artifact(content=dict(content))

    async def _rapporteur_stream():
        for piece in _json_chunks(rapporteur_payload):
            yield _stream_chunk(piece)

    async def create_chat_completion(**kwargs):
        nonlocal casting_calls
        if kwargs.get("stream"):
            assert kwargs["response_format"]["json_schema"]["name"] == "model_council_rapporteur"
            return _rapporteur_stream()
        casting_calls += 1
        return _casting_response(casting)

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

    # The rapporteur payload is analysis-only — member statements are not duplicated
    # into a responses[] array (they already render from content.turns).
    assert set(rapporteur.keys()) == {"analysis"}

    # The member statements are still present in the turn list the panel renders.
    assert {turn["speaker"] for turn in final_content["turns"]} == {"Socrates", "Hypatia"}

    # The structured analysis must NOT leak into the tool result — it lives only in the artifact.
    assert "rapporteur" not in final

    # STREAMING EVIDENCE: the fused answer must have surfaced DURING the stream,
    # not only at the end. The synthesis was persisted non-empty on at least one
    # intermediate update before the final authoritative persist, and every
    # surfaced value is a valid prefix of the final answer (it only grows).
    intermediate_synths = [s for s in synthesis_progression[:-1] if s]
    assert intermediate_synths, "fused answer must stream incrementally, not arrive only at the end"
    assert all("Ship behind a feature flag.".startswith(s) for s in intermediate_synths)
    # And the rapporteur produced strictly more than one content persist while
    # streaming (cast + per-tick rapporteur surfacing + final), proving deltas flowed.
    assert len(synthesis_progression) > 2


async def test_rapporteur_streams_sections_incrementally_with_stable_key_set():
    """While streaming, ``content.rapporteur.analysis`` always carries all five
    keys (defaulting unfinished arrays to []), and ``rapporteur`` stays None
    until there's something real to show — so the SPA never flashes its
    all-empty 'No notable divergence' line mid-stream."""
    casting = {
        "cast": [
            _cast_member("Socrates", "risk-first", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "pragmatist", "openai/gpt-5.5", "pragmatic"),
        ]
    }
    analysis = _rapporteur_analysis()
    rapporteur_payload = {"fused_answer": "Ship behind a feature flag.", "analysis": analysis}
    rapporteur_snapshots: list[Any] = []
    casting_calls = 0

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):  # noqa: ARG001
        rapporteur_snapshots.append(content.get("rapporteur"))
        return _make_artifact(content=dict(content))

    async def _rapporteur_stream():
        # Small stride forces many surfacing ticks across the document.
        for piece in _json_chunks(rapporteur_payload, stride=12):
            yield _stream_chunk(piece)

    async def create_chat_completion(**kwargs):
        nonlocal casting_calls
        if kwargs.get("stream"):
            return _rapporteur_stream()
        casting_calls += 1
        return _casting_response(casting)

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
        await _run_tool(
            question="Should we ship?",
            council_size=2,
            rounds=1,
            orchestration_mode="independent",
            judgment_type=("rapporteur",),
        )

    # Every non-None rapporteur snapshot must already carry the FULL five-key set.
    surfaced = [snap for snap in rapporteur_snapshots if snap is not None]
    assert surfaced, "rapporteur must surface incrementally during the stream"
    for snap in surfaced:
        assert set(snap["analysis"].keys()) == {
            "consensus",
            "contradictions",
            "partial_coverage",
            "unique_insights",
            "blind_spots",
        }
        for value in snap["analysis"].values():
            assert isinstance(value, list)

    # At least one snapshot was a genuine partial — some arrays still empty —
    # proving sections filled one-by-one rather than appearing whole.
    assert any(
        any(not v for v in snap["analysis"].values()) and any(v for v in snap["analysis"].values()) for snap in surfaced
    ), "analysis arrays must fill incrementally"


# These two parse-helper tests are intentionally synchronous; the module-level
# ``asyncio`` mark (which the async-heavy suite needs) would otherwise warn that
# a sync test carries the asyncio marker. Scope the suppression to just them.
@pytest.mark.filterwarnings(
    "ignore:.*marked with '@pytest.mark.asyncio' but it is not an async function.*:pytest.PytestWarning"
)
def test_partial_concordance_withholds_analysis_until_a_section_has_content():
    """An in-flight buffer where the ``analysis`` object has opened but every
    array is still empty must NOT surface an analysis (so ``content.rapporteur``
    stays None and the SPA can't flash its all-empty 'No notable divergence'
    line). Once any array gains an element, the analysis surfaces with all five
    keys present and only the populated one filled."""
    from tools.internal.model_council import _partial_concordance

    # The analysis object has opened with all arrays present but empty.
    opened_empty = (
        '{"fused_answer": "Ship behind a flag.", "analysis": '
        '{"consensus": [], "contradictions": [], "partial_coverage": [], '
        '"unique_insights": [], "blind_spots": []'
    )
    fused_answer, analysis = _partial_concordance(opened_empty)
    assert fused_answer == "Ship behind a flag."
    assert analysis is None, "an all-empty analysis must not be surfaced mid-stream"

    # The first section element has arrived.
    one_section = (
        '{"fused_answer": "Ship behind a flag.", "analysis": '
        '{"consensus": ["All members agree shipping is right."], "contradictions": []'
    )
    fused_answer, analysis = _partial_concordance(one_section)
    assert fused_answer == "Ship behind a flag."
    assert analysis is not None
    assert set(analysis.keys()) == {
        "consensus",
        "contradictions",
        "partial_coverage",
        "unique_insights",
        "blind_spots",
    }
    assert analysis["consensus"] == ["All members agree shipping is right."]
    assert all(analysis[key] == [] for key in analysis if key != "consensus")


@pytest.mark.filterwarnings(
    "ignore:.*marked with '@pytest.mark.asyncio' but it is not an async function.*:pytest.PytestWarning"
)
def test_extract_concordance_surfaces_an_all_empty_final_analysis():
    """The AUTHORITATIVE final parse must still surface the analysis even when
    every array is genuinely empty — a true no-divergence result, where the SPA
    correctly shows 'No notable divergence' at the END of the stream."""
    from tools.internal.model_council import _extract_concordance

    payload = {
        "fused_answer": "The council largely agreed.",
        "analysis": {
            key: []
            for key in (
                "consensus",
                "contradictions",
                "partial_coverage",
                "unique_insights",
                "blind_spots",
            )
        },
    }
    fused_answer, analysis = _extract_concordance(payload)
    assert fused_answer == "The council largely agreed."
    assert set(analysis.keys()) == {
        "consensus",
        "contradictions",
        "partial_coverage",
        "unique_insights",
        "blind_spots",
    }
    assert all(value == [] for value in analysis.values())


async def test_rapporteur_falls_over_to_next_model_when_stream_errors_midway():
    """A synthesizer whose stream raises after emitting some tokens must fall
    over to the next SYNTHESIZER_MODEL, which produces the valid concordance."""
    casting = {
        "cast": [
            _cast_member("Socrates", "risk-first", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "pragmatist", "openai/gpt-5.5", "pragmatic"),
        ]
    }
    analysis = _rapporteur_analysis()
    rapporteur_payload = {"fused_answer": "Ship behind a feature flag.", "analysis": analysis}
    stream_attempts = 0
    casting_calls = 0

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):  # noqa: ARG001
        return _make_artifact(content=dict(content))

    async def _failing_stream():
        # Emit a couple of tokens, then blow up mid-stream.
        yield _stream_chunk('{"fused_answer":"Sh')
        yield _stream_chunk("ip beh")
        raise RuntimeError("provider dropped the rapporteur stream")

    async def _good_stream():
        for piece in _json_chunks(rapporteur_payload):
            yield _stream_chunk(piece)

    async def create_chat_completion(**kwargs):
        nonlocal stream_attempts, casting_calls
        if kwargs.get("stream"):
            stream_attempts += 1
            if stream_attempts == 1:
                return _failing_stream()
            return _good_stream()
        casting_calls += 1
        return _casting_response(casting)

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

    assert stream_attempts >= 2, "a mid-stream error must trigger fallover to the next synthesizer model"
    final = results[-1]
    assert final["answer"] == "Ship behind a feature flag."


async def test_rapporteur_all_streams_fail_raises_exhausted():
    """When every synthesizer model's stream errors before producing a valid
    concordance, the tool surfaces RAPPORTEUR_EXHAUSTED via the error delta."""
    casting = {
        "cast": [
            _cast_member("Socrates", "risk-first", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "pragmatist", "openai/gpt-5.5", "pragmatic"),
        ]
    }
    casting_calls = 0

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):  # noqa: ARG001
        return _make_artifact(content=dict(content))

    async def _broken_stream():
        yield _stream_chunk('{"fused_answer":"Sh')
        raise RuntimeError("provider outage")

    async def create_chat_completion(**kwargs):
        nonlocal casting_calls
        if kwargs.get("stream"):
            return _broken_stream()
        casting_calls += 1
        return _casting_response(casting)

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

    error_deltas = [
        r for r in results if r.get("type") == "artifact_result_delta" and r["state"].get("stream_status") == "error"
    ]
    assert error_deltas, "all-streams-fail must produce an error delta"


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
        patch.object(ArtifactService, "update_artifact_content", new=_artifact_update_mock()),
        patch.object(ArtifactService, "update_artifact_state", new=_artifact_update_mock()),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=SimpleNamespace(create_chat_completion=create_chat_completion),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=3, rounds=1)

    # The exception is caught by the outer handler and surfaced as an error result.
    final = results[-1]
    assert final["type"] == "model_council_partial"
    assert final["status"] == "partial"
    assert final["degraded"] is True
    assert final["artifact_ids"] == [_ART_ID]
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
        patch.object(ArtifactService, "update_artifact_content", new=_artifact_update_mock()),
        patch.object(ArtifactService, "update_artifact_state", new=_artifact_update_mock()),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=SimpleNamespace(create_chat_completion=create_chat_completion),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=3, rounds=1)

    final = results[-1]
    assert final["type"] == "model_council_partial"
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
        patch.object(ArtifactService, "update_artifact_content", new=_artifact_update_mock()),
        patch.object(ArtifactService, "update_artifact_state", new=_artifact_update_mock()),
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
        patch.object(ArtifactService, "update_artifact_content", new=_artifact_update_mock()),
        patch.object(ArtifactService, "update_artifact_state", new=_artifact_update_mock()),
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
        patch.object(ArtifactService, "update_artifact_content", new=_artifact_update_mock()),
        patch.object(ArtifactService, "update_artifact_state", new=_artifact_update_mock()),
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


async def test_fallback_turn_records_the_model_that_actually_ran():
    """When a member's primary model fails and a fallback succeeds, the persisted
    turn's ``model`` must be the fallback that produced the text — not the pinned
    primary — so the artifact turn list and cost attribution are honest."""
    casting = {
        "cast": [
            _cast_member("Socrates", "a", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "b", "openai/gpt-5.5", "pragmatic"),
        ]
    }
    update_calls: list[dict[str, Any]] = []

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):  # noqa: ARG001
        update_calls.append(dict(content))
        return _make_artifact(content=dict(content))

    async def _flaky_anthropic_debater(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        model = kwargs["model"]
        # Every anthropic attempt fails so Socrates (primary anthropic) falls
        # over to a cross-provider model; Hypatia's openai primary succeeds first try.
        if model.startswith("anthropic/"):
            raise RuntimeError("anthropic down")
        yield Event(
            type=EventType.END,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"result": f"Spoken via {model}."},
            metadata=EventMetadata(),
        )

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(side_effect=_capture_update)),
        patch.object(ArtifactService, "update_artifact_state", new=_artifact_update_mock()),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=_mock_llm_service(casting, ["synth"]),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_flaky_anthropic_debater),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=2, rounds=1)

    final = results[-1]
    assert "answer" in final
    assert final["turns_failed"] == 0
    turns_by_speaker = {turn["speaker"]: turn for turn in update_calls[-1]["turns"]}

    # Socrates' anthropic primary failed → the recorded model is the fallback that ran.
    socrates = turns_by_speaker["Socrates"]
    assert socrates["failed"] is False
    assert not socrates["model"].startswith("anthropic/"), "fallback model must replace the pinned primary"
    assert socrates["argument"] == f"Spoken via {socrates['model']}."

    # Hypatia's primary succeeded first try → her model is unchanged.
    hypatia = turns_by_speaker["Hypatia"]
    assert hypatia["model"] == "openai/gpt-5.5"


async def test_per_member_fallback_gives_up_after_full_chain():
    """When every model in the fallback chain fails, each council member yields a placeholder
    turn flagged ``failed=True`` (excluded from completed counts) and the council still
    converges to a synthesized answer."""
    from tools.internal._model_council_personas import COUNCIL_ABSENT_LINES

    casting = {
        "cast": [
            _cast_member("Socrates", "a", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "b", "openai/gpt-5.5", "pragmatic"),
        ]
    }
    call_count = {"n": 0}
    update_calls: list[dict[str, Any]] = []

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):  # noqa: ARG001
        update_calls.append(dict(content))
        return _make_artifact(content=dict(content))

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
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(side_effect=_capture_update)),
        patch.object(ArtifactService, "update_artifact_state", new=_artifact_update_mock()),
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

    # Both members exhausted their chains: every turn is flagged failed, carries a
    # COUNCIL_ABSENT_LINES placeholder argument, and is excluded from completed counts.
    final_content = update_calls[-1]
    turns = final_content["turns"]
    assert len(turns) == 2
    for turn in turns:
        assert turn["failed"] is True
        # The placeholder is one of COUNCIL_ABSENT_LINES rendered with the speaker name.
        placeholders = {line.format(name=turn["speaker"]) for line in COUNCIL_ABSENT_LINES}
        assert turn["argument"] in placeholders
    assert final["turns_run"] == 0
    assert final["turns_failed"] == 2


async def test_failed_member_is_excluded_from_prose_synthesis_transcript():
    """A member that exhausts its fallback chain must not feed its COUNCIL_ABSENT
    placeholder into the prose synthesizer as if it were a real position."""
    from tools.internal._model_council_prompts import build_synthesis_prompt as _real_build

    casting = {
        "cast": [
            _cast_member("Socrates", "a", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "b", "openai/gpt-5.5", "pragmatic"),
        ]
    }
    captured_transcripts: list[list[dict[str, Any]]] = []

    def _capture_synthesis_prompt(question, cast, transcript, judgment_type):
        captured_transcripts.append([dict(t) for t in transcript])
        return _real_build(question, cast, transcript, judgment_type)

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        member_name = kwargs["message"].split("YOU ARE ")[1].split(".")[0].strip()
        if member_name == "Hypatia":
            # Hypatia's every attempt fails — she'll exhaust her chain.
            yield Event(
                type=EventType.ERROR,
                call_id="sub",
                parent_call_id=_CALL_ID,
                content={"error_message": "Hypatia provider down"},
                metadata=EventMetadata(),
            )
            return
        yield Event(
            type=EventType.END,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"result": "Socrates speaks plainly."},
            metadata=EventMetadata(),
        )

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new=_artifact_update_mock()),
        patch.object(ArtifactService, "update_artifact_state", new=_artifact_update_mock()),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=_mock_llm_service(casting, ["synth"]),
        ),
        patch("tools.internal.model_council.build_synthesis_prompt", new=_capture_synthesis_prompt),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_debater_events),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="Should we ship?", council_size=2, rounds=1)

    final = results[-1]
    assert final["turns_failed"] == 1
    assert final["turns_run"] == 1

    # The synthesis transcript carried only the member who actually spoke.
    assert captured_transcripts, "synthesis prompt was never built"
    synth_transcript = captured_transcripts[-1]
    speakers = {turn["speaker"] for turn in synth_transcript}
    assert speakers == {"Socrates"}
    assert all(not turn.get("failed") for turn in synth_transcript)


async def test_failed_member_is_excluded_from_rapporteur_transcript():
    """A failed member must not feed its placeholder into the rapporteur prompt
    transcript (its absence is not a position)."""
    from tools.internal._model_council_prompts import build_rapporteur_prompt as _real_build

    casting = {
        "cast": [
            _cast_member("Socrates", "a", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "b", "openai/gpt-5.5", "pragmatic"),
        ]
    }
    rapporteur_payload = {
        "fused_answer": "Ship it.",
        "analysis": {
            "consensus": ["x"],
            "contradictions": [],
            "partial_coverage": [],
            "unique_insights": [],
            "blind_spots": [],
        },
    }
    captured_transcripts: list[list[dict[str, Any]]] = []
    casting_calls = 0

    def _capture_rapporteur_prompt(question, cast, transcript):
        captured_transcripts.append([dict(t) for t in transcript])
        return _real_build(question, cast, transcript)

    async def _rapporteur_stream():
        for piece in _json_chunks(rapporteur_payload):
            yield _stream_chunk(piece)

    async def create_chat_completion(**kwargs):
        nonlocal casting_calls
        if kwargs.get("stream"):
            return _rapporteur_stream()
        casting_calls += 1
        return _casting_response(casting)

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        member_name = kwargs["message"].split("YOU ARE ")[1].split(".")[0].strip()
        if member_name == "Hypatia":
            yield Event(
                type=EventType.ERROR,
                call_id="sub",
                parent_call_id=_CALL_ID,
                content={"error_message": "Hypatia provider down"},
                metadata=EventMetadata(),
            )
            return
        yield Event(
            type=EventType.END,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"result": "Socrates analyzes alone."},
            metadata=EventMetadata(),
        )

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new=_artifact_update_mock()),
        patch.object(ArtifactService, "update_artifact_state", new=_artifact_update_mock()),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=SimpleNamespace(create_chat_completion=create_chat_completion),
        ),
        patch("tools.internal.model_council.build_rapporteur_prompt", new=_capture_rapporteur_prompt),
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
    assert final["answer"] == "Ship it."
    assert final["turns_failed"] == 1

    # Failed member absent from the rapporteur prompt transcript.
    assert captured_transcripts, "rapporteur prompt was never built"
    rap_transcript = captured_transcripts[-1]
    assert {turn["speaker"] for turn in rap_transcript} == {"Socrates"}


async def test_all_members_failed_returns_degraded_without_synthesis():
    """When every member fails, the tool short-circuits before any synthesizer:
    no synthesis LLM call runs, the result is degraded with an honest message,
    rapporteur is None, and the artifact is still marked complete."""
    from tools.internal._model_council_personas import COUNCIL_DEGRADED_STATUS

    casting = {
        "cast": [
            _cast_member("Socrates", "a", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "b", "openai/gpt-5.5", "pragmatic"),
        ]
    }
    casting_response = _casting_response(casting)
    stream_calls = {"n": 0}

    async def create_chat_completion(**kwargs):
        # A synthesizer call is the only streaming completion in this flow — if it
        # ever runs over an all-failed council, that's the bug this test guards.
        if kwargs.get("stream"):
            stream_calls["n"] += 1
            raise AssertionError("synthesizer must not run when every member failed")
        return casting_response

    update_calls: list[dict[str, Any]] = []

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):  # noqa: ARG001
        update_calls.append(dict(content))
        return _make_artifact(content=dict(content))

    async def _always_failing_debater(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        yield Event(
            type=EventType.ERROR,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"error_message": "everything is down"},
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
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_always_failing_debater),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="Should we ship?", council_size=2, rounds=1)

    # No synthesizer LLM call was made.
    assert stream_calls["n"] == 0

    final = results[-1]
    assert final["type"] == "model_council_result"
    assert final["artifact_ids"] == [_ART_ID]
    assert final["degraded"] is True
    assert final["turns_failed"] == 2
    assert final["turns_run"] == 0
    assert "could not convene" in final["answer"].lower()

    final_content = update_calls[-1]
    assert final_content["degraded"] is True
    assert final_content["rapporteur"] is None
    assert final_content["phase"] == "complete"
    assert "could not convene" in final_content["synthesis"].lower()
    # The artifact is finished — an honest degraded result, not an error.
    assert final_content["status_label"] == COUNCIL_DEGRADED_STATUS


async def test_partial_failure_still_synthesizes_over_active_turns():
    """A partial failure (some members spoke) is unchanged: synthesis runs over the
    active turns only, the result is not degraded."""
    from tools.internal._model_council_prompts import build_synthesis_prompt as _real_build

    casting = {
        "cast": [
            _cast_member("Socrates", "a", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "b", "openai/gpt-5.5", "pragmatic"),
        ]
    }
    captured_transcripts: list[list[dict[str, Any]]] = []

    def _capture_synthesis_prompt(question, cast, transcript, judgment_type):
        captured_transcripts.append([dict(t) for t in transcript])
        return _real_build(question, cast, transcript, judgment_type)

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        member_name = kwargs["message"].split("YOU ARE ")[1].split(".")[0].strip()
        if member_name == "Hypatia":
            yield Event(
                type=EventType.ERROR,
                call_id="sub",
                parent_call_id=_CALL_ID,
                content={"error_message": "Hypatia provider down"},
                metadata=EventMetadata(),
            )
            return
        yield Event(
            type=EventType.END,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"result": "Socrates speaks plainly."},
            metadata=EventMetadata(),
        )

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new=_artifact_update_mock()),
        patch.object(ArtifactService, "update_artifact_state", new=_artifact_update_mock()),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=_mock_llm_service(casting, ["synth"]),
        ),
        patch("tools.internal.model_council.build_synthesis_prompt", new=_capture_synthesis_prompt),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_debater_events),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="Should we ship?", council_size=2, rounds=1)

    final = results[-1]
    assert final.get("degraded") is not True
    assert final["turns_failed"] == 1
    assert final["turns_run"] == 1

    # Synthesis ran over the one active turn only.
    assert captured_transcripts, "synthesis prompt was never built"
    synth_transcript = captured_transcripts[-1]
    assert {turn["speaker"] for turn in synth_transcript} == {"Socrates"}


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
        patch.object(ArtifactService, "update_artifact_content", new=_artifact_update_mock()),
        patch.object(ArtifactService, "update_artifact_state", new=_artifact_update_mock()),
        patch(
            "tools.internal.model_council.ServiceRegistry.get",
            return_value=SimpleNamespace(create_chat_completion=create_chat_completion),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_debater_events),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=2, rounds=1)

    final = results[-1]
    assert final["type"] == "model_council_partial"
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
        (1, 3, "ROUND_OPENING_STATUS"),
        (2, 3, "ROUND_MIDDLE_STATUS"),
        (3, 3, "ROUND_FINAL_STATUS"),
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
