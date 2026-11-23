"""Unit tests for the model_election tool."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from framework.database.base import ArtifactData
from framework.exceptions import ToolValidationError
from framework.services.artifact_service import ArtifactService
from framework.tools.runtime_context import build_tool_runtime_context

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_CONV_ID = "conv_test_election"
_MSG_ID = "msg_test_election"
_CALL_ID = "call_test_election"
_TENANT = "tenant_test"
_ART_ID = "art_election123"

_KWARGS: dict[str, Any] = {
    "runtime": build_tool_runtime_context(
        call_id=_CALL_ID,
        conversation_id=_CONV_ID,
        message_id=_MSG_ID,
        tenant_id=_TENANT,
    )
}


_SEATS = ("anthropic/claude-opus-4-6", "openai/gpt-5.5", "xai/grok-4")
_MODERATOR = "anthropic/claude-sonnet-4-5-20250929"


@pytest.fixture(autouse=True)
def _seated_models(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools.internal._model_panel_artifacts import PanelModelSeating

    async def seat(models, council_size, *, tool_name, panel_label):  # noqa: ARG001
        workspace_default = _SEATS[:3]
        members = tuple(models) if models is not None else workspace_default[:council_size]
        return PanelModelSeating(members=members, moderator=_MODERATOR, moderator_config={})

    monkeypatch.setattr("tools.internal.model_election.resolve_panel_models", seat)


def _make_artifact(content: dict[str, Any] | None = None) -> ArtifactData:
    return ArtifactData(
        id=_ART_ID,
        conversation_id=_CONV_ID,
        artifact_type="model_election",
        content=content or {},
        state={"stream_status": "in_progress"},
    )


def _cast_member(name: str, pov: str, model: str, style: str) -> dict[str, Any]:
    return {"name": name, "pov": pov, "deliberation_style": style, "model": model}


def _json_response(payload: dict[str, Any]) -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])


def _mock_llm_service(casting_payload: dict[str, Any], votes: list[Any]) -> SimpleNamespace:
    remaining_votes = list(votes)

    async def create_chat_completion(**kwargs):
        response_format = kwargs.get("response_format") or {}
        format_name = response_format.get("json_schema", {}).get("name")
        if format_name == "model_council_cast":
            return _json_response(casting_payload)
        if format_name == "model_election_vote":
            if not remaining_votes:
                raise AssertionError("unexpected extra vote request")
            return _json_response({"vote": remaining_votes.pop(0)})
        raise AssertionError(f"unexpected response format: {format_name}")

    return SimpleNamespace(create_chat_completion=create_chat_completion)


async def _run_tool(**overrides) -> list[dict[str, Any]]:
    from tools.internal.model_election import model_election

    kwargs = {**_KWARGS, **overrides.pop("kwargs", {})}
    results = []
    async for item in model_election(**overrides, **kwargs):
        if hasattr(item, "model_dump"):
            item = item.model_dump()
        results.append(item)
    return results


async def test_happy_path_single_choice_ballot_tallies_votes():
    casting = {
        "cast": [
            _cast_member("Socrates", "interrogate assumptions", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "systems pragmatist", "openai/gpt-5.5", "pragmatic"),
        ]
    }
    created_artifact = _make_artifact()
    update_calls: list[dict[str, Any]] = []
    member_messages: list[str] = []

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):
        update_calls.append({"artifact_id": artifact_id, "content": dict(content)})
        return _make_artifact(content=dict(content))

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        member_messages.append(kwargs["message"])
        yield Event(
            type=EventType.END,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"result": f"Argument from {kwargs['model']}."},
            metadata=EventMetadata(),
        )

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=created_artifact),
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(side_effect=_capture_update)),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock, return_value=created_artifact),
        patch(
            "tools.internal.model_election.ServiceRegistry.get",
            return_value=_mock_llm_service(casting, ["Ship", "Ship"]),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_debater_events),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(
            question="Which launch path should we choose?",
            ballot_type="single_choice",
            options=("Ship", "Wait"),
            council_size=2,
            rounds=1,
        )

    from tools.internal.model_election import model_election

    assert model_election.get().show_in_panel is False
    final = results[-1]
    assert final["type"] == "model_election_result"
    assert final["artifact_ids"] == [_ART_ID]
    assert final["answer"] == "Model Election result: Ship. Tally: Ship: 2, Wait: 0"
    assert final["tally"] == {
        "total_ballots": 2,
        "cast_ballots": 2,
        "abstentions": 0,
        "options": [{"option": "Ship", "votes": 2}, {"option": "Wait", "votes": 0}],
        "winners": ["Ship"],
        "tie": False,
    }
    assert [vote["vote"] for vote in final["votes"]] == ["Ship", "Ship"]
    assert final["turns_run"] == 2

    result_deltas = [r for r in results if r.get("type") == "artifact_result_delta"]
    assert {delta["artifact_type"] for delta in result_deltas} == {"model_election"}
    progress_deltas = [r for r in results if r.get("type") == "artifact_progress"]
    assert progress_deltas
    assert {delta["artifact_type"] for delta in progress_deltas} == {"model_election"}
    assert result_deltas[-1]["state"]["stream_status"] == "complete"
    assert result_deltas[-1]["content"]["tally"]["winners"] == ["Ship"]
    phases_seen = [r.get("phase") for r in results if "phase" in r]
    assert "casting" in phases_seen
    assert "round_1_turn" in phases_seen
    assert "voting" in phases_seen
    assert "vote_cast" in phases_seen
    assert "complete" in phases_seen

    final_content = update_calls[-1]["content"]
    assert final_content["phase"] == "complete"
    assert final_content["ballot_type"] == "single_choice"
    assert final_content["options"] == ["Ship", "Wait"]
    assert len(final_content["votes"]) == 2
    assert any("BALLOT QUESTION:" in message for message in member_messages)
    assert any("VALID BALLOT OPTIONS:" in message for message in member_messages)


async def test_model_election_schema_states_options_and_orchestration_rules():
    """Fails when the schema stops stating when options is required or which mode uses rounds/max_turns."""
    from tools.internal.model_election import model_election

    properties = model_election.get().get_tool_definition()["function"]["parameters"]["properties"]

    assert {name: properties[name] for name in ("options", "rounds", "max_turns")} == {
        "options": {
            "items": {"type": "string"},
            "type": ["array", "null"],
            "default": None,
            "description": (
                "The 2-8 exact option strings the panel votes on. A true_false ballot always votes on\n"
                "['True', 'False']. Required when ballot_type is one of 'single_choice', 'multi_choice'; "
                "otherwise omit it or pass null."
            ),
        },
        "rounds": {
            "default": 2,
            "description": (
                "Deliberation rounds before voting, 1-4. Used only when orchestration_mode is 'round_robin';\n"
                "'directed' ignores it."
            ),
            "maximum": 4,
            "minimum": 1,
            "type": "integer",
        },
        "max_turns": {
            "default": 10,
            "description": (
                "Maximum speaker turns before voting. Used only when orchestration_mode is 'directed';\n"
                "'round_robin' ignores it."
            ),
            "maximum": 20,
            "minimum": 1,
            "type": "integer",
        },
    }


@pytest.mark.parametrize(
    "arguments",
    [
        {"question": "Ship?", "ballot_type": "true_false", "options": ["True", "False"]},
        {"question": "Ship?", "ballot_type": "single_choice"},
        {"question": "Ship?", "ballot_type": "multi_choice", "options": None},
    ],
)
async def test_model_election_rejects_inapplicable_or_missing_options_at_the_tool_boundary(
    arguments: dict[str, object],
) -> None:
    """Fails when a true_false ballot with options, or a choice ballot without them, passes argument validation."""
    from tools.internal.model_election import model_election

    with pytest.raises(ToolValidationError) as exc_info:
        model_election.get().validate_parameters(arguments)

    assert [error["error_type"] for error in exc_info.value.details["validation_errors"]] == ["value_error"]


async def test_ballot_errors_when_no_panelist_casts_valid_vote():
    casting = {
        "cast": [
            _cast_member("Socrates", "interrogate assumptions", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "systems pragmatist", "openai/gpt-5.5", "pragmatic"),
        ]
    }

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        yield Event(
            type=EventType.END,
            call_id="sub",
            parent_call_id=_CALL_ID,
            content={"result": "Deliberation happened."},
            metadata=EventMetadata(),
        )

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):
        return _make_artifact(dict(content))

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(side_effect=_capture_update)),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock, return_value=_make_artifact()),
        patch(
            "tools.internal.model_election.ServiceRegistry.get",
            return_value=_mock_llm_service(casting, ["Invalid option"] * 6),
        ),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_debater_events),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(
            question="Which launch path should we choose?",
            ballot_type="single_choice",
            options=("Ship", "Wait"),
            council_size=2,
            rounds=1,
        )

    final = results[-1]
    assert final["type"] == "model_election_partial"
    assert final["status"] == "partial"
    assert final["degraded"] is True
    assert final["artifact_ids"] == [_ART_ID]
    assert "no panelist cast a valid vote" in final["error"]
    error_delta = [result for result in results if result.get("type") == "artifact_result_delta"][-1]
    assert error_delta["state"]["stream_status"] == "error"
    assert error_delta["content"]["tally"]["cast_ballots"] == 0
    assert [vote["status"] for vote in error_delta["content"]["votes"]] == ["abstained", "abstained"]


async def test_failed_member_excluded_from_vote_deliberation_transcript():
    """A panelist whose model fails its turn leaves a COUNCIL_ABSENT placeholder
    turn; that placeholder must NOT seed the voters' deliberation transcript."""
    from tools.internal import model_election as election_module

    casting = {
        "cast": [
            _cast_member("Socrates", "interrogate assumptions", "anthropic/claude-opus-4-6", "skeptical"),
            _cast_member("Hypatia", "systems pragmatist", "openai/gpt-5.5", "pragmatic"),
        ]
    }
    captured_vote_transcripts: list[list[dict[str, Any]]] = []
    real_cast_vote = election_module._cast_vote

    async def _capture_cast_vote(**kwargs):
        captured_vote_transcripts.append([dict(t) for t in kwargs["transcript"]])
        return await real_cast_vote(**kwargs)

    async def _debater_events(self, **kwargs):  # noqa: ARG001
        from framework.models.executable import Event, EventMetadata, EventType

        member_name = kwargs["message"].split("YOU ARE ")[1].split(".")[0].strip()
        if member_name == "Hypatia":
            # Hypatia's every attempt fails → she exhausts her chain and is absent.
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

    async def _capture_update(artifact_id: str, content: dict[str, Any], updated_by_part_id: str):  # noqa: ARG001
        return _make_artifact(dict(content))

    with (
        patch.object(ArtifactService, "create_artifact", new_callable=AsyncMock, return_value=_make_artifact()),
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(side_effect=_capture_update)),
        patch.object(ArtifactService, "update_artifact_state", new_callable=AsyncMock, return_value=_make_artifact()),
        patch(
            "tools.internal.model_election.ServiceRegistry.get",
            return_value=_mock_llm_service(casting, ["Ship", "Ship"]),
        ),
        patch("tools.internal.model_election._cast_vote", new=_capture_cast_vote),
        patch("agents.model_council_agent.ModelCouncilAgent.execute_as_tool", new=_debater_events),
        patch("agents.model_council_agent.ModelCouncilAgent._ensure_initialized", new=lambda _self: None),
    ):
        results = await _run_tool(
            question="Which launch path should we choose?",
            ballot_type="single_choice",
            options=("Ship", "Wait"),
            council_size=2,
            rounds=1,
        )

    final = results[-1]
    assert final["type"] == "model_election_result"
    # Every voter saw only the member who actually spoke — no absent placeholder.
    assert captured_vote_transcripts, "no vote was cast"
    for transcript in captured_vote_transcripts:
        speakers = {turn["speaker"] for turn in transcript}
        assert speakers == {"Socrates"}
        assert all(not turn.get("failed") for turn in transcript)


async def test_multi_choice_vote_validation_rejects_duplicate_option():
    from tools.internal.model_election import _validate_vote_payload

    with pytest.raises(ValueError, match="duplicate"):
        _validate_vote_payload({"vote": ["A", "A"]}, "multi_choice", ["A", "B"])
