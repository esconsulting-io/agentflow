"""
Unit tests for the jedi_council tool.

Mocks: ArtifactService (DB) and the LLM service. Mocks JediAgent.execute_as_tool
to return canned per-Jedi text so we exercise the orchestration layer — bounds,
round sequencing, artifact update shape, synthesis streaming, error paths —
without paying for real LLM calls.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from framework.database.base import ArtifactData
from framework.services.artifact_service import ArtifactService

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_CONV_ID = "conv_test_jedi"
_MSG_ID = "msg_test_jedi"
_CALL_ID = "call_test_jedi"
_TENANT = "tenant_test"
_ART_ID = "art_jedi123"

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
        artifact_type="jedi_council_debate",
        content=content or {},
        state={"stream_status": "in_progress"},
    )


def _mock_llm_service(casting_payload: dict, synthesis_chunks: list[str]) -> SimpleNamespace:
    """Build a mock llm_service whose create_chat_completion handles both flows.

    The first call (stream=False, response_format present) returns the casting
    payload as JSON. The second call (stream=True) yields the synthesis chunks.
    """
    casting_response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(casting_payload)))]
    )

    async def _synthesis_stream():
        for piece in synthesis_chunks:
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=piece))])

    async def create_chat_completion(**kwargs):  # noqa: ARG001
        if kwargs.get("stream"):
            return _synthesis_stream()
        return casting_response

    return SimpleNamespace(create_chat_completion=create_chat_completion)


async def _run_tool(**overrides) -> list[dict[str, Any]]:
    from tools.internal.jedi_council import jedi_council

    kwargs = {**_KWARGS, **overrides.pop("kwargs", {})}
    results = []
    async for item in jedi_council(**overrides, **kwargs):
        if hasattr(item, "model_dump"):
            item = item.model_dump()
        results.append(item)
    return results


async def test_happy_path_council_size_2_rounds_1():
    """Full run with a minimal 2×1 council. Asserts every phase is reached and
    the final result has the expected shape."""
    casting = {
        "cast": [
            {
                "name": "Master Yoda",
                "pov": "risk-first — surface what could go wrong",
                "model": "anthropic/claude-opus-4-6",
            },
            {
                "name": "Master Windu",
                "pov": "pragmatist — what actually ships",
                "model": "openai/gpt-5.4",
            },
        ]
    }

    created_artifact = _make_artifact()
    update_calls: list[dict[str, Any]] = []

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):
        update_calls.append({"artifact_id": artifact_id, "content": dict(content)})
        return _make_artifact(content=dict(content))

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        """Fake one Jedi turn: yield an END with a canned per-model argument."""
        from framework.models.executable import Event, EventMetadata, EventType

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
            "tools.internal.jedi_council.ServiceRegistry.get",
            return_value=_mock_llm_service(casting, ["The ", "Council ", "recommends ", "X."]),
        ),
        patch("agents.jedi_agent.JediAgent.execute_as_tool", new=_debater_events),
        patch("agents.jedi_agent.JediAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="Should we ship the new feature?", council_size=2, rounds=1)

    from tools.internal.jedi_council import jedi_council

    assert jedi_council.get().show_in_panel is True
    final = results[-1]
    assert final["type"] == "jedi_council_result"
    assert final["artifact_id"] == _ART_ID
    # ``artifact_type`` must round-trip on the final result so ToolDisplay can
    # resolve the re-open chip on a fresh page load (when the artifact store
    # hasn't been populated by a live fetch yet).
    assert final["artifact_type"] == "jedi_council_debate"
    assert final["answer"].strip() == "The Council recommends X."
    assert final["cast"] == ["Master Yoda", "Master Windu"]
    assert final["rounds_run"] == 1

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
    assert final_content["synthesis"] == "The Council recommends X."
    assert len(final_content["cast"]) == 2
    assert len(final_content["turns"]) == 2  # 2 Jedi × 1 round
    for turn in final_content["turns"]:
        assert turn["streaming"] is False
        assert turn["argument"].startswith("Turn argument from model")


async def test_jedi_council_llm_calls_use_long_tool_request_timeout():
    from tools.internal import jedi_council as jedi_module

    captured_calls: list[dict[str, Any]] = []
    casting = {
        "cast": [
            {"name": "Master Yoda", "pov": "risk-first", "model": "anthropic/claude-opus-4-6"},
            {"name": "Master Windu", "pov": "pragmatic", "model": "openai/gpt-5.5"},
        ]
    }
    casting_response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(casting)))])

    async def _synthesis_stream():
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Ship it."))])

    async def create_chat_completion(**kwargs):
        captured_calls.append(kwargs)
        if kwargs.get("stream"):
            return _synthesis_stream()
        return casting_response

    llm_service = SimpleNamespace(create_chat_completion=create_chat_completion)
    cast = await jedi_module._cast_council(llm_service, "Should we ship?", 2, _TENANT)

    artifact_content = {"cast": cast, "turns": [], "synthesis": ""}
    with patch.object(jedi_module, "_update_artifact", new=AsyncMock(return_value=_make_artifact(artifact_content))):
        synthesis_updates = [
            item
            async for item in jedi_module._stream_synthesis(
                llm_service,
                "Should we ship?",
                cast,
                [],
                _TENANT,
                _ART_ID,
                _MSG_ID,
                artifact_content,
            )
        ]

    assert cast == casting["cast"]
    assert synthesis_updates[-1]["synthesis_text"] == "Ship it."
    assert [call["request_timeout"] for call in captured_calls] == [
        jedi_module.LLM_LONG_TOOL_REQUEST_TIMEOUT,
        jedi_module.LLM_LONG_TOOL_REQUEST_TIMEOUT,
    ]


async def test_error_delta_uses_persisted_error_content():
    update_calls: list[dict[str, Any]] = []

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):  # noqa: ARG001
        update_calls.append(dict(content))
        return _make_artifact(content=dict(content))

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(side_effect=_capture_update)),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock, return_value=None),
        patch("tools.internal.jedi_council.ServiceRegistry.get", return_value=SimpleNamespace()),
        patch("tools.internal.jedi_council._cast_council", new=AsyncMock(side_effect=RuntimeError("casting down"))),
        patch("agents.jedi_agent.JediAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=2, rounds=1)

    error_deltas = [item for item in results if item.get("type") == "artifact_result_delta"]
    assert error_deltas[-1]["state"]["stream_status"] == "error"
    assert error_deltas[-1]["content"] == update_calls[-1]
    assert error_deltas[-1]["content"]["phase"] == "error"
    assert "casting down" in error_deltas[-1]["content"]["status_label"]


async def test_operation_cancelled_marks_artifact_cancelled_and_propagates():
    from framework.cancellation import OperationCancelled
    from tools.internal.jedi_council import jedi_council

    update_states: list[dict[str, Any]] = []

    async def _capture_state(*_args, **kwargs):
        state = kwargs.get("state") if "state" in kwargs else _args[1]
        update_states.append(dict(state))
        return _make_artifact()

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new_callable=AsyncMock),
        patch.object(ArtifactService, "update_artifact_state", new=AsyncMock(side_effect=_capture_state)),
        patch("tools.internal.jedi_council.ServiceRegistry.get", return_value=SimpleNamespace()),
        patch(
            "tools.internal.jedi_council._cast_council",
            new=AsyncMock(side_effect=OperationCancelled(_CALL_ID)),
        ),
        patch("agents.jedi_agent.JediAgent._ensure_initialized", new=lambda _self: None),
        pytest.raises(OperationCancelled),
    ):
        async for _ in jedi_council(question="x", council_size=2, rounds=1, **_KWARGS):
            pass

    assert {"stream_status": "cancelled"} in update_states


async def test_result_delta_fallback_preserves_conversation_id(monkeypatch):
    from tools.internal import jedi_council as jedi_council_module

    monkeypatch.setattr(jedi_council_module, "artifact_result_delta_payload", lambda **_kwargs: None)

    payload = jedi_council_module._jedi_result_delta(
        "art_without_helper_payload",
        {"phase": "casting"},
        state={"stream_status": "in_progress"},
        conversation_id=_CONV_ID,
    )

    assert payload == {
        "type": "artifact_result_delta",
        "artifact_id": "art_without_helper_payload",
        "artifact_type": "jedi_council_debate",
        "conversation_id": _CONV_ID,
        "content": {"phase": "casting"},
        "state": {"stream_status": "in_progress"},
    }


async def test_bounds_reject_out_of_range_values():
    """Out-of-range council_size/rounds fail at the tool boundary."""
    with pytest.raises(Exception, match="council_size must be between 2 and 5"):
        await _run_tool(question="Big question", council_size=99, rounds=3)

    with pytest.raises(Exception, match="rounds must be between 1 and 4"):
        await _run_tool(question="Big question", council_size=3, rounds=99)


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
            "tools.internal.jedi_council.ServiceRegistry.get",
            return_value=SimpleNamespace(create_chat_completion=create_chat_completion),
        ),
        patch("agents.jedi_agent.JediAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=3, rounds=1)

    # The exception is caught by the outer handler and surfaced as an error result.
    final = results[-1]
    assert final["type"] == "jedi_council_error"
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
            raise AssertionError("synthesis must not run if casting produced no Jedi")
        return empty_response

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new_callable=AsyncMock),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock),
        patch(
            "tools.internal.jedi_council.ServiceRegistry.get",
            return_value=SimpleNamespace(create_chat_completion=create_chat_completion),
        ),
        patch("agents.jedi_agent.JediAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=3, rounds=1)

    final = results[-1]
    assert final["type"] == "jedi_council_error"
    assert "casting" in final["error"].lower()


async def test_partial_cast_is_backfilled_when_models_succeed():
    """When at least one casting model returns valid JSON but with fewer/invalid
    Jedi than requested, the tool backfills from the roster/pool — backfill
    still applies to partial successes."""
    # Valid JSON, but only one Jedi (council_size=3 is requested).
    partial = {
        "cast": [
            {
                "name": "Master Yoda",
                "pov": "risk-first",
                "model": "anthropic/claude-opus-4-6",
            }
        ]
    }
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(partial)))])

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
            "tools.internal.jedi_council.ServiceRegistry.get",
            return_value=SimpleNamespace(create_chat_completion=create_chat_completion),
        ),
        patch("agents.jedi_agent.JediAgent.execute_as_tool", new=_debater_events),
        patch("agents.jedi_agent.JediAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=3, rounds=1)

    final = results[-1]
    assert "answer" in final
    assert len(final["cast"]) == 3  # 1 from the LLM, 2 backfilled from the roster


async def test_jedi_turn_error_does_not_kill_debate():
    """If a Jedi's invocation raises, the debate continues with a placeholder."""
    casting = {
        "cast": [
            {"name": "Master Yoda", "pov": "a", "model": "anthropic/claude-opus-4-6"},
            {"name": "Master Windu", "pov": "b", "model": "openai/gpt-5.4"},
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
            "tools.internal.jedi_council.ServiceRegistry.get",
            return_value=_mock_llm_service(casting, ["synth"]),
        ),
        patch("agents.jedi_agent.JediAgent.execute_as_tool", new=_flaky_debater),
        patch("agents.jedi_agent.JediAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=2, rounds=1)

    final = results[-1]
    # Debate completed despite the first Jedi erroring — the tool did NOT
    # short-circuit to the error branch.
    assert "answer" in final
    assert "error" not in final


async def test_per_jedi_fallback_succeeds_on_second_model():
    """When a Jedi's primary model raises, fallback kicks in and the turn still returns text."""
    casting = {
        "cast": [
            {"name": "Master Yoda", "pov": "a", "model": "anthropic/claude-opus-4-6"},
            {"name": "Master Windu", "pov": "b", "model": "openai/gpt-5.4"},
        ]
    }

    attempts_by_jedi: dict[str, list[str]] = {}

    async def _flaky_primary_debater(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        model = kwargs["model"]
        # Extract jedi name from the message (embedded as "YOU ARE ...")
        msg = kwargs["message"]
        jedi_name = msg.split("YOU ARE ")[1].split(".")[0].strip()
        attempts_by_jedi.setdefault(jedi_name, []).append(model)

        # Fail the first attempt for every Jedi (their primary model).
        if len(attempts_by_jedi[jedi_name]) == 1:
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
            "tools.internal.jedi_council.ServiceRegistry.get",
            return_value=_mock_llm_service(casting, ["synth"]),
        ),
        patch("agents.jedi_agent.JediAgent.execute_as_tool", new=_flaky_primary_debater),
        patch("agents.jedi_agent.JediAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=2, rounds=1)

    final = results[-1]
    assert "answer" in final
    assert "error" not in final

    # Every Jedi's primary model was tried first, then a cross-provider fallback.
    for jedi_name, attempted_models in attempts_by_jedi.items():
        assert len(attempted_models) >= 2, f"{jedi_name}: expected fallback after primary failure"
        primary_provider = attempted_models[0].split("/", 1)[0]
        fallback_provider = attempted_models[1].split("/", 1)[0]
        assert primary_provider != fallback_provider, (
            f"{jedi_name}: fallback should prefer a different provider (got {primary_provider} -> {fallback_provider})"
        )


async def test_per_jedi_fallback_gives_up_after_full_chain():
    """When every model in the fallback chain fails, each Jedi yields a placeholder
    and the council still converges to a synthesized answer."""
    casting = {
        "cast": [
            {"name": "Master Yoda", "pov": "a", "model": "anthropic/claude-opus-4-6"},
            {"name": "Master Windu", "pov": "b", "model": "openai/gpt-5.4"},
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
            "tools.internal.jedi_council.ServiceRegistry.get",
            return_value=_mock_llm_service(casting, ["synth"]),
        ),
        patch("agents.jedi_agent.JediAgent.execute_as_tool", new=_always_failing_debater),
        patch("agents.jedi_agent.JediAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=2, rounds=1)

    # Each Jedi walks the full chain (primary + 2 alternates) = 3 calls × 2 Jedi = 6.
    assert call_count["n"] == 6

    # The tool still completes (synthesis runs over the placeholders).
    final = results[-1]
    assert "answer" in final


async def test_synthesis_exhausted_raises_when_every_model_fails():
    """When every synthesis model errors before producing any tokens, the tool
    surfaces the failure instead of returning a canned 'could not converge' string."""
    casting = {
        "cast": [
            {"name": "Master Yoda", "pov": "a", "model": "anthropic/claude-opus-4-6"},
            {"name": "Master Windu", "pov": "b", "model": "openai/gpt-5.4"},
        ]
    }
    casting_response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(casting)))])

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
            "tools.internal.jedi_council.ServiceRegistry.get",
            return_value=SimpleNamespace(create_chat_completion=create_chat_completion),
        ),
        patch("agents.jedi_agent.JediAgent.execute_as_tool", new=_debater_events),
        patch("agents.jedi_agent.JediAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(question="x", council_size=2, rounds=1)

    final = results[-1]
    assert final["type"] == "jedi_council_error"
    assert "synthesis" in final["error"].lower()


async def test_fallback_chain_prefers_cross_provider():
    """``_build_jedi_fallback_chain`` puts a different provider immediately after the primary."""
    from tools.internal.jedi_council import _build_jedi_fallback_chain, _provider_of

    chain = _build_jedi_fallback_chain("anthropic/claude-opus-4-6")
    assert chain[0] == "anthropic/claude-opus-4-6"
    assert len(chain) == 3
    # Slot 1 must be non-Anthropic (provider diversity wins when possible).
    assert not chain[1].startswith("anthropic/")
    assert _provider_of("gemini/gemini-3.1-pro-preview") == "google"


async def test_personas_helpers():
    """Pure-logic sanity check on the personas module."""
    from framework.llm.model_registry import get_model_provider
    from tools.internal._jedi_council_personas import (
        JEDI_ROSTER,
        MODEL_POOL,
        ROUND_FINAL_STATUS,
        ROUND_MIDDLE_STATUS,
        ROUND_OPENING_STATUS,
    )
    from tools.internal.jedi_council import _round_status

    assert len(JEDI_ROSTER) >= 5
    assert len(set(JEDI_ROSTER)) == len(JEDI_ROSTER), "roster must have no duplicates"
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
    from tools.internal import _jedi_council_personas
    from tools.internal.jedi_council import _round_status

    expected = getattr(_jedi_council_personas, expected_name)
    assert _round_status(round_num, total_rounds) == expected


async def test_jedi_council_does_not_declare_decorator_progress_phrases():
    """``jedi_council`` yields its own ``ArtifactProgress`` deltas per artifact transition
    (casting → cast_assembled → round_*_turn → synthesizing → complete), so declaring
    ``progress_updates=`` on the decorator would race the body's status writes against
    a filler rotation. The unified emit pathway and the per-tool yields are
    mutually exclusive — see ``.cursor/rules/08-status-progress.mdc`` "When NOT to use it".
    """
    from tools.internal.jedi_council import jedi_council

    tool_instance = jedi_council.get()
    assert tool_instance.progress_updates == (), (
        "jedi_council yields its own ArtifactProgress per phase — adding decorator rotation "
        "would conflict with the body's status writes."
    )
