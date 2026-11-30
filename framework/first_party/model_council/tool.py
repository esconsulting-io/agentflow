"""
Model Council — a bounded multi-LLM debate tool.

Convenes N council members (each a ``ModelCouncilAgent`` conversation with its
own persona + seated model) to deliberate on a user question, then either synthesizes
their transcript into a single well-reasoned answer or has every member vote on fixed
options and tallies the ballots. Produces a ``model_council`` artifact that the receiving
agent may include in its response.

Models: each member runs on one seated model (the call's ``models``, else the workspace
default council models, the first ``council_size`` when set), each used exactly once. The
``ModelCouncilAgent``'s configured model, the moderator, runs every casting, director and
synthesis call with the agent's configured reasoning (else the model's catalog default).
A ballot is cast on the voting member's own seated model. A model the tenant cannot run
refuses the call; no model is ever replaced.

Shape of a single invocation:
  1. Seat and resolve the models, then create the artifact (state=in_progress)
  2. Cast the council — one moderator call returns strict JSON
     {"cast": [{"name", "pov", "deliberation_style"}, ...]}; member i takes seat i's model
  3. Run debate turns:
       - round_robin: each cast member speaks once per requested round.
       - directed: a hidden Director returns {"next_speaker", "convene_panel"} until
         the panel is convened or max_turns is reached.
  4. Finish by ``judgment_type``: stream the moderator's synthesis into
     artifact.content.synthesis, or (``vote``) collect one ballot per member into
     artifact.content.votes and tally them into artifact.content.tally
  5. Mark artifact complete; return its ID to the receiving agent

The tool updates the durable artifact and yields compact
``artifact_progress`` / ``artifact_result_delta`` deltas so clients can keep
cached state current without choosing whether the artifact is presented.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
import json
import math
from typing import Annotated, Any, Literal, get_args

import jiter
from pydantic import Field

from config.settings import LLM_LONG_TOOL_REQUEST_TIMEOUT
from framework.artifacts.progress import ArtifactProgress
from framework.cancellation import OperationCancelled
from framework.context.tool_context import get_knowledge_base_scope, get_knowledge_bases
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.first_party.model_council.agent import ModelCouncilAgent
from framework.first_party.model_council.personas import (
    CAST_ASSEMBLED_TEMPLATE,
    CASTING_STATUS,
    COMPLETE_STATUS,
    COUNCIL_CANCELLED_STATUS,
    COUNCIL_DEGRADED_STATUS,
    COUNCIL_DEGRADED_SYNTHESIS,
    COUNCIL_ERROR_STATUS,
    COUNCIL_MEMBER_SPEAKING_TEMPLATE,
    COUNCIL_ROSTER,
    COURT_COMPLETE_STATUS,
    COURT_JUDGMENT_TYPES,
    COURT_SYNTHESIS_STATUS,
    DELIBERATION_STYLES,
    INDEPENDENT_ANALYSIS_STATUS,
    INDEPENDENT_MEMBER_DONE_TEMPLATE,
    JUDGMENT_TYPES,
    RAPPORTEUR_COMPLETE_STATUS,
    RAPPORTEUR_SYNTHESIS_STATUS,
    ROUND_FINAL_STATUS,
    ROUND_MIDDLE_STATUS,
    ROUND_OPENING_STATUS,
    SYNTHESIS_STATUS,
    VOTE_COMPLETE_STATUS,
    VOTING_STATUS,
)
from framework.first_party.model_council.prompts import (
    CASTING_RESPONSE_FORMAT,
    DIRECTOR_RESPONSE_FORMAT,
    RAPPORTEUR_RESPONSE_FORMAT,
    build_casting_prompt,
    build_debater_user_prompt,
    build_director_prompt,
    build_independent_user_prompt,
    build_rapporteur_prompt,
    build_synthesis_prompt,
    build_vote_prompt,
    build_vote_response_format,
    render_ballot_question,
    render_persona_header,
)
from framework.llm.reasoning import background_reasoning_for_model
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import EventType, reserve_owned_seq_block
from framework.security.redaction import redact_text
from framework.services.artifact_service import ArtifactService
from framework.services.service_registry import ServiceRegistry
from framework.streaming.event_collection import get_end_event_result, visible_text_delta
from framework.tools.runtime_context import ToolRuntimeContext
from tools.internal._model_panel_artifacts import (
    PanelModels,
    PanelModelSeating,
    PanelQuestion,
    PanelSize,
    _require_panel_deliberation_style,
    _require_panel_int_bound,
    _require_panel_question,
    complete_model_panel_artifact,
    mark_model_panel_state,
    model_panel_progress,
    model_panel_result_delta,
    resolve_panel_models,
    update_model_panel_artifact,
)

logger = get_logger()

_ARTIFACT_TYPE = "model_council"

# Bounds — protect against runaway LLM costs from over-eager parameters.
_ROUNDS_MIN, _ROUNDS_MAX = 1, 4
_MAX_TURNS_MIN, _MAX_TURNS_MAX = 1, 20
_OPTIONS_MIN, _OPTIONS_MAX = 2, 8
# Ballots are cast in parallel, at most this many at a time.
_VOTE_CONCURRENCY = 4

RoundCount = Annotated[int, Field(ge=_ROUNDS_MIN, le=_ROUNDS_MAX)]
MaxTurns = Annotated[int, Field(ge=_MAX_TURNS_MIN, le=_MAX_TURNS_MAX)]
OrchestrationMode = Literal["round_robin", "directed", "independent"]
# Derived from the Literal so the runtime validation check can't drift from the annotated type.
ORCHESTRATION_MODES: tuple[str, ...] = get_args(OrchestrationMode)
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
            "Council-level debate posture. The casting model uses this as the center of gravity while assigning each "
            "speaker an explicit deliberation_style from the same enum."
        )
    ),
]
JudgmentType = Literal[
    "consolidated_recommendation",
    "majority_opinion",
    "concurring_opinion",
    "dissenting_opinion",
    "rapporteur",
    "vote",
]
BallotType = Literal["single_choice", "multi_choice"]
JudgmentTypeSelection = Annotated[
    tuple[JudgmentType, ...],
    Field(
        min_length=1,
        max_length=4,
        description=(
            "One or more final answer sections. Use ['consolidated_recommendation'] for the standard chair "
            "recommendation. For court-style judgments, use ['majority_opinion'] and optionally add "
            "'concurring_opinion' and/or 'dissenting_opinion'. Use ['rapporteur'] for a structured "
            "concordance (JSON: agreement/divergence map plus one fused recommendation) instead of prose. Use "
            "['vote'] with options to have every member vote on fixed options and get a tally instead of prose. "
            "'rapporteur' and 'vote' must each be used alone."
        ),
    ),
]

# Persist streamed synthesis at most every N characters to avoid DB thrashing.
_SYNTHESIS_UPDATE_STRIDE = 80
_SYNTHESIS_MAX_TOKENS = 1200
_RAPPORTEUR_MAX_TOKENS = 2400


def _require_judgment_type(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)) or isinstance(value, str) or not value:
        raise ToolError(
            "judgment_type must be a non-empty list of judgment type values.",
            tool_name="model_council",
            error_type="INVALID_JUDGMENT_TYPE",
        )
    allowed = set(JUDGMENT_TYPES)
    selected: list[str] = []
    for item in value:
        if not isinstance(item, str) or item not in allowed:
            raise ToolError(
                f"judgment_type must contain only these values: {', '.join(JUDGMENT_TYPES)}.",
                tool_name="model_council",
                error_type="INVALID_JUDGMENT_TYPE",
            )
        if item in selected:
            raise ToolError(
                "judgment_type cannot contain duplicate values.",
                tool_name="model_council",
                error_type="INVALID_JUDGMENT_TYPE",
            )
        selected.append(item)

    for alone in ("rapporteur", "vote"):
        if alone in selected and len(selected) > 1:
            raise ToolError(
                f"judgment_type '{alone}' must be used alone; it cannot be combined with other sections.",
                tool_name="model_council",
                error_type="INVALID_JUDGMENT_TYPE",
            )

    court_sections = [item for item in selected if item in COURT_JUDGMENT_TYPES]
    if "consolidated_recommendation" in selected and court_sections:
        raise ToolError(
            "judgment_type cannot combine consolidated_recommendation with court opinion sections.",
            tool_name="model_council",
            error_type="INVALID_JUDGMENT_TYPE",
        )
    if court_sections and "majority_opinion" not in selected:
        raise ToolError(
            "court-style judgment_type selections must include majority_opinion.",
            tool_name="model_council",
            error_type="INVALID_JUDGMENT_TYPE",
        )
    return selected


def _is_court_judgment(judgment_type: list[str]) -> bool:
    return any(item in COURT_JUDGMENT_TYPES for item in judgment_type)


def _is_rapporteur_judgment(judgment_type: list[str]) -> bool:
    return "rapporteur" in judgment_type


def _require_ballot(judgment_type: list[str], options: Any, ballot_type: Any) -> tuple[str, list[str]] | None:
    """The ``(ballot_type, options)`` a vote runs on, or ``None`` for a judgment that is not a vote.

    A vote requires 2-8 distinct, non-empty option strings without surrounding whitespace, and is
    ``single_choice`` when ``ballot_type`` is omitted. Every other judgment refuses both arguments.
    """
    if "vote" not in judgment_type:
        for name, value, error_type in (
            ("options", options, "INVALID_BALLOT_OPTIONS"),
            ("ballot_type", ballot_type, "INVALID_BALLOT_TYPE"),
        ):
            if value is not None:
                raise ToolError(
                    f"{name} is only valid when judgment_type is ['vote']; omit it.",
                    tool_name="model_council",
                    error_type=error_type,
                )
        return None

    if ballot_type is None:
        ballot_type = "single_choice"
    elif ballot_type not in get_args(BallotType):
        raise ToolError(
            f"ballot_type must be one of: {', '.join(get_args(BallotType))}.",
            tool_name="model_council",
            error_type="INVALID_BALLOT_TYPE",
        )

    def _options_error(message: str) -> ToolError:
        return ToolError(message, tool_name="model_council", error_type="INVALID_BALLOT_OPTIONS")

    if options is None:
        raise _options_error(
            "options is required when judgment_type is ['vote']: pass the exact option strings the council votes on."
        )
    if not isinstance(options, (list, tuple)) or not _OPTIONS_MIN <= len(options) <= _OPTIONS_MAX:
        raise _options_error(f"options must contain between {_OPTIONS_MIN} and {_OPTIONS_MAX} values.")
    clean: list[str] = []
    for option in options:
        if not isinstance(option, str) or not option:
            raise _options_error("every option must be a non-empty string.")
        if option != option.strip():
            raise _options_error("options must not contain leading or trailing whitespace.")
        if option in clean:
            raise _options_error("options cannot contain duplicate values.")
        clean.append(option)
    return ballot_type, clean


def _round_status(round_num: int, total_rounds: int) -> str:
    """Pick the artifact status for ``round_num`` of ``total_rounds``."""
    if round_num == total_rounds:
        return ROUND_FINAL_STATUS
    if round_num == 1:
        return ROUND_OPENING_STATUS
    return ROUND_MIDDLE_STATUS


def _finalized_transcript(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strip the UI-only ``streaming`` flag before passing turns to an LLM."""
    return [{k: v for k, v in t.items() if k != "streaming"} for t in turns]


