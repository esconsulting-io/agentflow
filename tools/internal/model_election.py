"""Model Election — a bounded multi-LLM deliberation and vote tool."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import contextlib
import json
import math
from typing import Annotated, Any, Literal

from pydantic import Field

from config.settings import LLM_LONG_TOOL_REQUEST_TIMEOUT
from framework import tool
from framework.cancellation import OperationCancelled
from framework.exceptions import ToolError
from framework.security.redaction import redact_text
from framework.services.artifact_service import ArtifactService
from framework.services.service_registry import ServiceRegistry
from framework.tools.progress import ArtifactProgress
from tools.internal._model_council_personas import CAST_ASSEMBLED_TEMPLATE, DELIBERATION_STYLES
from tools.internal._model_election_prompts import build_vote_prompt, build_vote_response_format, render_ballot_question
from tools.internal._model_panel_artifacts import (
    mark_model_panel_complete,
    mark_model_panel_state,
    model_panel_progress,
    model_panel_result_delta,
    update_model_panel_artifact,
)
from tools.internal.model_council import (
    _build_member_fallback_chain,
    _cast_council,
    _completed_turn_count,
    _direct_next_speaker,
    _finalized_transcript,
    _round_status,
    _rounds_run,
    _run_visible_member_turn,
)

_ARTIFACT_TYPE = "model_election"
_TOOL_NAME = "model_election"
_EVENT_PREFIX = "model_election"

_COUNCIL_SIZE_MIN, _COUNCIL_SIZE_MAX = 2, 5
_ROUNDS_MIN, _ROUNDS_MAX = 1, 4
_MAX_TURNS_MIN, _MAX_TURNS_MAX = 1, 20
_OPTIONS_MIN, _OPTIONS_MAX = 2, 8

BALLOT_CASTING_STATUS = "Printing names on tiny philosophical place cards..."
BALLOT_VOTING_STATUS = "Collecting the parchment ballots..."
BALLOT_COMPLETE_STATUS = "The abacus has spoken."
BALLOT_ERROR_STATUS = "The ballot box coughed up smoke"

CouncilSize = Annotated[
    int,
    Field(ge=_COUNCIL_SIZE_MIN, le=_COUNCIL_SIZE_MAX, description="Number of voting panelists to convene."),
]
RoundCount = Annotated[
    int,
    Field(ge=_ROUNDS_MIN, le=_ROUNDS_MAX, description="Number of deliberation rounds to run before voting."),
]
MaxTurns = Annotated[
    int,
    Field(
        ge=_MAX_TURNS_MIN,
        le=_MAX_TURNS_MAX,
        description="Maximum directed-orchestration speaker turns before the panel must vote.",
    ),
]
BallotKind = Annotated[
    Literal["true_false", "single_choice", "multi_choice"],
    Field(
        description=(
            "Answer contract for the ballot. true_false uses the canonical options ['True', 'False']; "
            "single_choice requires one option; multi_choice allows one or more options."
        )
    ),
]
BallotOptions = Annotated[
    list[str] | tuple[str, ...] | None,
    Field(
        description=(
            "Required for single_choice and multi_choice: 2-8 exact option strings. For true_false, omit this "
            "or pass exactly ['True', 'False']."
        )
    ),
]
OrchestrationMode = Annotated[
    Literal["round_robin", "directed"],
    Field(
        description=(
            "Speaker scheduling mode. round_robin hears every panelist for each requested round. directed uses "
            "a hidden Director to choose the next speaker and optionally convene the panel for voting early."
        )
    ),
]
DeliberationStyle = Annotated[
    Literal[
        "balanced",
        "adversarial",
        "skeptical",
        "grounded",
        "contemplative",
        "methodical",
        "pragmatic",
        "creative",
    ],
    Field(
        description=(
            "Panel-level deliberation posture. The casting model uses this as the center of gravity while assigning "
            "each voter an explicit deliberation_style from the same enum."
        )
    ),
]


def _tool_error(message: str, *, error_type: str | None = None) -> ToolError:
    return ToolError(message, tool_name=_TOOL_NAME, error_type=error_type)


def _require_question(question: str) -> str:
    if not isinstance(question, str) or not question.strip():
        raise _tool_error("question is required.")
    return question.strip()


def _require_int_bound(value: int, *, field_name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _tool_error(f"{field_name} must be an integer.")
    if value < lo or value > hi:
        raise _tool_error(f"{field_name} must be between {lo} and {hi}.")
    return value


def _require_deliberation_style(value: str) -> str:
    if not isinstance(value, str) or value not in DELIBERATION_STYLES:
        allowed = ", ".join(DELIBERATION_STYLES)
        raise _tool_error(
            f"deliberation_style must be one of: {allowed}.",
            error_type="INVALID_DELIBERATION_STYLE",
        )
    return value


def _require_orchestration_mode(value: str) -> str:
    if value not in ("round_robin", "directed"):
        raise _tool_error(
            "orchestration_mode must be one of: round_robin, directed.",
            error_type="INVALID_ORCHESTRATION_MODE",
        )
    return value


def _require_options(ballot_type: str, options: tuple[str, ...] | list[str] | None) -> list[str]:
    if ballot_type == "true_false":
        if options is not None and list(options) != ["True", "False"]:
            raise _tool_error(
                "true_false ballots must omit options or pass exactly ['True', 'False'].",
                error_type="INVALID_BALLOT_OPTIONS",
            )
        return ["True", "False"]

    if not isinstance(options, (list, tuple)):
        raise _tool_error(
            "options is required for single_choice and multi_choice ballots.",
            error_type="INVALID_BALLOT_OPTIONS",
        )
    if len(options) < _OPTIONS_MIN or len(options) > _OPTIONS_MAX:
        raise _tool_error(
            f"options must contain between {_OPTIONS_MIN} and {_OPTIONS_MAX} values.",
            error_type="INVALID_BALLOT_OPTIONS",
        )

    seen: set[str] = set()
    clean: list[str] = []
    for option in options:
        if not isinstance(option, str) or not option:
            raise _tool_error("every option must be a non-empty string.", error_type="INVALID_BALLOT_OPTIONS")
        if option != option.strip():
            raise _tool_error(
                "options must not contain leading or trailing whitespace.",
                error_type="INVALID_BALLOT_OPTIONS",
            )
        if option in seen:
            raise _tool_error("options cannot contain duplicate values.", error_type="INVALID_BALLOT_OPTIONS")
        seen.add(option)
        clean.append(option)
    return clean


def _model_election_progress(artifact_id: str, phase: str, **extra: Any) -> ArtifactProgress:
    return model_panel_progress(_ARTIFACT_TYPE, artifact_id, phase, **extra)


def _model_election_result_delta(
    artifact_id: str,
    content: dict[str, Any],
    *,
    state: dict[str, Any],
    artifact: Any | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return model_panel_result_delta(
        _ARTIFACT_TYPE,
        artifact_id,
        content,
        artifact=artifact,
        state=state,
        **extra,
    )


async def _create_initial_artifact(
    conversation_id: str,
    message_id: str,
    question: str,
    ballot_type: str,
    options: list[str],
    rounds: int,
    max_turns: int,
    orchestration_mode: str,
    deliberation_style: str,
) -> Any:
    return await ArtifactService.create_artifact(
        conversation_id=conversation_id,
        artifact_type=_ARTIFACT_TYPE,
        content={
            "question": question,
            "ballot_type": ballot_type,
            "options": options,
            "rounds": rounds,
            "max_turns": max_turns,
            "orchestration_mode": orchestration_mode,
            "deliberation_style": deliberation_style,
            "phase": "casting",
            "status_label": BALLOT_CASTING_STATUS,
            "cast": [],
            "turns": [],
            "votes": [],
            "tally": None,
        },
        created_by_part_id=message_id,
        state={"stream_status": "in_progress"},
    )


async def _update_artifact(artifact_id: str, content: dict[str, Any], message_id: str) -> Any:
    return await update_model_panel_artifact(
        artifact_id,
        content,
        message_id,
        event_prefix=_EVENT_PREFIX,
        artifact_label=_ARTIFACT_TYPE,
    )


async def _mark_complete(artifact_id: str, content: dict[str, Any], message_id: str) -> Any:
    return await mark_model_panel_complete(
        artifact_id,
        content,
        message_id,
        event_prefix=_EVENT_PREFIX,
        artifact_label=_ARTIFACT_TYPE,
    )


async def _mark_error(artifact_id: str, message_id: str, error: str, content: dict[str, Any]) -> Any:
    content["phase"] = "error"
    content["status_label"] = f"{BALLOT_ERROR_STATUS}: {error[:120]}"
    return await mark_model_panel_state(
        artifact_id,
        content,
        message_id,
        stream_status="error",
        event_prefix=_EVENT_PREFIX,
        artifact_label=_ARTIFACT_TYPE,
    )


async def _mark_cancelled(artifact_id: str, message_id: str, content: dict[str, Any]) -> Any:
    content["phase"] = "cancelled"
    content["status_label"] = "Cancelled"
    return await mark_model_panel_state(
        artifact_id,
        content,
        message_id,
        stream_status="cancelled",
        event_prefix=_EVENT_PREFIX,
        artifact_label=_ARTIFACT_TYPE,
    )


def _validate_vote_payload(payload: Any, ballot_type: str, options: list[str]) -> str | list[str]:
    if not isinstance(payload, dict):
        raise ValueError("vote response must be a JSON object")
    vote = payload.get("vote")
    allowed = set(options)
    if ballot_type == "multi_choice":
        if not isinstance(vote, list) or not vote:
            raise ValueError("multi_choice vote must be a non-empty array")
        clean: list[str] = []
        for item in vote:
            if not isinstance(item, str) or item not in allowed:
                raise ValueError("vote contains an option outside the ballot")
            if item in clean:
                raise ValueError("vote contains duplicate options")
            clean.append(item)
        return clean

    if not isinstance(vote, str) or vote not in allowed:
        raise ValueError("vote must be one exact ballot option")
    return vote


async def _cast_vote_with_model(
    *,
    llm_service: Any,
    model: str,
    member: dict[str, str],
    question: str,
    ballot_type: str,
    options: list[str],
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
    tenant_id: str | None,
) -> str | list[str]:
    prompt = build_vote_prompt(
        question=question,
        ballot_type=ballot_type,
        options=options,
        cast=cast,
        transcript=transcript,
        member=member,
    )
    response = await llm_service.create_chat_completion(
        messages=[{"role": "user", "content": prompt}],
        model=model,
        temperature=0.1,
        stream=False,
        response_format=build_vote_response_format(ballot_type, options),
        max_tokens=300,
        tenant_id=tenant_id,
        model_use_case="tool",
        request_timeout=LLM_LONG_TOOL_REQUEST_TIMEOUT,
    )
    content = response.choices[0].message.content or ""
    return _validate_vote_payload(json.loads(content), ballot_type, options)


async def _cast_vote(
    *,
    llm_service: Any,
    member: dict[str, str],
    question: str,
    ballot_type: str,
    options: list[str],
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
    tenant_id: str | None,
) -> dict[str, Any]:
    chain = _build_member_fallback_chain(member["model"])
    last_error: Exception | None = None
    for attempt_model in chain:
        try:
            vote = await _cast_vote_with_model(
                llm_service=llm_service,
                model=attempt_model,
                member=member,
                question=question,
                ballot_type=ballot_type,
                options=options,
                cast=cast,
                transcript=transcript,
                tenant_id=tenant_id,
            )
            return {
                "speaker": member["name"],
                "model": attempt_model,
                "primary_model": member["model"],
                "vote": vote,
                "status": "cast",
            }
        except (asyncio.CancelledError, OperationCancelled):
            raise
        except Exception as e:  # noqa: BLE001 — provider or shape errors fall through the member chain
            last_error = e
            continue

    return {
        "speaker": member["name"],
        "model": member["model"],
        "primary_model": member["model"],
        "vote": None,
        "status": "abstained",
        "error": redact_text(str(last_error), max_chars=240) if last_error else "empty_response",
    }


def _tally_votes(options: list[str], votes: list[dict[str, Any]]) -> dict[str, Any]:
    counts = dict.fromkeys(options, 0)
    cast_ballots = 0
    abstentions = 0

    for record in votes:
        if record.get("status") != "cast":
            abstentions += 1
            continue
        vote = record.get("vote")
        if isinstance(vote, list):
            cast_ballots += 1
            for option in vote:
                if option in counts:
                    counts[option] += 1
        elif isinstance(vote, str) and vote in counts:
            cast_ballots += 1
            counts[vote] += 1
        else:
            abstentions += 1

    top_count = max(counts.values()) if counts else 0
    winners = [option for option, count in counts.items() if count == top_count and count > 0]
    return {
        "total_ballots": len(votes),
        "cast_ballots": cast_ballots,
        "abstentions": abstentions,
        "options": [{"option": option, "votes": count} for option, count in counts.items()],
        "winners": winners,
        "tie": len(winners) > 1,
    }


def _format_answer(tally: dict[str, Any]) -> str:
    winners = tally.get("winners") or []
    option_counts = tally.get("options") or []
    counts_text = ", ".join(f"{item['option']}: {item['votes']}" for item in option_counts if isinstance(item, dict))
    if not winners:
        return f"Model Election result: no valid votes were cast. Tally: {counts_text}"
    if len(winners) == 1:
        return f"Model Election result: {winners[0]}. Tally: {counts_text}"
    return f"Model Election result: tie between {', '.join(winners)}. Tally: {counts_text}"


@tool(
    agent=["MainAgent"],
    name=_TOOL_NAME,
    label="Run a Model Election",
    description=(
        "Convene a panel of diverse LLMs, each cast as a historical philosopher, mathematician, scientist, or "
        "polymath persona, to deliberate on a bounded ballot question and then cast explicit votes. Use for "
        "true/false calls, single-choice decisions, multi-choice selections, classifications, or referenda where "
        "the final output should be a tallied vote rather than an essay."
    ),
    tags=["reasoning", "multi-llm", "vote", "deliberation"],
    group="Reasoning",
    icon="check_circle",
    show_in_panel=True,
    timeout=900,
)
async def model_election(
    question: str,
    ballot_type: BallotKind = "single_choice",
    options: BallotOptions = None,
    council_size: CouncilSize = 3,
    rounds: RoundCount = 2,
    deliberation_style: DeliberationStyle = "balanced",
    orchestration_mode: OrchestrationMode = "round_robin",
    max_turns: MaxTurns = 10,
    **kwargs: Any,
) -> AsyncGenerator[dict[str, Any] | ArtifactProgress, None]:
    """
    Convene a Model Election: deliberate, vote, tally.

    Args:
        question: The ballot question. Phrase it as the panel should consider it.
        ballot_type: Answer contract for the ballot: true_false, single_choice, or multi_choice.
        options: Required for single_choice/multi_choice. For true_false, omit or pass exactly ['True', 'False'].
        council_size: Number of voting panelists, 2-5.
        rounds: Round-robin deliberation rounds, 1-4.
        deliberation_style: Casting center of gravity and member-level style enum.
        orchestration_mode: Speaker scheduling mode. round_robin hears every panelist by round; directed lets the
            hidden Director convene voting before max_turns.
        max_turns: Maximum directed speaker turns.

    Returns:
        {"artifact_id": str, "answer": str, "tally": dict, "votes": list}
    """
    question = _require_question(question)
    if ballot_type not in ("true_false", "single_choice", "multi_choice"):
        raise _tool_error(
            "ballot_type must be one of: true_false, single_choice, multi_choice.",
            error_type="INVALID_BALLOT_TYPE",
        )
    options_list = _require_options(ballot_type, options)
    council_size = _require_int_bound(
        council_size,
        field_name="council_size",
        lo=_COUNCIL_SIZE_MIN,
        hi=_COUNCIL_SIZE_MAX,
    )
    rounds = _require_int_bound(rounds, field_name="rounds", lo=_ROUNDS_MIN, hi=_ROUNDS_MAX)
    max_turns = _require_int_bound(max_turns, field_name="max_turns", lo=_MAX_TURNS_MIN, hi=_MAX_TURNS_MAX)
    deliberation_style = _require_deliberation_style(deliberation_style)
    orchestration_mode = _require_orchestration_mode(orchestration_mode)

    conversation_id = kwargs.get("conversation_id")
    message_id = kwargs.get("message_id")
    parent_call_id = kwargs.get("call_id")
    tenant_id = kwargs.get("tenant_id")
    cancellation_token = kwargs.get("cancellation_token")

    if not conversation_id or not message_id:
        raise ValueError("model_election requires conversation_id and message_id to persist the artifact")

    llm_service = ServiceRegistry.get("llm_service")
    discussion_question = render_ballot_question(question, ballot_type, options_list)

    artifact = await _create_initial_artifact(
        conversation_id,
        message_id,
        question,
        ballot_type,
        options_list,
        rounds,
        max_turns,
        orchestration_mode,
        deliberation_style,
    )
    artifact_id = artifact.id
    content: dict[str, Any] = {
        "question": question,
        "ballot_type": ballot_type,
        "options": options_list,
        "rounds": rounds,
        "max_turns": max_turns,
        "orchestration_mode": orchestration_mode,
        "deliberation_style": deliberation_style,
        "phase": "casting",
        "status_label": BALLOT_CASTING_STATUS,
        "cast": [],
        "turns": [],
        "votes": [],
        "tally": None,
    }

    try:
        yield _model_election_result_delta(
            artifact_id,
            content,
            artifact=artifact,
            state={"stream_status": "in_progress"},
            conversation_id=conversation_id,
        )
        yield _model_election_progress(artifact_id, "casting", status_label=content["status_label"])

        cast = await _cast_council(
            llm_service,
            discussion_question,
            council_size,
            deliberation_style,
            tenant_id,
            tool_name=_TOOL_NAME,
            event_prefix=_EVENT_PREFIX,
        )
        if not cast:
            raise ValueError("casting produced an empty panel")

        content["cast"] = cast
        content["phase"] = "cast_assembled"
        content["status_label"] = CAST_ASSEMBLED_TEMPLATE.format(names=", ".join(member["name"] for member in cast))
        artifact = await _update_artifact(artifact_id, content, message_id)
        yield _model_election_result_delta(
            artifact_id,
            content,
            artifact=artifact,
            state={"stream_status": "in_progress"},
            conversation_id=conversation_id,
        )
        yield _model_election_progress(
            artifact_id,
            "cast_assembled",
            cast=[member["name"] for member in cast],
            status_label=content["status_label"],
        )

        planned_turns = len(cast) * rounds if orchestration_mode == "round_robin" else max_turns
        if orchestration_mode == "round_robin":
            for r in range(1, rounds + 1):
                content["phase"] = f"round_{r}"
                content["status_label"] = _round_status(r, rounds)
                artifact = await _update_artifact(artifact_id, content, message_id)
                yield _model_election_result_delta(
                    artifact_id,
                    content,
                    artifact=artifact,
                    state={"stream_status": "executing"},
                    conversation_id=conversation_id,
                )
                yield _model_election_progress(
                    artifact_id,
                    f"round_{r}_start",
                    round=r,
                    rounds=rounds,
                    completed_turns=_completed_turn_count(content["turns"]),
                    total_turns=planned_turns,
                    status_label=content["status_label"],
                )

                for member in cast:
                    async for update in _run_visible_member_turn(
                        member=member,
                        question=discussion_question,
                        cast=cast,
                        content=content,
                        round_num=r,
                        total_rounds=rounds,
                        total_turns=planned_turns,
                        turn_phase=f"round_{r}_turn",
                        turn_done_phase=f"round_{r}_turn_done",
                        artifact_id=artifact_id,
                        message_id=message_id,
                        conversation_id=conversation_id,
                        parent_call_id=parent_call_id,
                        cancellation_token=cancellation_token,
                        update_artifact_fn=_update_artifact,
                        result_delta_fn=_model_election_result_delta,
                        progress_fn=_model_election_progress,
                    ):
                        yield update
        else:
            cast_by_name = {member["name"]: member for member in cast}
            directed_rounds = max(1, math.ceil(max_turns / len(cast)))
            for turn_number in range(1, max_turns + 1):
                decision = await _direct_next_speaker(
                    llm_service=llm_service,
                    question=discussion_question,
                    cast=cast,
                    transcript=_finalized_transcript(content["turns"]),
                    max_turns=max_turns,
                    tenant_id=tenant_id,
                    convene_destination="voting",
                    tool_name=_TOOL_NAME,
                    event_prefix=_EVENT_PREFIX,
                )
                if decision["convene_panel"]:
                    break

                round_num = max(1, math.ceil(turn_number / len(cast)))
                content["phase"] = f"directed_turn_{turn_number}"
                content["status_label"] = _round_status(round_num, directed_rounds)
                artifact = await _update_artifact(artifact_id, content, message_id)
                yield _model_election_result_delta(
                    artifact_id,
                    content,
                    artifact=artifact,
                    state={"stream_status": "executing"},
                    conversation_id=conversation_id,
                )
                yield _model_election_progress(
                    artifact_id,
                    f"directed_turn_{turn_number}_start",
                    round=round_num,
                    rounds=directed_rounds,
                    completed_turns=_completed_turn_count(content["turns"]),
                    total_turns=max_turns,
                    status_label=content["status_label"],
                )

                async for update in _run_visible_member_turn(
                    member=cast_by_name[decision["next_speaker"]],
                    question=discussion_question,
                    cast=cast,
                    content=content,
                    round_num=round_num,
                    total_rounds=directed_rounds,
                    total_turns=max_turns,
                    turn_phase=f"directed_turn_{turn_number}",
                    turn_done_phase=f"directed_turn_{turn_number}_done",
                    artifact_id=artifact_id,
                    message_id=message_id,
                    conversation_id=conversation_id,
                    parent_call_id=parent_call_id,
                    cancellation_token=cancellation_token,
                    update_artifact_fn=_update_artifact,
                    result_delta_fn=_model_election_result_delta,
                    progress_fn=_model_election_progress,
                ):
                    yield update

        content["phase"] = "voting"
        content["status_label"] = BALLOT_VOTING_STATUS
        artifact = await _update_artifact(artifact_id, content, message_id)
        yield _model_election_result_delta(
            artifact_id,
            content,
            artifact=artifact,
            state={"stream_status": "executing"},
            conversation_id=conversation_id,
        )
        yield _model_election_progress(
            artifact_id,
            "voting",
            completed_turns=_completed_turn_count(content["turns"]),
            total_turns=planned_turns,
            status_label=content["status_label"],
        )

        vote_semaphore = asyncio.Semaphore(4)
        transcript = _finalized_transcript(content["turns"])

        async def _cast_member_vote(index: int, member: dict[str, Any]) -> tuple[int, dict[str, Any], dict[str, Any]]:
            async with vote_semaphore:
                vote = await _cast_vote(
                    llm_service=llm_service,
                    member=member,
                    question=question,
                    ballot_type=ballot_type,
                    options=options_list,
                    cast=cast,
                    transcript=transcript,
                    tenant_id=tenant_id,
                )
                return index, member, vote

        vote_tasks = [asyncio.create_task(_cast_member_vote(index, member)) for index, member in enumerate(cast)]
        completed_votes: list[tuple[int, dict[str, Any]]] = []
        try:
            for vote_task in asyncio.as_completed(vote_tasks):
                index, member, vote = await vote_task
                completed_votes.append((index, vote))
                votes = [completed_vote for _index, completed_vote in completed_votes]
                content["votes"] = votes
                content["tally"] = _tally_votes(options_list, votes)
                artifact = await _update_artifact(artifact_id, content, message_id)
                yield _model_election_result_delta(
                    artifact_id,
                    content,
                    artifact=artifact,
                    state={"stream_status": "executing"},
                    conversation_id=conversation_id,
                )
                yield _model_election_progress(
                    artifact_id,
                    "vote_cast",
                    speaker=member["name"],
                    votes_cast=len(completed_votes),
                    total_votes=len(cast),
                    status_label=content["status_label"],
                )
        except Exception:
            for vote_task in vote_tasks:
                vote_task.cancel()
            await asyncio.gather(*vote_tasks, return_exceptions=True)
            raise

        votes = [vote for _index, vote in sorted(completed_votes, key=lambda item: item[0])]
        content["votes"] = votes
        content["tally"] = _tally_votes(options_list, votes)

        tally = _tally_votes(options_list, votes)
        if tally["cast_ballots"] == 0:
            content["votes"] = votes
            content["tally"] = tally
            raise ToolError(
                "Model Election voting failed: no panelist cast a valid vote.",
                tool_name=_TOOL_NAME,
                error_type="VOTING_EXHAUSTED",
            )
        answer = _format_answer(tally)
        content["phase"] = "complete"
        content["status_label"] = BALLOT_COMPLETE_STATUS
        content["votes"] = votes
        content["tally"] = tally
        content["answer"] = answer
        artifact = await _mark_complete(artifact_id, content, message_id)
        yield _model_election_result_delta(
            artifact_id,
            content,
            artifact=artifact,
            state={"stream_status": "complete"},
            conversation_id=conversation_id,
        )
        yield _model_election_progress(
            artifact_id,
            "complete",
            votes_cast=tally["cast_ballots"],
            total_votes=tally["total_ballots"],
            status_label=content["status_label"],
        )
    except (asyncio.CancelledError, OperationCancelled, GeneratorExit):
        with contextlib.suppress(Exception):
            await _mark_cancelled(artifact_id, message_id, content)
        raise
    except Exception as e:  # noqa: BLE001 — top-level tool handler, surface cleanly
        safe_error = redact_text(str(e))
        artifact = await _mark_error(artifact_id, message_id, safe_error, content)
        yield _model_election_result_delta(
            artifact_id,
            content,
            artifact=artifact,
            state={"stream_status": "error"},
            conversation_id=conversation_id,
            error=safe_error,
        )
        yield {
            "type": "model_election_error",
            "artifact_id": artifact_id,
            "artifact_type": _ARTIFACT_TYPE,
            "error": safe_error,
            "answer": f"The Model Election could not complete. Partial deliberation is available. Error: {safe_error}",
        }
        return

    yield {
        "type": "model_election_result",
        "artifact_id": artifact_id,
        "artifact_type": _ARTIFACT_TYPE,
        "answer": answer,
        "ballot_type": ballot_type,
        "options": options_list,
        "cast": [member["name"] for member in cast],
        "votes": votes,
        "tally": tally,
        "deliberation_style": deliberation_style,
        "orchestration_mode": orchestration_mode,
        "max_turns": max_turns,
        "rounds_run": _rounds_run(content["turns"]),
        "turns_run": _completed_turn_count(content["turns"]),
    }