def _completed_turn_count(turns: list[dict[str, Any]]) -> int:
    return sum(1 for turn in turns if turn.get("argument") and not turn.get("failed"))


def _failed_turn_count(turns: list[dict[str, Any]]) -> int:
    return sum(1 for turn in turns if turn.get("failed"))


def _active_turns(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return only the turns whose member actually spoke (``failed`` is falsey).

    Failed turns contain no member contribution. The all-failed case is short-circuited before
    that final step runs (see the degraded path in ``model_council``), so this filter
    is only ever reached with at least one active turn.
    """
    return [turn for turn in turns if not turn.get("failed")]


def _rounds_run(turns: list[dict[str, Any]]) -> int:
    round_numbers = [turn.get("round") for turn in turns]
    return max((round_num for round_num in round_numbers if isinstance(round_num, int)), default=0)


def _model_council_progress(
    artifact_id: str,
    phase: str,
    *,
    status_label: str,
) -> ArtifactProgress:
    return model_panel_progress(_ARTIFACT_TYPE, artifact_id, phase, status_label=status_label)


def _model_council_result_delta(
    artifact_id: str,
    content: dict[str, Any],
    *,
    state: dict[str, Any],
    conversation_id: str,
    artifact: Any | None = None,
) -> dict[str, Any]:
    return model_panel_result_delta(
        _ARTIFACT_TYPE,
        artifact_id,
        content,
        artifact=artifact,
        state=state,
        conversation_id=conversation_id,
    )


def _initial_content(
    question: str,
    rounds: int,
    max_turns: int,
    orchestration_mode: str,
    deliberation_style: str,
    judgment_type: list[str],
    ballot: tuple[str, list[str]] | None,
) -> dict[str, Any]:
    """The artifact content skeleton used both to create the artifact and to seed
    the in-memory mirror the tool mutates as the debate progresses. A vote adds
    its ``ballot_type`` and ``options`` and the empty ``votes`` / ``tally`` the
    voting step fills."""
    content: dict[str, Any] = {
        "question": question,
        "rounds": rounds,
        "max_turns": max_turns,
        "orchestration_mode": orchestration_mode,
        "deliberation_style": deliberation_style,
        "judgment_type": judgment_type,
        "phase": "casting",
        "status_label": CASTING_STATUS,
        "cast": [],
        "turns": [],
        "synthesis": None,
        "rapporteur": None,
        # ``degraded`` is the SPA contract: true ⇔ every member failed, so no
        # synthesizer ran and ``synthesis`` is an honest "could not convene"
        # message rather than an LLM recommendation.
        "degraded": False,
    }
    if ballot is not None:
        ballot_type, options = ballot
        content.update({"ballot_type": ballot_type, "options": options, "votes": [], "tally": None})
    return content


async def _create_initial_artifact(
    conversation_id: str,
    message_id: str,
    content: dict[str, Any],
) -> Any:
    return await ArtifactService.create_artifact(
        conversation_id=conversation_id,
        artifact_type=_ARTIFACT_TYPE,
        content=content,
        created_by_part_id=message_id,
        state={"stream_status": "in_progress"},
    )


async def _update_artifact(artifact_id: str, content: dict[str, Any], message_id: str) -> Any:
    return await update_model_panel_artifact(artifact_id, content, message_id)


async def _mark_complete(artifact_id: str, content: dict[str, Any], message_id: str) -> Any:
    return await complete_model_panel_artifact(artifact_id, content, message_id)


async def _mark_error(artifact_id: str, message_id: str, error: str, content: dict[str, Any]) -> Any:
    content["phase"] = "error"
    content["status_label"] = f"The Council drops its chalk: {error[:120]}"
    return await mark_model_panel_state(
        artifact_id,
        content,
        message_id,
        stream_status="error",
    )


async def _mark_cancelled(artifact_id: str, message_id: str, content: dict[str, Any]) -> Any:
    content["phase"] = "cancelled"
    content["status_label"] = "Cancelled"
    return await mark_model_panel_state(
        artifact_id,
        content,
        message_id,
        stream_status="cancelled",
    )


async def _structured_call(
    llm_service: Any,
    *,
    seating: PanelModelSeating,
    messages: list[dict[str, str]],
    response_format: dict[str, Any],
    validate: Callable[[Any], Any],
    max_tokens: int,
    tenant_id: str | None,
    error_type: str,
    failure: str,
) -> Any:
    """One non-streaming structured-JSON call on the moderator model with its configured reasoning.

    ``create_chat_completion(stream=False, response_format=...)`` → ``json.loads`` →
    ``validate(parsed_json)``, which returns the site-specific result. A provider error or a
    payload ``validate`` rejects raises ``ToolError(error_type=...)`` naming the model; no other
    model is tried. Cancellation re-raises.
    """
    model = seating.moderator
    try:
        response = await llm_service.create_chat_completion(
            messages=messages,
            model=model,
            stream=False,
            reasoning=seating.moderator_reasoning(max_tokens),
            response_format=response_format,
            max_tokens=max_tokens,
            tenant_id=tenant_id,
            request_timeout=LLM_LONG_TOOL_REQUEST_TIMEOUT,
        )
        content = response.choices[0].message.content or ""
        return validate(json.loads(content))
    except (asyncio.CancelledError, OperationCancelled):
        raise
    except Exception as e:  # noqa: BLE001 — any provider or payload error fails the call, naming its model
        raise ToolError(
            f"{failure} on model '{model}': {redact_text(str(e), max_chars=240)}",
            tool_name="model_council",
            details={"model": model},
            error_type=error_type,
        ) from e


async def _cast_council(
    llm_service: Any,
    question: str,
    seating: PanelModelSeating,
    deliberation_style: str,
    tenant_id: str | None,
) -> list[dict[str, str]]:
    """Cast one persona per seated model in a single moderator call returning strict JSON.

    The casting payload must name exactly ``len(members)`` distinct roster personas, each
    with a non-blank POV and a known deliberation style; anything else fails the call naming
    the moderator model. Member ``i`` takes seat ``i``'s model, so every seated model is used
    exactly once.
    """
    members = seating.members
    prompt = build_casting_prompt(question, len(members), deliberation_style)
    messages = [{"role": "user", "content": prompt}]
    roster_set = set(COUNCIL_ROSTER)
    style_set = set(DELIBERATION_STYLES)

    def _extract_cast(payload: Any) -> list[dict[str, str]]:
        cast = payload.get("cast")
        if not isinstance(cast, list) or len(cast) != len(members):
            raise ValueError(f"casting must return exactly {len(members)} council members")
        clean: list[dict[str, str]] = []
        for entry, model in zip(cast, members, strict=True):
            if not isinstance(entry, dict):
                raise ValueError("every cast entry must be an object")
            name, pov, member_style = entry.get("name"), entry.get("pov"), entry.get("deliberation_style")
            if not isinstance(name, str) or name not in roster_set:
                raise ValueError(f"cast name {name!r} is not on the roster")
            if any(member["name"] == name for member in clean):
                raise ValueError(f"cast name {name!r} is repeated")
            if not isinstance(member_style, str) or member_style not in style_set:
                raise ValueError(f"deliberation_style {member_style!r} is not a known style")
            if not isinstance(pov, str) or not pov.strip():
                raise ValueError(f"{name} has a blank pov")
            clean.append({"name": name, "pov": pov.strip(), "deliberation_style": member_style, "model": model})
        return clean

    return await _structured_call(
        llm_service,
        seating=seating,
        messages=messages,
        response_format=CASTING_RESPONSE_FORMAT,
        validate=_extract_cast,
        max_tokens=1200,
        tenant_id=tenant_id,
        error_type="CASTING_FAILED",
        failure="Model Council casting failed",
    )


async def _direct_next_speaker(
    llm_service: Any,
    question: str,
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
    max_turns: int,
    tenant_id: str | None,
    *,
    seating: PanelModelSeating,
    convene_destination: str,
) -> dict[str, Any]:
    """Ask the hidden Director whether to hear another speaker.

    The Director is intentionally narrow: it returns only ``next_speaker`` and
    ``convene_panel``. No hidden instructions or rationales are passed to
    council members.
    """
    prompt = build_director_prompt(question, cast, transcript, max_turns, convene_destination=convene_destination)
    messages = [{"role": "user", "content": prompt}]
    cast_by_name = {member["name"]: member for member in cast}

    def _extract_decision(payload: Any) -> dict[str, Any]:
        next_speaker = payload.get("next_speaker")
        convene_panel = payload.get("convene_panel")
        if not isinstance(next_speaker, str) or next_speaker not in cast_by_name:
            raise ValueError("director returned a next_speaker outside the cast")
        if not isinstance(convene_panel, bool):
            raise ValueError("director returned a non-boolean convene_panel")
        if convene_panel and not transcript:
            raise ValueError("director cannot convene before any council member has spoken")
        return {"next_speaker": next_speaker, "convene_panel": convene_panel}

    return await _structured_call(
        llm_service,
        seating=seating,
        messages=messages,
        response_format=DIRECTOR_RESPONSE_FORMAT,
        validate=_extract_decision,
        max_tokens=300,
        tenant_id=tenant_id,
        error_type="DIRECTOR_FAILED",
        failure="Model Council director failed",
    )


def _extract_member_text_from_end_event(end_event: Any) -> str:
    """Pull the council member's contribution out of the sub-agent's END event content."""
    has_result, result = get_end_event_result(end_event)
    if not has_result:
        return ""
    if isinstance(result, str):
        return result.strip()
    if isinstance(result, dict):
        # Some agents return {"text": ...} or {"response": ...} shapes.
        for key in ("text", "response", "message", "answer", "content"):
            value = result.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return json.dumps(result)[:2000]
    return ""


def _extract_error_message(error_event: Any) -> str:
    """Pull a human-readable error out of an Event.error content dict."""
    content = getattr(error_event, "content", None)
    if isinstance(content, dict):
        return str(content.get("error_message") or content.get("message") or content)
    return str(content or "unknown error")


@dataclass
class MemberConversation:
    """One council seat's ordinary agent and conversation history for this panel."""

    agent: ModelCouncilAgent = field(default_factory=ModelCouncilAgent)
    history: list[dict[str, Any]] = field(default_factory=list)
    transcript_offset: int = 0
    root_call_id: str | None = None


async def _run_member_model_turn(
    model: str,
    message: str,
    conversation_id: str | None,
    message_id: str | None,
    parent_call_id: str | None,
    cancellation_token: asyncio.Event | None,
    memory_enabled: bool,
    conversation: MemberConversation,
) -> tuple[str, Exception | None]:
    """One council member turn on the member's seated ``model``.

    Returns ``(text, error)``. ``text`` is non-empty on success, empty on failure.
    ``error`` is set when the attempt failed (either via exception during
    iteration or via an ``EventType.ERROR`` event surfaced by the sub-agent).

    ``cancellation_token`` is the parent's token (``runtime.cancellation_token``
    of the council tool call). Forwarding it into ``execute_as_tool`` ensures a root
    ``cancel_call`` propagates into each council member sub-agent's ``_do`` loop instead
    of letting the debate run to completion on a cancelled session.
    """
    debater = conversation.agent
    debater._ensure_initialized()

    accumulated_text = ""
    final_end_event = None
    error_event = None
    try:
        initial_seq, seq_block_end = (
            await reserve_owned_seq_block(conversation_id) if conversation_id is not None else (None, None)
        )
        async for event in debater.execute_as_tool(
            message=message,
            conversation_id=conversation_id,
            model=model,
            blocking=True,
            parent_call_id=parent_call_id,
            root_call_id=conversation.root_call_id,
            message_id=message_id,
            conversation_history=conversation.history,
            history_preloaded=True,
            initial_seq=initial_seq,
            seq_block_end=seq_block_end,
            verbose=False,
            cancellation_token=cancellation_token,
            request_context=RuntimeContext(
                agent_invocation_mode=AgentInvocationMode.DELEGATED,
                knowledge_bases=get_knowledge_bases(),
                knowledge_base_scope=get_knowledge_base_scope(),
                memory_enabled=memory_enabled,
            ),
        ):
            delta_text = visible_text_delta(event)
            if delta_text is not None:
                if event.parent_call_id is None or event.parent_call_id == parent_call_id:
                    accumulated_text += delta_text
            elif event.type == EventType.END:
                final_end_event = event
            elif event.type == EventType.ERROR:
                error_event = event
    except (asyncio.CancelledError, OperationCancelled):
        raise
    except Exception as e:  # noqa: BLE001 — any provider/infra failure marks the member's turn failed
        return "", e

    if error_event is not None:
        return "", RuntimeError(_extract_error_message(error_event))

    text = _extract_member_text_from_end_event(final_end_event) if final_end_event else ""
    if not text and accumulated_text:
        text = accumulated_text.strip()
    return text, None


def _persona_prefix(member: dict[str, str]) -> str:
    """The per-member persona header prepended to every council member message.

    Adds a trailing blank line after the shared ``render_persona_header`` so the
    debate/independent base message reads as a distinct block.
    """
    return f"{render_persona_header(member)}\n"


async def _invoke_member(
    member: dict[str, str],
    base_message: str,
    conversation_id: str | None,
    message_id: str | None,
    parent_call_id: str | None,
    cancellation_token: asyncio.Event | None,
    memory_enabled: bool,
    conversation: MemberConversation,
) -> tuple[str, bool]:
    """Prepend the persona to ``base_message`` and run the turn on the member's seated model.

    Shared by the debate (``_run_member_turn``) and independent
    (``_run_independent_member_turn``) callers. Returns ``(text, failed)``: the council
    member's contribution and ``False``, or, when the model fails or answers with nothing,
    an empty contribution and ``True``. No other model is tried.
    """
    message = f"{_persona_prefix(member)}{base_message}"
    text, error = await _run_member_model_turn(
        model=member["model"],
        message=message,
        conversation_id=conversation_id,
        message_id=message_id,
        parent_call_id=parent_call_id,
        cancellation_token=cancellation_token,
        memory_enabled=memory_enabled,
        conversation=conversation,
    )
    if text:
        return text, False
    logger.warning(
        "council member turn failed",
        event="model_council.debater_failed",
        data={
            "member": member["name"],
            "model": member["model"],
            "error": redact_text(str(error), max_chars=240) if error else "empty_response",
        },
    )
    return "", True


async def _run_member_turn(
    member: dict[str, str],
    question: str,
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
    round_num: int,
    total_rounds: int,
    is_final_round: bool,
    conversation_id: str | None,
    message_id: str | None,
    parent_call_id: str | None,
    cancellation_token: asyncio.Event | None,
    memory_enabled: bool,
    conversation: MemberConversation,
) -> tuple[str, bool]:
    """Invoke ModelCouncilAgent for a single council member's debate turn."""
    base_message = build_debater_user_prompt(
        question=question,
        cast=cast,
        transcript=(
            [turn for turn in transcript[conversation.transcript_offset :] if turn["speaker"] != member["name"]]
        ),
        round_num=round_num,
        total_rounds=total_rounds,
        is_final=is_final_round,
    )
    conversation.transcript_offset = len(transcript)
    return await _invoke_member(
        member=member,
        base_message=base_message,
        conversation_id=conversation_id,
        message_id=message_id,
        parent_call_id=parent_call_id,
        cancellation_token=cancellation_token,
        memory_enabled=memory_enabled,
        conversation=conversation,
    )


async def _run_independent_member_turn(
    member: dict[str, str],
    question: str,
    conversation_id: str | None,
    message_id: str | None,
    parent_call_id: str | None,
    cancellation_token: asyncio.Event | None,
    memory_enabled: bool,
    conversation: MemberConversation,
) -> tuple[str, bool]:
    """Invoke ModelCouncilAgent for a single council member's independent (no cross-talk) analysis."""
    base_message = build_independent_user_prompt(question)
    return await _invoke_member(
        member=member,
        base_message=base_message,
        conversation_id=conversation_id,
        message_id=message_id,
        parent_call_id=parent_call_id,
        cancellation_token=cancellation_token,
        memory_enabled=memory_enabled,
        conversation=conversation,
    )


async def _run_visible_member_turn(
    *,
    member: dict[str, str],
    question: str,
    cast: list[dict[str, str]],
    content: dict[str, Any],
    round_num: int,
    total_rounds: int,
    is_final_round: bool,
    turn_phase: str,
    turn_done_phase: str,
    artifact_id: str,
    message_id: str,
    conversation_id: str,
    parent_call_id: str | None,
    cancellation_token: Any,
    memory_enabled: bool,
    conversation: MemberConversation,
) -> AsyncGenerator[dict[str, Any] | ArtifactProgress, None]:
    """Append one visible council turn and stream the artifact/progress updates."""
    content["turns"].append(
        {
            "round": round_num,
            "speaker": member["name"],
            "pov": member["pov"],
            "deliberation_style": member["deliberation_style"],
            "model": member["model"],
            "argument": "",
            "failed": False,
            "streaming": True,
        }
    )
    content["status_label"] = COUNCIL_MEMBER_SPEAKING_TEMPLATE.format(name=member["name"])
    artifact = await _update_artifact(artifact_id, content, message_id)
    yield _model_council_result_delta(
        artifact_id,
        content,
        artifact=artifact,
        state={"stream_status": "executing"},
        conversation_id=conversation_id,
    )
    yield _model_council_progress(
        artifact_id,
        turn_phase,
        status_label=content["status_label"],
    )

    argument, failed = await _run_member_turn(
        member=member,
        question=question,
        cast=cast,
        transcript=_finalized_transcript(content["turns"][:-1]),
        round_num=round_num,
        total_rounds=total_rounds,
        is_final_round=is_final_round,
        conversation_id=conversation_id,
        message_id=message_id,
        parent_call_id=parent_call_id,
        cancellation_token=cancellation_token,
        memory_enabled=memory_enabled,
        conversation=conversation,
    )

    content["turns"][-1]["argument"] = argument
    content["turns"][-1]["failed"] = failed
    content["turns"][-1]["streaming"] = False
    artifact = await _update_artifact(artifact_id, content, message_id)
    yield _model_council_result_delta(
        artifact_id,
        content,
        artifact=artifact,
        state={"stream_status": "executing"},
        conversation_id=conversation_id,
    )
    yield _model_council_progress(
        artifact_id,
        turn_done_phase,
        status_label=content["status_label"],
    )


async def _emit_phase(
    *,
    artifact_id: str,
    message_id: str,
    conversation_id: str,
    content: dict[str, Any],
    phase: str,
    status_label: str,
    progress_phase: str,
    stream_status: str,
) -> AsyncGenerator[dict[str, Any] | ArtifactProgress, None]:
    """Set the artifact phase/status, persist it, then yield the result-delta and
    progress pair — the repeated transition emit shared across every panel phase."""
    content["phase"] = phase
    content["status_label"] = status_label
    artifact = await _update_artifact(artifact_id, content, message_id)
    yield _model_council_result_delta(
        artifact_id,
        content,
        artifact=artifact,
        state={"stream_status": stream_status},
        conversation_id=conversation_id,
    )
    yield _model_council_progress(
        artifact_id,
        progress_phase,
        status_label=status_label,
    )


async def run_panel_deliberation(
    *,
    llm_service: Any,
    question: str,
    seating: PanelModelSeating,
    deliberation_style: str,
    rounds: int,
    max_turns: int,
    orchestration_mode: str,
    content: dict[str, Any],
    artifact_id: str,
    message_id: str,
    conversation_id: str,
    parent_call_id: str | None,
    root_call_id: str | None,
    tenant_id: str | None,
    cancellation_token: Any,
    memory_enabled: bool,
    convene_destination: str,
) -> AsyncGenerator[dict[str, Any] | ArtifactProgress, None]:
    """Cast the council and run its speaker schedule.

    Casts the panel, emits ``cast_assembled`` and runs the round_robin /
    directed / independent speaker loop, yielding result-delta + progress
    deltas. ``convene_destination`` names the step the Director convenes the
    panel for (``synthesis`` or ``voting``); that final step stays in the tool.
    """
    # --- 1. Cast the panel --------------------------------------------------
    cast = await _cast_council(llm_service, question, seating, deliberation_style, tenant_id)

    conversations = {member["name"]: MemberConversation(root_call_id=root_call_id) for member in cast}
    content["cast"] = cast
    async for update in _emit_phase(
        artifact_id=artifact_id,
        message_id=message_id,
        conversation_id=conversation_id,
        content=content,
        phase="cast_assembled",
        status_label=CAST_ASSEMBLED_TEMPLATE.format(names=", ".join(member["name"] for member in cast)),
        progress_phase="cast_assembled",
        stream_status="in_progress",
    ):
        yield update

    # --- 2. Speaker scheduling ----------------------------------------------
    if orchestration_mode == "round_robin":
        for r in range(1, rounds + 1):
            async for update in _emit_phase(
                artifact_id=artifact_id,
                message_id=message_id,
                conversation_id=conversation_id,
                content=content,
                phase=f"round_{r}",
                status_label=_round_status(r, rounds),
                progress_phase=f"round_{r}_start",
                stream_status="executing",
            ):
                yield update

            for member in cast:
                async for update in _run_visible_member_turn(
                    member=member,
                    conversation=conversations[member["name"]],
                    question=question,
                    cast=cast,
                    content=content,
                    round_num=r,
                    total_rounds=rounds,
                    is_final_round=r == rounds,
                    turn_phase=f"round_{r}_turn",
                    turn_done_phase=f"round_{r}_turn_done",
                    artifact_id=artifact_id,
                    message_id=message_id,
                    conversation_id=conversation_id,
                    parent_call_id=parent_call_id,
                    cancellation_token=cancellation_token,
                    memory_enabled=memory_enabled,
                ):
                    yield update
    elif orchestration_mode == "directed":
        cast_by_name = {member["name"]: member for member in cast}
        directed_rounds = max(1, math.ceil(max_turns / len(cast)))
        for turn_number in range(1, max_turns + 1):
            decision = await _direct_next_speaker(
                llm_service=llm_service,
                question=question,
                cast=cast,
                transcript=_finalized_transcript(content["turns"]),
                max_turns=max_turns,
                tenant_id=tenant_id,
                seating=seating,
                convene_destination=convene_destination,
            )
            if decision["convene_panel"]:
                break

            round_num = max(1, math.ceil(turn_number / len(cast)))
            async for update in _emit_phase(
                artifact_id=artifact_id,
                message_id=message_id,
                conversation_id=conversation_id,
                content=content,
                phase=f"directed_turn_{turn_number}",
                status_label=_round_status(round_num, directed_rounds),
                progress_phase=f"directed_turn_{turn_number}_start",
                stream_status="executing",
            ):
                yield update

            async for update in _run_visible_member_turn(
                member=cast_by_name[decision["next_speaker"]],
                conversation=conversations[decision["next_speaker"]],
                question=question,
                cast=cast,
                content=content,
                round_num=round_num,
                total_rounds=directed_rounds,
                is_final_round=False,
                turn_phase=f"directed_turn_{turn_number}",
                turn_done_phase=f"directed_turn_{turn_number}_done",
                artifact_id=artifact_id,
                message_id=message_id,
                conversation_id=conversation_id,
                parent_call_id=parent_call_id,
                cancellation_token=cancellation_token,
                memory_enabled=memory_enabled,
            ):
                yield update
    elif orchestration_mode == "independent":
        content["phase"] = "independent_analysis"
        content["status_label"] = INDEPENDENT_ANALYSIS_STATUS
        # Pre-seed in cast order so parallel member results land deterministically.
        for member in cast:
            content["turns"].append(
                {
                    "round": 1,
                    "speaker": member["name"],
                    "pov": member["pov"],
                    "deliberation_style": member["deliberation_style"],
                    "model": member["model"],
                    "argument": "",
                    "failed": False,
                    "streaming": True,
                }
            )
        artifact = await _update_artifact(artifact_id, content, message_id)
        yield _model_council_result_delta(
            artifact_id,
            content,
            artifact=artifact,
            state={"stream_status": "executing"},
            conversation_id=conversation_id,
        )
        yield _model_council_progress(
            artifact_id,
            "independent_analysis_start",
            status_label=content["status_label"],
        )

        async def _analyze(index: int, member: dict[str, str]) -> tuple[int, str, bool]:
            text, failed = await _run_independent_member_turn(
                member=member,
                conversation=conversations[member["name"]],
                question=question,
                conversation_id=conversation_id,
                message_id=message_id,
                parent_call_id=parent_call_id,
                cancellation_token=cancellation_token,
                memory_enabled=memory_enabled,
            )
            return index, text, failed

        tasks = [asyncio.ensure_future(_analyze(index, member)) for index, member in enumerate(cast)]
        try:
            for coro in asyncio.as_completed(tasks):
                index, text, failed = await coro
                content["turns"][index]["argument"] = text
                content["turns"][index]["failed"] = failed
                content["turns"][index]["streaming"] = False
                speaker = content["turns"][index]["speaker"]
                content["status_label"] = INDEPENDENT_MEMBER_DONE_TEMPLATE.format(name=speaker)
                artifact = await _update_artifact(artifact_id, content, message_id)
                yield _model_council_result_delta(
                    artifact_id,
                    content,
                    artifact=artifact,
                    state={"stream_status": "executing"},
                    conversation_id=conversation_id,
                )
                yield _model_council_progress(
                    artifact_id,
                    "independent_turn_done",
                    status_label=content["status_label"],
                )
        finally:
            # Cancellation / GeneratorExit must not leak orphaned member
            # sub-agents — cancel anything still running and drain the tasks.
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    else:
        raise ValueError(f"unsupported orchestration_mode: {orchestration_mode}")


async def _stream_synthesis(
    llm_service: Any,
    question: str,
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
    judgment_type: list[str],
    tenant_id: str | None,
    artifact_id: str,
    message_id: str,
    artifact_content: dict[str, Any],
    *,
    seating: PanelModelSeating,
) -> AsyncGenerator[dict[str, Any], None]:
    """Stream the moderator's synthesis into ``artifact.content.synthesis``.

    Yields ``{"artifact_id": ...}`` deltas so the caller can snapshot each
    persisted content update into the live artifact cache. A provider error, or a
    stream that ends without text, raises ``ToolError(SYNTHESIS_FAILED)`` naming the
    moderator model; no other model is tried.
    """
    prompt = build_synthesis_prompt(question, cast, transcript, judgment_type)
    messages = [{"role": "user", "content": prompt}]
    moderator = seating.moderator

    synthesis_text = ""
    last_persisted_len = 0
    try:
        stream = await llm_service.create_chat_completion(
            messages=messages,
            model=moderator,
            stream=True,
            reasoning=seating.moderator_reasoning(_SYNTHESIS_MAX_TOKENS),
            max_tokens=_SYNTHESIS_MAX_TOKENS,
            tenant_id=tenant_id,
            request_timeout=LLM_LONG_TOOL_REQUEST_TIMEOUT,
        )
        async for chunk in stream:
            try:
                delta = chunk.choices[0].delta
                piece = getattr(delta, "content", None)
            except (AttributeError, IndexError, KeyError):
                piece = None
            if not piece:
                continue
            synthesis_text += piece
            if len(synthesis_text) - last_persisted_len >= _SYNTHESIS_UPDATE_STRIDE:
                artifact_content["synthesis"] = synthesis_text
                artifact = await _update_artifact(artifact_id, artifact_content, message_id)
                yield {"artifact_id": artifact_id, "artifact": artifact, "synthesis_chars": len(synthesis_text)}
                last_persisted_len = len(synthesis_text)
        if not synthesis_text:
            raise ValueError("the synthesis stream ended without text")
    except (asyncio.CancelledError, OperationCancelled):
        raise
    except Exception as e:  # noqa: BLE001 — any provider error fails the synthesis, naming its model
        raise ToolError(
            f"Model Council synthesis failed on model '{moderator}': {redact_text(str(e), max_chars=240)}",
            tool_name="model_council",
            details={"model": moderator},
            error_type="SYNTHESIS_FAILED",
        ) from e

    artifact_content["synthesis"] = synthesis_text
    artifact = await _update_artifact(artifact_id, artifact_content, message_id)
    yield {
        "artifact_id": artifact_id,
        "artifact": artifact,
        "synthesis_text": synthesis_text,
        "synthesis_chars": len(synthesis_text),
    }


_RAPPORTEUR_ANALYSIS_KEYS = (
    "consensus",
    "contradictions",
    "partial_coverage",
    "unique_insights",
    "blind_spots",
)


def _extract_concordance(payload: Any) -> tuple[str, dict[str, list[str]]]:
    """Authoritative validation of a fully-parsed rapporteur payload.

    Enforces the SPA contract: a non-empty ``fused_answer`` string plus an
    ``analysis`` dict carrying all five list keys. Raising here fails the
    rapporteur call (bad shape == provider error).
    """
    candidate_answer = payload.get("fused_answer")
    candidate_analysis = payload.get("analysis")
    if not isinstance(candidate_answer, str) or not candidate_answer.strip():
        raise ValueError("rapporteur returned an empty fused_answer")
    if not isinstance(candidate_analysis, dict) or not all(
        isinstance(candidate_analysis.get(key), list) for key in _RAPPORTEUR_ANALYSIS_KEYS
    ):
        raise ValueError("rapporteur analysis is missing one of the required arrays")
    return candidate_answer.strip(), {key: candidate_analysis[key] for key in _RAPPORTEUR_ANALYSIS_KEYS}


def _partial_concordance(buffer: str) -> tuple[str | None, dict[str, list[str]] | None]:
    """Best-effort extraction from an in-flight rapporteur JSON buffer.

    Uses ``jiter`` (the Rust JSON parser openai already ships) in
    ``trailing-strings`` partial mode: it tolerantly parses a truncated JSON
    document, surfacing the growing ``fused_answer`` string and each
    ``analysis`` array's completed elements as they arrive. This is UX-only —
    a parse failure here is swallowed and the tick skipped; the authoritative
    ``_extract_concordance`` on stream completion is the correctness guarantee.

    Returns ``(fused_answer_or_None, analysis_or_None)`` where ``analysis``,
    when present, always carries all five keys (unfinished ones default to
    ``[]``) so the SPA's ``content.rapporteur.analysis`` key set is stable.
    """
    try:
        parsed = jiter.from_json(buffer.encode("utf-8"), partial_mode="trailing-strings")
    except (ValueError, TypeError):
        return None, None
    if not isinstance(parsed, dict):
        return None, None

    fused = parsed.get("fused_answer")
    fused_answer = fused.strip() if isinstance(fused, str) and fused.strip() else None

    raw_analysis = parsed.get("analysis")
    analysis: dict[str, list[str]] | None = None
    if isinstance(raw_analysis, dict):
        surfaced = {
            key: [item for item in raw_analysis[key] if isinstance(item, str)]
            for key in _RAPPORTEUR_ANALYSIS_KEYS
            if isinstance(raw_analysis.get(key), list)
        }
        if any(v for v in surfaced.values()):
            # Pad to the full key set so the SPA never sees a partial shape —
            # only contents grow as more arrays arrive. Gating on a non-empty
            # array (not merely the ``analysis`` object opening) keeps the SPA
            # from rendering an all-empty "No notable divergence" concordance
            # for the tick before the first section element completes.
            analysis = {key: surfaced.get(key, []) for key in _RAPPORTEUR_ANALYSIS_KEYS}

    return fused_answer, analysis


async def _stream_rapporteur_synthesis(
    llm_service: Any,
    question: str,
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
    tenant_id: str | None,
    artifact_id: str,
    message_id: str,
    artifact_content: dict[str, Any],
    *,
    seating: PanelModelSeating,
) -> AsyncGenerator[dict[str, Any], None]:
    """Stream the moderator's Rapporteur concordance live into the artifact.

    The model emits one structured-JSON document (``fused_answer`` + the
    five-array ``analysis``). We stream it token-by-token and, on a throttled
    stride, best-effort parse the in-flight buffer so the fused answer grows
    into ``content.synthesis`` like the prose path and each ``analysis`` array
    fills in ``content.rapporteur.analysis`` as its elements arrive.

    SAFETY NET: incremental surfacing is UX-only. On stream completion the full
    buffer is authoritatively parsed via ``json.loads`` + ``_extract_concordance``;
    the final ``synthesis`` / ``rapporteur`` are set from THAT, so a flaky
    partial parse can never corrupt the result.

    A provider or parse error raises ``ToolError(RAPPORTEUR_FAILED)`` naming the
    moderator model; no other model is tried. Cancellation re-raises.

    Yields ``{"artifact_id", "artifact", ...}`` deltas on each throttled update
    and a final delta carrying ``"synthesis_text"`` (the fused answer).
    """
    prompt = build_rapporteur_prompt(question, cast, transcript)
    messages = [{"role": "user", "content": prompt}]
    moderator = seating.moderator

    buffer = ""
    last_surfaced_len = 0
    try:
        stream = await llm_service.create_chat_completion(
            messages=messages,
            model=moderator,
            stream=True,
            reasoning=seating.moderator_reasoning(_RAPPORTEUR_MAX_TOKENS),
            response_format=RAPPORTEUR_RESPONSE_FORMAT,
            max_tokens=_RAPPORTEUR_MAX_TOKENS,
            tenant_id=tenant_id,
            request_timeout=LLM_LONG_TOOL_REQUEST_TIMEOUT,
        )
        async for chunk in stream:
            try:
                delta = chunk.choices[0].delta
                piece = getattr(delta, "content", None)
            except (AttributeError, IndexError, KeyError):
                piece = None
            if not piece:
                continue
            buffer += piece
            if len(buffer) - last_surfaced_len < _SYNTHESIS_UPDATE_STRIDE:
                continue
            last_surfaced_len = len(buffer)
            fused_answer, analysis = _partial_concordance(buffer)
            # Don't surface ``rapporteur`` until there's something real to
            # show — otherwise the SPA flashes its all-empty "No notable
            # divergence" line mid-stream.
            if fused_answer is None and analysis is None:
                continue
            if fused_answer is not None:
                artifact_content["synthesis"] = fused_answer
            if analysis is not None:
                artifact_content["rapporteur"] = {"analysis": analysis}
            artifact = await _update_artifact(artifact_id, artifact_content, message_id)
            yield {
                "artifact_id": artifact_id,
                "artifact": artifact,
                "synthesis_chars": len(artifact_content.get("synthesis") or ""),
            }
        # Stream ran to completion — authoritatively parse the full buffer.
        fused_answer, analysis = _extract_concordance(json.loads(buffer))
    except (asyncio.CancelledError, OperationCancelled):
        raise
    except Exception as e:  # noqa: BLE001 — any provider/parse error fails the rapporteur, naming its model
        raise ToolError(
            f"Model Council rapporteur failed on model '{moderator}': {redact_text(str(e), max_chars=240)}",
            tool_name="model_council",
            details={"model": moderator},
            error_type="RAPPORTEUR_FAILED",
        ) from e

    # Authoritative final state — overwrite whatever the incremental ticks left.
    artifact_content["rapporteur"] = {"analysis": analysis}
    artifact_content["synthesis"] = fused_answer
    artifact = await _update_artifact(artifact_id, artifact_content, message_id)
    yield {
        "artifact_id": artifact_id,
        "artifact": artifact,
        "synthesis_text": fused_answer,
        "synthesis_chars": len(fused_answer),
    }


def _validate_vote_payload(payload: Any, ballot_type: str, options: list[str]) -> str | list[str]:
    """The ballot in ``payload``: one exact option, or for ``multi_choice`` a non-empty list of distinct options."""
    if not isinstance(payload, dict):
        raise ValueError("vote response must be a JSON object")
    vote = payload.get("vote")
    if ballot_type == "multi_choice":
        if not isinstance(vote, list) or not vote:
            raise ValueError("multi_choice vote must be a non-empty array")
        clean: list[str] = []
        for item in vote:
            if not isinstance(item, str) or item not in options:
                raise ValueError("vote contains an option outside the ballot")
            if item in clean:
                raise ValueError("vote contains duplicate options")
            clean.append(item)
        return clean

    if not isinstance(vote, str) or vote not in options:
        raise ValueError("vote must be one exact ballot option")
    return vote


async def _cast_vote(
    llm_service: Any,
    *,
    member: dict[str, str],
    question: str,
    ballot_type: str,
    options: list[str],
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
    tenant_id: str | None,
) -> dict[str, Any]:
    """The member's ballot, cast on its seated model with that model's background reasoning.

    A provider error or an answer outside the ballot is the member's abstention, carrying the
    error; no other model is tried. Cancellation re-raises.
    """
    model = member["model"]
    prompt = build_vote_prompt(
        question=question, ballot_type=ballot_type, options=options, cast=cast, transcript=transcript, member=member
    )
    try:
        response = await llm_service.create_chat_completion(
            messages=[{"role": "user", "content": prompt}],
            model=model,
            stream=False,
            reasoning=background_reasoning_for_model(model),
            response_format=build_vote_response_format(ballot_type, options),
            max_tokens=300,
            tenant_id=tenant_id,
            request_timeout=LLM_LONG_TOOL_REQUEST_TIMEOUT,
        )
        vote = _validate_vote_payload(json.loads(response.choices[0].message.content or ""), ballot_type, options)
    except (asyncio.CancelledError, OperationCancelled):
        raise
    except Exception as e:  # noqa: BLE001 — a provider or ballot-shape error is this member's abstention
        return {
            "speaker": member["name"],
            "model": model,
            "vote": None,
            "status": "abstained",
            "error": redact_text(str(e), max_chars=240),
        }
    return {"speaker": member["name"], "model": model, "vote": vote, "status": "cast"}


def _tally_votes(options: list[str], votes: list[dict[str, Any]]) -> dict[str, Any]:
    """Count the cast ballots per option; a ``multi_choice`` ballot counts once for each option it selects.

    ``winners`` are the options sharing the highest non-zero count, in ballot order.
    """
    counts = dict.fromkeys(options, 0)
    cast_ballots = 0
    for record in votes:
        if record["status"] != "cast":
            continue
        cast_ballots += 1
        vote = record["vote"]
        for option in vote if isinstance(vote, list) else [vote]:
            counts[option] += 1

    top_count = max(counts.values())
    winners = [option for option, count in counts.items() if count == top_count and count > 0]
    return {
        "total_ballots": len(votes),
        "cast_ballots": cast_ballots,
        "abstentions": len(votes) - cast_ballots,
        "options": [{"option": option, "votes": count} for option, count in counts.items()],
        "winners": winners,
        "tie": len(winners) > 1,
    }


def _format_vote_answer(tally: dict[str, Any]) -> str:
    winners = tally["winners"]
    counts_text = ", ".join(f"{item['option']}: {item['votes']}" for item in tally["options"])
    outcome = winners[0] if len(winners) == 1 else f"tie between {', '.join(winners)}"
    return f"Model Council vote result: {outcome}. Tally: {counts_text}"


async def _collect_votes(
    llm_service: Any,
    question: str,
    ballot_type: str,
    options: list[str],
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
    tenant_id: str | None,
    artifact_id: str,
    message_id: str,
    artifact_content: dict[str, Any],
) -> AsyncGenerator[Any, None]:
    """Cast every member's ballot and tally them into ``artifact.content.votes`` / ``tally``.

    Ballots run in parallel, ``_VOTE_CONCURRENCY`` at a time. Each one that lands is
    persisted with the running tally, and the updated artifact is yielded. ``votes``
    stays in seat order.
    """
    semaphore = asyncio.Semaphore(_VOTE_CONCURRENCY)

    async def _member_ballot(index: int, member: dict[str, str]) -> tuple[int, dict[str, Any]]:
        async with semaphore:
            ballot = await _cast_vote(
                llm_service,
                member=member,
                question=question,
                ballot_type=ballot_type,
                options=options,
                cast=cast,
                transcript=transcript,
                tenant_id=tenant_id,
            )
        return index, ballot

    tasks = [asyncio.ensure_future(_member_ballot(index, member)) for index, member in enumerate(cast)]
    ballots: dict[int, dict[str, Any]] = {}
    try:
        for coro in asyncio.as_completed(tasks):
            index, ballot = await coro
            ballots[index] = ballot
            artifact_content["votes"] = [ballots[seat] for seat in sorted(ballots)]
            artifact_content["tally"] = _tally_votes(options, artifact_content["votes"])
            yield await _update_artifact(artifact_id, artifact_content, message_id)
    finally:
        # Cancellation / GeneratorExit must not leak ballot calls still in flight.
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@tool(
    name="model_council",
    label="Convene the Model Council",
    description=(
        "Convene a council of diverse LLMs, each cast as a historical philosopher, "
        "mathematician, scientist, or polymath persona with its own model, POV, "
        "and read-only tool access. Pass models only when the user names the "
        "models to seat; otherwise the workspace default council models are "
        "seated. Use for judgment-heavy questions where a "
        "single perspective is insufficient — strategy, tradeoffs, ambiguous "
        "classifications, recommendations, contested calls. Do NOT use for "
        "factual lookups, simple arithmetic, or questions with a clear one-line "
        "answer.\n"
        "orchestration_mode — round_robin/directed for debate where members hear "
        "and build on each other; independent for unbiased parallel takes that "
        "avoid anchoring (a Delphi panel, no cross-talk). "
        "judgment_type — consolidated_recommendation (the Chair's single answer, "
        "default); court (majority_opinion, optionally plus concurring_opinion/"
        "dissenting_opinion) when surfacing dissent is the point; rapporteur — "
        "best paired with independent — for one fused answer plus a structured map "
        "of agreement and divergence (consensus, contradictions, blind spots); "
        "vote — with options — when the output should be a tallied vote on fixed "
        "options (true/false calls, single- or multi-choice decisions, "
        "classifications, referenda) instead of an essay."
    ),
    tags=["reasoning", "multi-llm", "debate", "deliberation", "vote"],
    group="Reasoning",
    icon="chats",
    timeout=900,
    required_artifacts=(_ARTIFACT_TYPE,),
)
async def model_council(
    question: PanelQuestion,
    models: PanelModels | None = None,
    council_size: PanelSize | None = None,
    rounds: RoundCount = 3,
    deliberation_style: DeliberationStyle = "balanced",
    judgment_type: JudgmentTypeSelection = ("consolidated_recommendation",),
    options: list[str] | None = None,
    ballot_type: BallotType | None = None,
    orchestration_mode: OrchestrationMode = "round_robin",
    max_turns: MaxTurns = 12,
    *,
    runtime: ToolRuntimeContext,
) -> AsyncGenerator[dict[str, Any] | ArtifactProgress, None]:
    """
    Convene the Model Council to deliberate on a question.

    Args:
        question: The question or decision to deliberate. Phrase it the way you
            want the Council to consider it — they see this verbatim.
        models: The model id of each council member, in seat order: 2-5 distinct models enabled in the
            workspace (list_models(kind="chat") lists them), each seated exactly once. Omit to seat the
            workspace default council models.
        council_size: How many council members to convene, 2-5. With models, omit it (it is len(models));
            a different value is refused. Without models, it seats the first council_size workspace default
            council models; omit both to seat the whole default list.
        rounds: How many debate rounds. Must be between 1 and 4. Default 3. Each
            round, each council member speaks once, in order. The final round nudges
            them toward convergence. Used only when orchestration_mode is 'round_robin';
            'directed' and 'independent' ignore it.
        deliberation_style: Council-level debate posture. The casting model uses
            it as the center of gravity while assigning each speaker an explicit
            deliberation_style from the same enum.
        judgment_type: One or more final answer sections. Use
            ["consolidated_recommendation"] for the standard chair synthesis.
            For court-style judgments, include "majority_opinion" and optionally
            add "concurring_opinion" and/or "dissenting_opinion". Use
            ["rapporteur"] for a structured concordance (a JSON map of where the
            members agree and diverge plus one fused recommendation) instead of
            prose; "rapporteur" must be used alone and pairs naturally with the
            "independent" orchestration mode. Use ["vote"], alone and with
            options, to end the deliberation with each member voting on those
            options and a tally instead of prose.
        options: The 2-8 exact option strings the council votes on. Required when
            judgment_type is ["vote"]; refused otherwise. A true/false question is
            options ["True", "False"].
        ballot_type: How each member votes, only with judgment_type ["vote"]:
            "single_choice" (the default when omitted) for exactly one option, or
            "multi_choice" for every option the member approves. Refused otherwise.
        orchestration_mode: Speaker scheduling mode. "round_robin" preserves the
            fixed rounds behavior. "directed" uses a hidden Director to choose
            only who speaks next and when to convene the panel for synthesis or
            voting. "independent" has each council member analyze the question
            alone, in parallel, with no visibility into the others — a single
            pass — and then synthesis reconciles their separate answers (or, for
            a vote, each member votes having read them).
        max_turns: Maximum speaker turns before synthesis or voting. Used only when
            orchestration_mode is 'directed'; 'round_robin' and 'independent' ignore it.

    Returns:
        The Chair's synthesis, or for a vote the result with its ``votes`` and ``tally``, plus
        ``artifact_ids`` containing the full persisted transcript.
    """
    question = _require_panel_question(question, tool_name="model_council")
    rounds = _require_panel_int_bound(
        rounds,
        field_name="rounds",
        lo=_ROUNDS_MIN,
        hi=_ROUNDS_MAX,
        tool_name="model_council",
    )
    max_turns = _require_panel_int_bound(
        max_turns,
        field_name="max_turns",
        lo=_MAX_TURNS_MIN,
        hi=_MAX_TURNS_MAX,
        tool_name="model_council",
    )
    _require_panel_deliberation_style(
        deliberation_style, deliberation_styles=tuple(DELIBERATION_STYLES), tool_name="model_council"
    )
    selected_judgment_type = _require_judgment_type(judgment_type)
    ballot = _require_ballot(selected_judgment_type, options, ballot_type)
    if orchestration_mode not in ORCHESTRATION_MODES:
        raise ToolError(
            f"orchestration_mode must be one of: {', '.join(ORCHESTRATION_MODES)}.",
            tool_name="model_council",
            error_type="INVALID_ORCHESTRATION_MODE",
        )

    conversation_id = runtime.conversation.conversation_id
    message_id = runtime.conversation.message_id
    parent_call_id = runtime.execution.call_id
    tenant_id = runtime.identity.tenant_id
    cancellation_token = runtime.cancellation_token
    memory_enabled = runtime.memory_enabled

    if not conversation_id or not message_id:
        raise ValueError("model_council requires conversation_id and message_id to persist the artifact")

    # Resolved before the artifact row exists: a refused model leaves nothing behind.
    seating = await resolve_panel_models(models, council_size, tool_name="model_council", panel_label="Model Council")
    llm_service = ServiceRegistry.get("llm_service")

    # --- 0. Create the artifact before streaming durable updates -------------
    # Keep a local mirror of content to avoid round-tripping through the DB for
    # every update; we write to ArtifactService and reflect the same data
    # in-memory here so subsequent updates can build on it.
    content: dict[str, Any] = _initial_content(
        question,
        rounds,
        max_turns,
        orchestration_mode,
        deliberation_style,
        selected_judgment_type,
        ballot,
    )
    artifact = await _create_initial_artifact(conversation_id, message_id, dict(content))
    artifact_id = artifact.id
    try:
        yield _model_council_result_delta(
            artifact_id,
            content,
            artifact=artifact,
            state={"stream_status": "in_progress"},
            conversation_id=conversation_id,
        )
        yield _model_council_progress(
            artifact_id,
            "casting",
            status_label=content["status_label"],
        )

        # --- 1-2. Cast + run the deliberation -------------------------------
        async for update in run_panel_deliberation(
            llm_service=llm_service,
            # A vote is deliberated with its ballot in view, so members argue toward the listed options.
            question=question if ballot is None else render_ballot_question(question, *ballot),
            seating=seating,
            deliberation_style=deliberation_style,
            rounds=rounds,
            max_turns=max_turns,
            orchestration_mode=orchestration_mode,
            content=content,
            artifact_id=artifact_id,
            message_id=message_id,
            conversation_id=conversation_id,
            parent_call_id=parent_call_id,
            root_call_id=runtime.execution.root_call_id,
            tenant_id=tenant_id,
            cancellation_token=cancellation_token,
            memory_enabled=memory_enabled,
            convene_destination="synthesis" if ballot is None else "voting",
        ):
            yield update

        cast = content["cast"]
        # --- 3a. All-failed short-circuit -----------------------------------
        # If every member failed (no active turns), do NOT invoke any synthesizer
        # or collect any ballot. Synthesizing or voting over an empty room would
        # fabricate an outcome no deliberation produced. Surface an honest
        # degraded result instead.
        if not _active_turns(content["turns"]):
            content["degraded"] = True
            content["rapporteur"] = None
            content["synthesis"] = COUNCIL_DEGRADED_SYNTHESIS
            content["phase"] = "complete"
            content["status_label"] = COUNCIL_DEGRADED_STATUS
            answer = COUNCIL_DEGRADED_SYNTHESIS
            artifact = await _mark_complete(artifact_id, content, message_id)
            yield _model_council_result_delta(
                artifact_id,
                content,
                artifact=artifact,
                state={"stream_status": "complete"},
                conversation_id=conversation_id,
            )
            yield _model_council_progress(
                artifact_id,
                "complete",
                status_label=content["status_label"],
            )
            yield {
                "type": "model_council_result",
                "artifact_ids": [artifact_id],
                "answer": answer,
                "degraded": True,
                "cast": [member["name"] for member in cast],
                "deliberation_style": deliberation_style,
                "judgment_type": selected_judgment_type,
                "orchestration_mode": orchestration_mode,
                "max_turns": max_turns,
                "rounds_run": _rounds_run(content["turns"]),
                "turns_run": _completed_turn_count(content["turns"]),
                "turns_failed": _failed_turn_count(content["turns"]),
            }
            return

        # --- 3. Vote or synthesis -------------------------------------------
        is_rapporteur = _is_rapporteur_judgment(selected_judgment_type)
        if ballot is not None:
            final_phase, content["status_label"], complete_status = "voting", VOTING_STATUS, VOTE_COMPLETE_STATUS
        elif is_rapporteur:
            final_phase, content["status_label"], complete_status = (
                "synthesizing",
                RAPPORTEUR_SYNTHESIS_STATUS,
                RAPPORTEUR_COMPLETE_STATUS,
            )
        elif _is_court_judgment(selected_judgment_type):
            final_phase, content["status_label"], complete_status = (
                "synthesizing",
                COURT_SYNTHESIS_STATUS,
                COURT_COMPLETE_STATUS,
            )
        else:
            final_phase, content["status_label"], complete_status = "synthesizing", SYNTHESIS_STATUS, COMPLETE_STATUS
        content["phase"] = final_phase
        artifact = await _update_artifact(artifact_id, content, message_id)
        yield _model_council_result_delta(
            artifact_id,
            content,
            artifact=artifact,
            state={"stream_status": "executing"},
            conversation_id=conversation_id,
        )
        yield _model_council_progress(
            artifact_id,
            final_phase,
            status_label=content["status_label"],
        )

        answer = ""
        if ballot is not None:
            selected_ballot_type, ballot_options = ballot
            async for artifact in _collect_votes(
                llm_service=llm_service,
                question=question,
                ballot_type=selected_ballot_type,
                options=ballot_options,
                cast=cast,
                transcript=_finalized_transcript(_active_turns(content["turns"])),
                tenant_id=tenant_id,
                artifact_id=artifact_id,
                message_id=message_id,
                artifact_content=content,
            ):
                yield _model_council_result_delta(
                    artifact_id,
                    content,
                    artifact=artifact,
                    state={"stream_status": "executing"},
                    conversation_id=conversation_id,
                )
                yield _model_council_progress(
                    artifact_id,
                    "vote_cast",
                    status_label=content["status_label"],
                )
            if content["tally"]["cast_ballots"] == 0:
                raise ToolError(
                    "Model Council voting failed: no member cast a valid vote.",
                    tool_name="model_council",
                    error_type="VOTING_EXHAUSTED",
                )
            answer = _format_vote_answer(content["tally"])
        elif is_rapporteur:
            async for update in _stream_rapporteur_synthesis(
                llm_service=llm_service,
                question=question,
                cast=cast,
                transcript=_finalized_transcript(_active_turns(content["turns"])),
                tenant_id=tenant_id,
                artifact_id=artifact_id,
                message_id=message_id,
                artifact_content=content,
                seating=seating,
            ):
                if "synthesis_text" in update:
                    answer = update["synthesis_text"]
                yield _model_council_result_delta(
                    artifact_id,
                    content,
                    artifact=update.get("artifact"),
                    state={"stream_status": "executing"},
                    conversation_id=conversation_id,
                )
                yield _model_council_progress(
                    artifact_id,
                    "synthesizing",
                    status_label=content["status_label"],
                )
        else:
            async for update in _stream_synthesis(
                llm_service=llm_service,
                question=question,
                cast=cast,
                transcript=_finalized_transcript(_active_turns(content["turns"])),
                judgment_type=selected_judgment_type,
                tenant_id=tenant_id,
                artifact_id=artifact_id,
                message_id=message_id,
                artifact_content=content,
                seating=seating,
            ):
                if "synthesis_text" in update:
                    answer = update["synthesis_text"]
                yield _model_council_result_delta(
                    artifact_id,
                    content,
                    artifact=update.get("artifact"),
                    state={"stream_status": "executing"},
                    conversation_id=conversation_id,
                )
                yield _model_council_progress(
                    artifact_id,
                    "synthesizing",
                    status_label=content["status_label"],
                )

        # --- 4. Mark complete -----------------------------------------------
        content["phase"] = "complete"
        content["status_label"] = complete_status
        # A vote's outcome sentence is ``answer``; ``synthesis`` holds only moderator-written prose.
        content["synthesis" if ballot is None else "answer"] = answer
        artifact = await _mark_complete(artifact_id, content, message_id)
        yield _model_council_result_delta(
            artifact_id,
            content,
            artifact=artifact,
            state={"stream_status": "complete"},
            conversation_id=conversation_id,
        )
        yield _model_council_progress(
            artifact_id,
            "complete",
            status_label=content["status_label"],
        )

    except (asyncio.CancelledError, OperationCancelled):
        # Real cancellation (not aclose): persist and emit the terminal state,
        # then re-raise to propagate cancellation.
        await _mark_cancelled(artifact_id, message_id, content)
        yield _model_council_progress(
            artifact_id,
            "cancelled",
            status_label=COUNCIL_CANCELLED_STATUS,
        )
        raise
    except GeneratorExit:
        # ``aclose()`` is in progress, so persist cancellation without yielding.
        await _mark_cancelled(artifact_id, message_id, content)
        raise
    except Exception as e:  # noqa: BLE001 — top-level tool handler, surface cleanly
        safe_error = redact_text(e.message if isinstance(e, ToolError) else str(e))
        logger.error(
            "Model Council failed",
            event="model_council.failed",
            data={"error": safe_error, "artifact_id": artifact_id},
            exc_info=True,
        )
        artifact = await _mark_error(artifact_id, message_id, safe_error, content)
        yield _model_council_result_delta(
            artifact_id,
            content,
            artifact=artifact,
            state={"stream_status": "error"},
            conversation_id=conversation_id,
        )
        yield _model_council_progress(
            artifact_id,
            "error",
            status_label=COUNCIL_ERROR_STATUS,
        )
        # Preserve the partial transcript ID so the receiving agent can decide
        # whether it belongs in the response.
        yield {
            "type": "model_council_partial",
            "status": "partial",
            "degraded": True,
            "artifact_ids": [artifact_id],
            "error": safe_error,
            "answer": (
                "The Model Council could not complete its deliberation. "
                f"Partial transcript is available in the artifact. Error: {safe_error}"
            ),
        }
        return

    # --- 5. Tool result for the receiving agent ------------------------------
    result = {
        "type": "model_council_result",
        "artifact_ids": [artifact_id],
        "answer": answer,
        "degraded": False,
        "cast": [member["name"] for member in cast],
        "deliberation_style": deliberation_style,
        "judgment_type": selected_judgment_type,
        "orchestration_mode": orchestration_mode,
        "max_turns": max_turns,
        "rounds_run": _rounds_run(content["turns"]),
        "turns_run": _completed_turn_count(content["turns"]),
        "turns_failed": _failed_turn_count(content["turns"]),
    }
    if ballot is not None:
        result.update(
            ballot_type=content["ballot_type"],
            options=content["options"],
            votes=content["votes"],
            tally=content["tally"],
        )
    yield result
