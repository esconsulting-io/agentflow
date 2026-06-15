"""
Model Council — a bounded multi-LLM debate tool.

Convenes N council members (each a fresh ``ModelCouncilAgent`` sub-agent instance with its
own persona + model) to deliberate on a user question, then synthesizes their
transcript into a single well-reasoned answer. Produces a ``model_council``
artifact that streams into the right-side canvas panel.

Shape of a single invocation:
  1. Create artifact (state=in_progress) with initial content skeleton
  2. Cast the council — one Sonnet-class LLM call returns strict JSON
     {"cast": [{"name", "pov", "deliberation_style", "model"}, ...]}
  3. Run debate turns:
       - round_robin: each cast member speaks once per requested round.
       - directed: a hidden Director returns {"next_speaker", "convene_panel"} until
         the panel is convened or max_turns is reached.
  4. Stream synthesis from an Opus-class LLM into artifact.content.synthesis
  5. Mark artifact complete; return {artifact_id, answer} to the main agent

The tool updates the rich artifact for the canvas panel and yields compact
``artifact_progress`` / ``artifact_result_delta`` deltas so the panel can
render live without polling the artifact endpoint for every transition.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import contextlib
import json
import math
import random
from typing import Annotated, Any, Literal, get_args

from pydantic import Field

from agents.model_council_agent import ModelCouncilAgent
from config.settings import LLM_LONG_TOOL_REQUEST_TIMEOUT
from framework import tool
from framework.cancellation import OperationCancelled
from framework.exceptions import ToolError
from framework.llm.model_registry import get_model_provider
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import EventType
from framework.security.redaction import redact_text
from framework.services.artifact_service import ArtifactService
from framework.services.service_registry import ServiceRegistry
from framework.tools.progress import ArtifactProgress
from tools.internal._model_council_personas import (
    CAST_ASSEMBLED_TEMPLATE,
    CASTING_MODELS,
    CASTING_STATUS,
    COMPLETE_STATUS,
    COUNCIL_ABSENT_LINES,
    COUNCIL_MEMBER_SPEAKING_TEMPLATE,
    COUNCIL_ROSTER,
    COURT_COMPLETE_STATUS,
    COURT_JUDGMENT_TYPES,
    COURT_SYNTHESIS_STATUS,
    DELIBERATION_STYLE_GUIDANCE,
    DELIBERATION_STYLES,
    INDEPENDENT_ANALYSIS_STATUS,
    INDEPENDENT_MEMBER_DONE_TEMPLATE,
    JUDGMENT_TYPES,
    MODEL_POOL,
    POV_EXAMPLES,
    RAPPORTEUR_COMPLETE_STATUS,
    RAPPORTEUR_SYNTHESIS_STATUS,
    ROUND_FINAL_STATUS,
    ROUND_MIDDLE_STATUS,
    ROUND_OPENING_STATUS,
    SYNTHESIS_STATUS,
    SYNTHESIZER_MODELS,
)
from tools.internal._model_council_prompts import (
    CASTING_RESPONSE_FORMAT,
    DIRECTOR_RESPONSE_FORMAT,
    RAPPORTEUR_RESPONSE_FORMAT,
    build_casting_prompt,
    build_debater_user_prompt,
    build_director_prompt,
    build_independent_user_prompt,
    build_rapporteur_prompt,
    build_synthesis_prompt,
)
from tools.internal._model_panel_artifacts import (
    mark_model_panel_complete,
    model_panel_progress,
    model_panel_result_delta,
    update_model_panel_artifact,
)

logger = get_logger()

_ARTIFACT_TYPE = "model_council"

# Bounds — protect against runaway LLM costs from over-eager parameters.
_COUNCIL_SIZE_MIN, _COUNCIL_SIZE_MAX = 2, 5
_ROUNDS_MIN, _ROUNDS_MAX = 1, 4
_MAX_TURNS_MIN, _MAX_TURNS_MAX = 1, 20

CouncilSize = Annotated[
    int,
    Field(ge=_COUNCIL_SIZE_MIN, le=_COUNCIL_SIZE_MAX, description="Number of council members to convene."),
]
RoundCount = Annotated[
    int,
    Field(ge=_ROUNDS_MIN, le=_ROUNDS_MAX, description="Number of debate rounds to run."),
]
MaxTurns = Annotated[
    int,
    Field(
        ge=_MAX_TURNS_MIN,
        le=_MAX_TURNS_MAX,
        description="Maximum directed-orchestration speaker turns before the panel must move to synthesis.",
    ),
]
OrchestrationMode = Annotated[
    Literal["round_robin", "directed", "independent"],
    Field(
        description=(
            "Speaker scheduling mode. round_robin hears every council member for each requested round. directed uses "
            "a hidden Director to choose the next speaker and optionally convene the panel early. independent has each "
            "member analyze the question alone in parallel — no cross-talk, single pass — before synthesis reconciles "
            "their separate answers. As each mode ignores the others' knobs, independent ignores both rounds and "
            "max_turns: it is always a single pass, one turn per member."
        )
    ),
]
# Single source of truth for the allowed orchestration modes — derived from the
# OrchestrationMode Literal so the runtime validation check can't drift from the
# annotated type. (Annotated[Literal[...], Field] → unwrap Annotated, then Literal.)
ORCHESTRATION_MODES: tuple[str, ...] = get_args(get_args(OrchestrationMode)[0])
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
]
JudgmentTypeSelection = Annotated[
    tuple[JudgmentType, ...],
    Field(
        min_length=1,
        max_length=4,
        description=(
            "One or more final answer sections. Use ['consolidated_recommendation'] for the standard chair "
            "recommendation. For court-style judgments, use ['majority_opinion'] and optionally add "
            "'concurring_opinion' and/or 'dissenting_opinion'. Use ['rapporteur'] for a structured "
            "concordance (JSON: agreement/divergence map plus one fused recommendation) instead of prose; "
            "'rapporteur' must be used alone."
        ),
    ),
]

# Update the artifact (and therefore trigger a frontend refetch) at most
# every N characters of streamed synthesis. Prevents DB thrashing on fast
# streams; the user still sees near-real-time updates.
_SYNTHESIS_UPDATE_STRIDE = 80


def _require_question(question: str) -> str:
    if not isinstance(question, str) or not question.strip():
        raise ToolError("question is required.", tool_name="model_council")
    return question.strip()


def _require_int_bound(value: int, *, field_name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"{field_name} must be an integer.", tool_name="model_council")
    if value < lo or value > hi:
        raise ToolError(f"{field_name} must be between {lo} and {hi}.", tool_name="model_council")
    return value


def _require_deliberation_style(value: str) -> str:
    if not isinstance(value, str) or value not in DELIBERATION_STYLES:
        allowed = ", ".join(DELIBERATION_STYLES)
        raise ToolError(
            f"deliberation_style must be one of: {allowed}.",
            tool_name="model_council",
            error_type="INVALID_DELIBERATION_STYLE",
        )
    return value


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

    if "rapporteur" in selected and len(selected) > 1:
        raise ToolError(
            "judgment_type 'rapporteur' must be used alone; it cannot be combined with other sections.",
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


def _round_status(round_num: int, total_rounds: int) -> str:
    """Pick the artifact panel-header status for ``round_num`` of ``total_rounds``."""
    if round_num == total_rounds:
        return ROUND_FINAL_STATUS
    if round_num == 1:
        return ROUND_OPENING_STATUS
    return ROUND_MIDDLE_STATUS


def _finalized_transcript(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strip the UI-only ``streaming`` flag before passing turns to an LLM."""
    return [{k: v for k, v in t.items() if k != "streaming"} for t in turns]


def _completed_turn_count(turns: list[dict[str, Any]]) -> int:
    return sum(1 for turn in turns if turn.get("argument"))


def _rounds_run(turns: list[dict[str, Any]]) -> int:
    round_numbers = [turn.get("round") for turn in turns]
    return max((round_num for round_num in round_numbers if isinstance(round_num, int)), default=0)


def _model_council_progress(artifact_id: str, phase: str, **extra: Any) -> ArtifactProgress:
    # ``status_label`` drives the artifact panel header; ``status`` is the
    # canonical field the inline chat loading message reads. Carry the same
    # copy in both so an ``ArtifactProgress`` delta never clears the user-visible
    # loading line just because ``status`` was missing.
    return model_panel_progress(_ARTIFACT_TYPE, artifact_id, phase, **extra)


def _model_council_result_delta(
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
    rounds: int,
    max_turns: int,
    orchestration_mode: str,
    deliberation_style: str,
    judgment_type: list[str],
) -> Any:
    return await ArtifactService.create_artifact(
        conversation_id=conversation_id,
        artifact_type=_ARTIFACT_TYPE,
        content={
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
        },
        created_by_part_id=message_id,
        state={"stream_status": "in_progress"},
    )


async def _update_artifact(artifact_id: str, content: dict[str, Any], message_id: str) -> Any:
    return await update_model_panel_artifact(
        artifact_id,
        content,
        message_id,
        event_prefix="model_council",
        artifact_label="model_council",
    )


async def _mark_complete(artifact_id: str, content: dict[str, Any], message_id: str) -> Any:
    return await mark_model_panel_complete(
        artifact_id,
        content,
        message_id,
        event_prefix="model_council",
        artifact_label="model_council",
    )


async def _mark_error(artifact_id: str, message_id: str, error: str, content: dict[str, Any]) -> Any:
    content["phase"] = "error"
    content["status_label"] = f"The Council drops its chalk: {error[:120]}"
    artifact = await _update_artifact(artifact_id, content, message_id)
    with contextlib.suppress(ValueError, TypeError, RuntimeError):
        state_artifact = await ArtifactService.update_artifact_state(
            artifact_id=artifact_id,
            state={"stream_status": "error"},
        )
        return state_artifact or artifact
    return artifact


async def _mark_cancelled(artifact_id: str, message_id: str, content: dict[str, Any]) -> Any:
    content["phase"] = "cancelled"
    content["status_label"] = "Cancelled"
    artifact = await _update_artifact(artifact_id, content, message_id)
    with contextlib.suppress(ValueError, TypeError, RuntimeError):
        state_artifact = await ArtifactService.update_artifact_state(
            artifact_id=artifact_id,
            state={"stream_status": "cancelled"},
        )
        return state_artifact or artifact
    return artifact


async def _cast_council(
    llm_service: Any,
    question: str,
    council_size: int,
    deliberation_style: str,
    tenant_id: str | None,
    *,
    tool_name: str = "model_council",
    event_prefix: str = "model_council",
) -> list[dict[str, str]]:
    """One LLM call returning strict JSON. Cascades through CASTING_MODELS on
    failure (billing, rate limit, provider outage).

    Raises ``ToolError`` when no casting model produces any usable council member —
    silently fabricating a full cast from the roster hides systemic outages and
    produces a debate where no member's POV came from the LLM. Partial casts
    (LLM returned at least one valid council member but fewer than ``council_size``) are
    still backfilled from the roster — that's a recoverable shape mismatch,
    not a total failure.
    """
    prompt = build_casting_prompt(question, council_size, deliberation_style)
    messages = [{"role": "user", "content": prompt}]

    cast: list[dict[str, str]] = []
    last_error: Exception | None = None
    for model in CASTING_MODELS:
        try:
            response = await llm_service.create_chat_completion(
                messages=messages,
                model=model,
                temperature=0.7,
                stream=False,
                response_format=CASTING_RESPONSE_FORMAT,
                max_tokens=1200,
                tenant_id=tenant_id,
                model_use_case="tool",
                request_timeout=LLM_LONG_TOOL_REQUEST_TIMEOUT,
            )
            content = response.choices[0].message.content or ""
            payload = json.loads(content)
            cast = payload.get("cast") or []
            if cast:
                break
        except (asyncio.CancelledError, OperationCancelled):
            raise
        except Exception as e:  # noqa: BLE001 — any provider error is a fallover trigger
            last_error = e
            logger.warning(
                "Model Council casting attempt failed; trying next model",
                event=f"{event_prefix}.casting_retry",
                data={"model": model, "error": redact_text(str(e), max_chars=240)},
            )
            continue

    # Validate the strict JSON cast against the known roster/model pool.
    roster_set = set(COUNCIL_ROSTER)
    pool_set = set(MODEL_POOL)
    style_set = set(DELIBERATION_STYLES)
    clean: list[dict[str, str]] = []
    used_names: set[str] = set()
    for entry in cast:
        if not isinstance(entry, dict):
            continue
        name = entry.get("name")
        pov = entry.get("pov")
        member_style = entry.get("deliberation_style")
        model = entry.get("model")
        if (
            not isinstance(name, str)
            or not isinstance(pov, str)
            or not isinstance(member_style, str)
            or not isinstance(model, str)
        ):
            continue
        if name not in roster_set or name in used_names:
            continue
        if member_style not in style_set:
            continue
        if model not in pool_set:
            continue
        pov = pov.strip()
        if not pov:
            continue
        clean.append({"name": name, "pov": pov, "deliberation_style": member_style, "model": model})
        used_names.add(name)
        if len(clean) == council_size:
            break

    if not clean:
        # Every casting model either errored or returned a cast with no usable
        # council member (empty, all unknown names, all invalid models). Raise
        # instead of
        # silently fabricating a full cast — backfill belongs to partial
        # results, not to systemic outages or universally broken outputs.
        raise ToolError(
            "Model Council casting failed: no casting model produced a usable council member.",
            tool_name=tool_name,
            details={"last_error": redact_text(str(last_error), max_chars=240)} if last_error else None,
            error_type="CASTING_EXHAUSTED",
        )

    if len(clean) < council_size:
        # Partial cast — the LLM returned fewer valid council members than we asked for
        # (e.g. picked an unknown name, repeated one, dropped a model id).
        # Backfill from roster/pool deterministically so the council always
        # convenes at the requested size, cycling through POV_EXAMPLES and
        # MODEL_POOL by index.
        remaining_names = [n for n in COUNCIL_ROSTER if n not in used_names]
        for i, name in enumerate(remaining_names):
            if len(clean) >= council_size:
                break
            backfill_style = (
                DELIBERATION_STYLES[i % len(DELIBERATION_STYLES)]
                if deliberation_style == "balanced"
                else deliberation_style
            )
            clean.append(
                {
                    "name": name,
                    "pov": POV_EXAMPLES[i % len(POV_EXAMPLES)],
                    "deliberation_style": backfill_style,
                    "model": MODEL_POOL[i % len(MODEL_POOL)],
                }
            )

    return clean


async def _direct_next_speaker(
    llm_service: Any,
    question: str,
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
    max_turns: int,
    tenant_id: str | None,
    *,
    convene_destination: str = "synthesis",
    tool_name: str = "model_council",
    event_prefix: str = "model_council",
) -> dict[str, Any]:
    """Ask the hidden Director whether to hear another speaker.

    The Director is intentionally narrow: it returns only ``next_speaker`` and
    ``convene_panel``. No hidden instructions or rationales are passed to
    council members.
    """
    prompt = build_director_prompt(question, cast, transcript, max_turns, convene_destination=convene_destination)
    messages = [{"role": "user", "content": prompt}]
    cast_by_name = {member["name"]: member for member in cast}
    last_error: Exception | None = None

    for model in CASTING_MODELS:
        try:
            response = await llm_service.create_chat_completion(
                messages=messages,
                model=model,
                temperature=0.2,
                stream=False,
                response_format=DIRECTOR_RESPONSE_FORMAT,
                max_tokens=300,
                tenant_id=tenant_id,
                model_use_case="tool",
                request_timeout=LLM_LONG_TOOL_REQUEST_TIMEOUT,
            )
            content = response.choices[0].message.content or ""
            payload = json.loads(content)
            next_speaker = payload.get("next_speaker")
            convene_panel = payload.get("convene_panel")
            if not isinstance(next_speaker, str) or next_speaker not in cast_by_name:
                raise ValueError("director returned a next_speaker outside the cast")
            if not isinstance(convene_panel, bool):
                raise ValueError("director returned a non-boolean convene_panel")
            if convene_panel and not transcript:
                raise ValueError("director cannot convene before any council member has spoken")
            return {"next_speaker": next_speaker, "convene_panel": convene_panel}
        except (asyncio.CancelledError, OperationCancelled):
            raise
        except Exception as e:  # noqa: BLE001 — any provider/shape error is a fallover trigger
            last_error = e
            logger.warning(
                "Model Council director attempt failed; trying next model",
                event=f"{event_prefix}.director_retry",
                data={"model": model, "error": redact_text(str(e), max_chars=240)},
            )
            continue

    raise ToolError(
        "Model Council director failed: no scheduler model returned a usable next speaker decision.",
        tool_name=tool_name,
        details={"last_error": redact_text(str(last_error), max_chars=240)} if last_error else None,
        error_type="DIRECTOR_EXHAUSTED",
    )


def _extract_member_text_from_end_event(end_event: Any) -> str:
    """Pull the council member's contribution out of the sub-agent's END event content."""
    content = getattr(end_event, "content", None)
    if not isinstance(content, dict):
        return ""
    result = content.get("result")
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


def _provider_of(model_id: str) -> str:
    """Return the application-level provider for a registry model id."""
    return get_model_provider(model_id, default="") or ""


def _build_member_fallback_chain(primary_model: str) -> list[str]:
    """Return ``[primary, alt1, alt2]`` with fallbacks drawn from ``MODEL_POOL``.

    Fallbacks prefer a *different* provider than the primary so a provider-wide
    outage (billing, rate limit, 5xx storm) doesn't defeat the entire chain.
    Falls back to same-provider models only when no cross-provider candidate
    remains in the pool.
    """
    chain: list[str] = [primary_model]
    primary_provider = _provider_of(primary_model)

    # First alternative: different provider
    for candidate in MODEL_POOL:
        if candidate in chain:
            continue
        if _provider_of(candidate) != primary_provider:
            chain.append(candidate)
            break

    # Second alternative: any remaining model (prefer cross-provider again)
    for candidate in MODEL_POOL:
        if candidate in chain:
            continue
        if _provider_of(candidate) != primary_provider:
            chain.append(candidate)
            break
    if len(chain) < 3:
        # No second cross-provider candidate; accept a same-provider fallback.
        for candidate in MODEL_POOL:
            if candidate not in chain:
                chain.append(candidate)
                break

    return chain


async def _run_member_turn_with_model(
    model: str,
    message: str,
    conversation_id: str | None,
    message_id: str | None,
    parent_call_id: str | None,
    cancellation_token: asyncio.Event | None,
) -> tuple[str, Exception | None]:
    """One attempt at a council member turn with a specific model.

    Returns ``(text, error)``. ``text`` is non-empty on success, empty on failure.
    ``error`` is set when the attempt failed (either via exception during
    iteration or via an ``EventType.ERROR`` event surfaced by the sub-agent).

    ``cancellation_token`` is the parent's token (from the framework kwargs the
    tool runner injects). Forwarding it into ``execute_as_tool`` ensures a root
    ``cancel_call`` propagates into each council member sub-agent's ``_do`` loop instead
    of letting the debate run to completion on a cancelled session.
    """
    debater = ModelCouncilAgent()
    debater._ensure_initialized()

    accumulated_text = ""
    final_end_event = None
    error_event = None
    try:
        async for event in debater.execute_as_tool(
            message=message,
            conversation_id=conversation_id,
            model=model,
            temperature=0.7,
            blocking=True,
            parent_call_id=parent_call_id,
            message_id=message_id,
            conversation_history=[],  # stateless; transcript is embedded in the message
            verbose=False,
            cancellation_token=cancellation_token,
        ):
            if event.type == EventType.DELTA and isinstance(event.content, str):
                if event.parent_call_id is None or event.parent_call_id == parent_call_id:
                    accumulated_text += event.content
            elif event.type == EventType.END:
                final_end_event = event
            elif event.type == EventType.ERROR:
                error_event = event
    except (asyncio.CancelledError, OperationCancelled):
        raise
    except Exception as e:  # noqa: BLE001 — any provider/infra failure triggers fallback
        return "", e

    if error_event is not None:
        return "", RuntimeError(_extract_error_message(error_event))

    text = _extract_member_text_from_end_event(final_end_event) if final_end_event else ""
    if not text and accumulated_text:
        text = accumulated_text.strip()
    return text, None


def _persona_prefix(member: dict[str, str]) -> str:
    """The per-member persona header prepended to every council member message.

    Carries the member's distinct voice even though ModelCouncilAgent's base
    role is shared across all invocations.
    """
    style_guidance = DELIBERATION_STYLE_GUIDANCE[member["deliberation_style"]]
    return (
        f"YOU ARE {member['name']}.\n"
        f"YOUR DELIBERATION STYLE: {member['deliberation_style']}.\n"
        f"STYLE BEHAVIOR: {style_guidance}.\n"
        f"YOUR ASSIGNED PERSONALITY / POV: {member['pov']}\n\n"
    )


async def _invoke_member(
    member: dict[str, str],
    base_message: str,
    conversation_id: str | None,
    message_id: str | None,
    parent_call_id: str | None,
    cancellation_token: asyncio.Event | None,
) -> str:
    """Prepend the persona to ``base_message`` and run the model fallback chain.

    Shared by the debate (``_run_member_turn``) and independent
    (``_run_independent_member_turn``) callers so the persona-prepend and
    fallback-chain logic live in exactly one place. Returns the council member's
    contribution text, or a whimsical absent-line placeholder when every model
    in the chain fails.
    """
    message = f"{_persona_prefix(member)}{base_message}"

    chain = _build_member_fallback_chain(member["model"])
    last_error: Exception | None = None
    for attempt_model in chain:
        text, error = await _run_member_turn_with_model(
            model=attempt_model,
            message=message,
            conversation_id=conversation_id,
            message_id=message_id,
            parent_call_id=parent_call_id,
            cancellation_token=cancellation_token,
        )
        if text:
            if attempt_model != member["model"]:
                logger.info(
                    "council member turn succeeded with fallback model",
                    event="model_council.debater_fallback_success",
                    data={
                        "member": member["name"],
                        "primary_model": member["model"],
                        "fallback_model": attempt_model,
                    },
                )
            return text
        last_error = error
        logger.warning(
            "council member turn failed; trying next model in chain",
            event="model_council.debater_retry",
            data={
                "member": member["name"],
                "model": attempt_model,
                "error": redact_text(str(error), max_chars=240) if error else "empty_response",
            },
        )

    logger.warning(
        "council member turn exhausted all fallback models",
        event="model_council.debater_exhausted",
        data={
            "member": member["name"],
            "primary_model": member["model"],
            "error": redact_text(str(last_error), max_chars=240) if last_error else "empty_response",
        },
    )
    return random.choice(COUNCIL_ABSENT_LINES).format(name=member["name"])


async def _run_member_turn(
    member: dict[str, str],
    question: str,
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
    round_num: int,
    total_rounds: int,
    conversation_id: str | None,
    message_id: str | None,
    parent_call_id: str | None,
    cancellation_token: asyncio.Event | None,
) -> str:
    """Invoke ModelCouncilAgent for a single council member's debate turn."""
    base_message = build_debater_user_prompt(
        question=question,
        cast=cast,
        transcript=transcript,
        round_num=round_num,
        total_rounds=total_rounds,
    )
    return await _invoke_member(
        member=member,
        base_message=base_message,
        conversation_id=conversation_id,
        message_id=message_id,
        parent_call_id=parent_call_id,
        cancellation_token=cancellation_token,
    )


async def _run_independent_member_turn(
    member: dict[str, str],
    question: str,
    conversation_id: str | None,
    message_id: str | None,
    parent_call_id: str | None,
    cancellation_token: asyncio.Event | None,
) -> str:
    """Invoke ModelCouncilAgent for a single council member's independent (no cross-talk) analysis."""
    base_message = build_independent_user_prompt(question)
    return await _invoke_member(
        member=member,
        base_message=base_message,
        conversation_id=conversation_id,
        message_id=message_id,
        parent_call_id=parent_call_id,
        cancellation_token=cancellation_token,
    )


async def _run_visible_member_turn(
    *,
    member: dict[str, str],
    question: str,
    cast: list[dict[str, str]],
    content: dict[str, Any],
    round_num: int,
    total_rounds: int,
    total_turns: int,
    turn_phase: str,
    turn_done_phase: str,
    artifact_id: str,
    message_id: str,
    conversation_id: str,
    parent_call_id: str | None,
    cancellation_token: Any,
    update_artifact_fn: Any | None = None,
    result_delta_fn: Any | None = None,
    progress_fn: Any | None = None,
) -> AsyncGenerator[dict[str, Any] | ArtifactProgress, None]:
    """Append one visible council turn and stream the artifact/progress updates."""
    update_artifact = update_artifact_fn or _update_artifact
    result_delta = result_delta_fn or _model_council_result_delta
    progress = progress_fn or _model_council_progress

    content["turns"].append(
        {
            "round": round_num,
            "speaker": member["name"],
            "pov": member["pov"],
            "deliberation_style": member["deliberation_style"],
            "model": member["model"],
            "argument": "",
            "streaming": True,
        }
    )
    content["status_label"] = COUNCIL_MEMBER_SPEAKING_TEMPLATE.format(name=member["name"])
    artifact = await update_artifact(artifact_id, content, message_id)
    yield result_delta(
        artifact_id,
        content,
        artifact=artifact,
        state={"stream_status": "executing"},
        conversation_id=conversation_id,
    )
    yield progress(
        artifact_id,
        turn_phase,
        round=round_num,
        rounds=total_rounds,
        speaker=member["name"],
        model=member["model"],
        completed_turns=_completed_turn_count(content["turns"]),
        total_turns=total_turns,
        status_label=content["status_label"],
    )

    argument = await _run_member_turn(
        member=member,
        question=question,
        cast=cast,
        transcript=_finalized_transcript(content["turns"][:-1]),
        round_num=round_num,
        total_rounds=total_rounds,
        conversation_id=conversation_id,
        message_id=message_id,
        parent_call_id=parent_call_id,
        cancellation_token=cancellation_token,
    )

    content["turns"][-1]["argument"] = argument
    content["turns"][-1]["streaming"] = False
    artifact = await update_artifact(artifact_id, content, message_id)
    yield result_delta(
        artifact_id,
        content,
        artifact=artifact,
        state={"stream_status": "executing"},
        conversation_id=conversation_id,
    )
    yield progress(
        artifact_id,
        turn_done_phase,
        round=round_num,
        rounds=total_rounds,
        speaker=member["name"],
        completed_turns=_completed_turn_count(content["turns"]),
        total_turns=total_turns,
        status_label=content["status_label"],
    )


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
) -> AsyncGenerator[dict[str, Any], None]:
    """Stream the synthesis LLM call into ``artifact.content.synthesis``.

    Yields ``{"artifact_id": ...}`` deltas at each content update so the
    frontend re-fetches and shows the synthesis growing in real time.

    Cascades through ``SYNTHESIZER_MODELS`` on failure. If every synthesis
    model errors before producing a single token, raises ``ToolError`` so the
    caller can surface a real failure instead of a canned "could not converge"
    string. Partial streams (a fallback model produced some text before the
    next failure) are persisted as-is.
    """
    prompt = build_synthesis_prompt(question, cast, transcript, judgment_type)
    messages = [{"role": "user", "content": prompt}]

    synthesis_text = ""
    best_partial_synthesis = ""
    last_persisted_len = 0
    last_error: Exception | None = None
    for model in SYNTHESIZER_MODELS:
        synthesis_text = ""
        last_persisted_len = 0
        # Clear any orphaned partial text persisted by a prior failed attempt
        # so the UI doesn't briefly show stale tokens while the fallback model
        # warms up to the first stride-sized update.
        if artifact_content.get("synthesis"):
            artifact_content["synthesis"] = ""
            artifact = await _update_artifact(artifact_id, artifact_content, message_id)
            yield {"artifact_id": artifact_id, "artifact": artifact}
        try:
            stream = await llm_service.create_chat_completion(
                messages=messages,
                model=model,
                temperature=0.3,
                stream=True,
                max_tokens=1200,
                tenant_id=tenant_id,
                model_use_case="tool",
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
            # Synthesis stream ran to completion for this model — stop here.
            last_error = None
            break
        except (asyncio.CancelledError, OperationCancelled):
            raise
        except Exception as e:  # noqa: BLE001 — any provider error triggers fallover
            last_error = e
            if len(synthesis_text) > len(best_partial_synthesis):
                best_partial_synthesis = synthesis_text
            logger.warning(
                "Model Council synthesis attempt failed; trying next model",
                event="model_council.synthesis_retry",
                data={"model": model, "error": redact_text(str(e), max_chars=240)},
            )
            continue

    if last_error is not None and not synthesis_text and best_partial_synthesis:
        synthesis_text = best_partial_synthesis

    if last_error is not None and not synthesis_text:
        # Every synthesis model failed before producing a single token. Raise
        # so the tool surfaces a real error instead of returning a canned
        # "could not converge" string the caller can't distinguish from a
        # successful synthesis. Partial streams (synthesis_text non-empty)
        # are still persisted below.
        raise ToolError(
            "Model Council synthesis failed: every synthesis model errored.",
            tool_name="model_council",
            details={"last_error": redact_text(str(last_error), max_chars=240)},
            error_type="SYNTHESIS_EXHAUSTED",
        )

    # Final persist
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


async def _run_rapporteur_synthesis(
    llm_service: Any,
    question: str,
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
    tenant_id: str | None,
    artifact_id: str,
    message_id: str,
    artifact_content: dict[str, Any],
) -> str:
    """Run the Rapporteur — one non-streaming structured call producing a concordance.

    Cascades through ``SYNTHESIZER_MODELS`` on any provider/parse error. The model
    returns ``fused_answer`` plus the five-array ``analysis`` (validated below).
    The per-member ``responses`` array is attached deterministically from
    ``transcript`` rather than echoed by the model, so each statement is preserved
    verbatim. Writes ``rapporteur`` and ``synthesis`` onto ``artifact_content``,
    persists, and returns the ``fused_answer`` string.
    """
    prompt = build_rapporteur_prompt(question, cast, transcript)
    messages = [{"role": "user", "content": prompt}]

    fused_answer = ""
    analysis: dict[str, list[str]] | None = None
    last_error: Exception | None = None
    for model in SYNTHESIZER_MODELS:
        try:
            response = await llm_service.create_chat_completion(
                messages=messages,
                model=model,
                temperature=0.3,
                stream=False,
                response_format=RAPPORTEUR_RESPONSE_FORMAT,
                max_tokens=1600,
                tenant_id=tenant_id,
                model_use_case="tool",
                request_timeout=LLM_LONG_TOOL_REQUEST_TIMEOUT,
            )
            content = response.choices[0].message.content or ""
            payload = json.loads(content)
            candidate_answer = payload.get("fused_answer")
            candidate_analysis = payload.get("analysis")
            if not isinstance(candidate_answer, str) or not candidate_answer.strip():
                raise ValueError("rapporteur returned an empty fused_answer")
            if not isinstance(candidate_analysis, dict) or not all(
                isinstance(candidate_analysis.get(key), list) for key in _RAPPORTEUR_ANALYSIS_KEYS
            ):
                raise ValueError("rapporteur analysis is missing one of the required arrays")
            fused_answer = candidate_answer.strip()
            analysis = {key: candidate_analysis[key] for key in _RAPPORTEUR_ANALYSIS_KEYS}
            last_error = None
            break
        except (asyncio.CancelledError, OperationCancelled):
            raise
        except Exception as e:  # noqa: BLE001 — any provider/parse error triggers fallover
            last_error = e
            logger.warning(
                "Model Council rapporteur attempt failed; trying next model",
                event="model_council.rapporteur_retry",
                data={"model": model, "error": redact_text(str(e), max_chars=240)},
            )
            continue

    if analysis is None:
        raise ToolError(
            "Model Council rapporteur failed: every model errored before producing a valid concordance.",
            tool_name="model_council",
            details={"last_error": redact_text(str(last_error), max_chars=240)} if last_error else None,
            error_type="RAPPORTEUR_EXHAUSTED",
        )

    responses = [
        {"persona": turn["speaker"], "model": turn["model"], "content": turn["argument"]} for turn in transcript
    ]
    artifact_content["rapporteur"] = {"analysis": analysis, "responses": responses}
    artifact_content["synthesis"] = fused_answer
    await _update_artifact(artifact_id, artifact_content, message_id)
    return fused_answer


@tool(
    agent=["MainAgent"],
    name="model_council",
    label="Convene the Model Council",
    description=(
        "Convene a council of diverse LLMs, each cast as a historical philosopher, "
        "mathematician, scientist, or polymath persona with its own model, POV, "
        "and read-only tool access. Use for judgment-heavy questions where a "
        "single perspective is insufficient — strategy, tradeoffs, ambiguous "
        "classifications, recommendations, contested calls. Do NOT use for "
        "factual lookups, simple arithmetic, or questions with a clear one-line "
        "answer."
    ),
    tags=["reasoning", "multi-llm", "debate", "deliberation"],
    group="Reasoning",
    icon="chats",
    show_in_panel=True,
    timeout=900,
)
async def model_council(
    question: str,
    council_size: CouncilSize = 3,
    rounds: RoundCount = 3,
    deliberation_style: DeliberationStyle = "balanced",
    judgment_type: JudgmentTypeSelection = ("consolidated_recommendation",),
    orchestration_mode: OrchestrationMode = "round_robin",
    max_turns: MaxTurns = 12,
    **kwargs: Any,
) -> AsyncGenerator[dict[str, Any] | ArtifactProgress, None]:
    """
    Convene the Model Council to deliberate on a question.

    Args:
        question: The question or decision to deliberate. Phrase it the way you
            want the Council to consider it — they see this verbatim.
        council_size: How many council members to convene. Must be between 2 and 5. Default 3.
        rounds: How many debate rounds. Must be between 1 and 4. Default 3. Each
            round, each council member speaks once, in order. The final round nudges
            them toward convergence.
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
            "independent" orchestration mode.
        orchestration_mode: Speaker scheduling mode. "round_robin" preserves the
            fixed rounds behavior. "directed" uses a hidden Director to choose
            only who speaks next and when to convene the panel for synthesis.
            "independent" has each council member analyze the question alone, in
            parallel, with no visibility into the others — a single pass — and
            then synthesis reconciles their separate answers. "independent"
            ignores both rounds and max_turns (single pass, one turn per member),
            just as "round_robin" ignores max_turns and "directed" ignores rounds.
        max_turns: Maximum speaker turns in directed orchestration mode. Ignored
            by round_robin and independent.

    Returns:
        {"artifact_id": str, "answer": str} where ``answer`` is the Chair's
        synthesis of the deliberation. The full transcript lives in the
        artifact and renders in the right-side canvas panel.
    """
    question = _require_question(question)
    council_size = _require_int_bound(
        council_size,
        field_name="council_size",
        lo=_COUNCIL_SIZE_MIN,
        hi=_COUNCIL_SIZE_MAX,
    )
    rounds = _require_int_bound(rounds, field_name="rounds", lo=_ROUNDS_MIN, hi=_ROUNDS_MAX)
    max_turns = _require_int_bound(max_turns, field_name="max_turns", lo=_MAX_TURNS_MIN, hi=_MAX_TURNS_MAX)
    deliberation_style = _require_deliberation_style(deliberation_style)
    judgment_type = _require_judgment_type(judgment_type)
    if orchestration_mode not in ORCHESTRATION_MODES:
        raise ToolError(
            f"orchestration_mode must be one of: {', '.join(ORCHESTRATION_MODES)}.",
            tool_name="model_council",
            error_type="INVALID_ORCHESTRATION_MODE",
        )

    conversation_id = kwargs.get("conversation_id")
    message_id = kwargs.get("message_id")
    parent_call_id = kwargs.get("call_id")
    tenant_id = kwargs.get("tenant_id")
    # Parent's cancellation token (injected by the framework's tool runner) so
    # cancelling the root call propagates into each council member sub-agent's loop.
    cancellation_token = kwargs.get("cancellation_token")

    if not conversation_id or not message_id:
        raise ValueError("model_council requires conversation_id and message_id to persist the artifact")

    llm_service = ServiceRegistry.get("llm_service")

    # --- 0. Create the artifact up front so the sidebar opens early ----------
    artifact = await _create_initial_artifact(
        conversation_id,
        message_id,
        question,
        rounds,
        max_turns,
        orchestration_mode,
        deliberation_style,
        judgment_type,
    )
    artifact_id = artifact.id
    # Keep a local mirror of content to avoid round-tripping through the DB
    # for every update; we write to ArtifactService and reflect the same data
    # in-memory here so subsequent updates can build on it.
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
    }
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

        # --- 1. Cast the council --------------------------------------------
        cast = await _cast_council(llm_service, question, council_size, deliberation_style, tenant_id)
        if not cast:
            raise ValueError("casting produced an empty cast")

        content["cast"] = cast
        content["phase"] = "cast_assembled"
        content["status_label"] = CAST_ASSEMBLED_TEMPLATE.format(names=", ".join(member["name"] for member in cast))
        artifact = await _update_artifact(artifact_id, content, message_id)
        yield _model_council_result_delta(
            artifact_id,
            content,
            artifact=artifact,
            state={"stream_status": "in_progress"},
            conversation_id=conversation_id,
        )
        yield _model_council_progress(
            artifact_id,
            "cast_assembled",
            cast=[member["name"] for member in cast],
            status_label=content["status_label"],
        )

        # --- 2. Debate turns ------------------------------------------------
        if orchestration_mode == "round_robin":
            planned_turns = len(cast) * rounds
        elif orchestration_mode == "directed":
            planned_turns = max_turns
        else:  # independent
            planned_turns = len(cast)

        if orchestration_mode == "round_robin":
            for r in range(1, rounds + 1):
                content["phase"] = f"round_{r}"
                content["status_label"] = _round_status(r, rounds)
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
                        question=question,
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
                )
                if decision["convene_panel"]:
                    break

                round_num = max(1, math.ceil(turn_number / len(cast)))
                content["phase"] = f"directed_turn_{turn_number}"
                content["status_label"] = _round_status(round_num, directed_rounds)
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
                    f"directed_turn_{turn_number}_start",
                    round=round_num,
                    rounds=directed_rounds,
                    completed_turns=_completed_turn_count(content["turns"]),
                    total_turns=max_turns,
                    status_label=content["status_label"],
                )

                async for update in _run_visible_member_turn(
                    member=cast_by_name[decision["next_speaker"]],
                    question=question,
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
                ):
                    yield update
        elif orchestration_mode == "independent":
            content["phase"] = "independent_analysis"
            content["status_label"] = INDEPENDENT_ANALYSIS_STATUS
            # Pre-seed one placeholder turn per member (cast order) so the panel
            # renders all the slots up front; each fills in as its member lands.
            for member in cast:
                content["turns"].append(
                    {
                        "round": 1,
                        "speaker": member["name"],
                        "pov": member["pov"],
                        "deliberation_style": member["deliberation_style"],
                        "model": member["model"],
                        "argument": "",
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
                completed_turns=0,
                total_turns=planned_turns,
                status_label=content["status_label"],
            )

            async def _analyze(index: int, member: dict[str, str]) -> tuple[int, str]:
                text = await _run_independent_member_turn(
                    member=member,
                    question=question,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    parent_call_id=parent_call_id,
                    cancellation_token=cancellation_token,
                )
                return index, text

            tasks = [asyncio.ensure_future(_analyze(index, member)) for index, member in enumerate(cast)]
            try:
                for coro in asyncio.as_completed(tasks):
                    index, text = await coro
                    content["turns"][index]["argument"] = text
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
                        speaker=speaker,
                        completed_turns=_completed_turn_count(content["turns"]),
                        total_turns=planned_turns,
                        status_label=content["status_label"],
                    )
            finally:
                # Cancellation / GeneratorExit must not leak orphaned member
                # sub-agents — cancel anything still running and drain the tasks.
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        # --- 3. Synthesis ---------------------------------------------------
        is_rapporteur = _is_rapporteur_judgment(judgment_type)
        content["phase"] = "synthesizing"
        if is_rapporteur:
            content["status_label"] = RAPPORTEUR_SYNTHESIS_STATUS
        elif _is_court_judgment(judgment_type):
            content["status_label"] = COURT_SYNTHESIS_STATUS
        else:
            content["status_label"] = SYNTHESIS_STATUS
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
            "synthesizing",
            completed_turns=_completed_turn_count(content["turns"]),
            total_turns=planned_turns,
            status_label=content["status_label"],
        )

        synthesis_text = ""
        if is_rapporteur:
            synthesis_text = await _run_rapporteur_synthesis(
                llm_service=llm_service,
                question=question,
                cast=cast,
                transcript=_finalized_transcript(content["turns"]),
                tenant_id=tenant_id,
                artifact_id=artifact_id,
                message_id=message_id,
                artifact_content=content,
            )
            yield _model_council_result_delta(
                artifact_id,
                content,
                artifact=artifact,
                state={"stream_status": "executing"},
                conversation_id=conversation_id,
                synthesis_chars=len(synthesis_text),
            )
            yield _model_council_progress(
                artifact_id,
                "synthesizing",
                synthesis_chars=len(synthesis_text),
                completed_turns=_completed_turn_count(content["turns"]),
                total_turns=planned_turns,
                status_label=content["status_label"],
            )
        else:
            async for update in _stream_synthesis(
                llm_service=llm_service,
                question=question,
                cast=cast,
                transcript=_finalized_transcript(content["turns"]),
                judgment_type=judgment_type,
                tenant_id=tenant_id,
                artifact_id=artifact_id,
                message_id=message_id,
                artifact_content=content,
            ):
                if "synthesis_text" in update:
                    synthesis_text = update["synthesis_text"]
                yield _model_council_result_delta(
                    artifact_id,
                    content,
                    artifact=update.get("artifact"),
                    state={"stream_status": "executing"},
                    conversation_id=conversation_id,
                    synthesis_chars=update.get("synthesis_chars", len(synthesis_text)),
                )
                yield _model_council_progress(
                    artifact_id,
                    "synthesizing",
                    synthesis_chars=update.get("synthesis_chars", len(synthesis_text)),
                    completed_turns=_completed_turn_count(content["turns"]),
                    total_turns=planned_turns,
                    status_label=content["status_label"],
                )

        # --- 4. Mark complete -----------------------------------------------
        content["phase"] = "complete"
        if is_rapporteur:
            content["status_label"] = RAPPORTEUR_COMPLETE_STATUS
        elif _is_court_judgment(judgment_type):
            content["status_label"] = COURT_COMPLETE_STATUS
        else:
            content["status_label"] = COMPLETE_STATUS
        content["synthesis"] = synthesis_text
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
            answer_chars=len(synthesis_text),
            status_label=content["status_label"],
        )

    except (asyncio.CancelledError, OperationCancelled, GeneratorExit):
        await _mark_cancelled(artifact_id, message_id, content)
        raise
    except Exception as e:  # noqa: BLE001 — top-level tool handler, surface cleanly
        safe_error = redact_text(str(e))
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
            error=safe_error,
        )
        # ``artifact_type`` must round-trip on the error path too so a failed
        # debate (with partial transcript) can still render the re-open chip
        # after a page reload. Same reasoning as the success path below.
        yield {
            "type": "model_council_error",
            "artifact_id": artifact_id,
            "artifact_type": _ARTIFACT_TYPE,
            "error": safe_error,
            "answer": (
                "The Model Council could not complete its deliberation. "
                f"Partial transcript available in the panel. Error: {safe_error}"
            ),
        }
        return

    # --- 5. Tool result for the parent agent --------------------------------
    # ``artifact_type`` is included so the frontend's tool result card can
    # render the re-open chip on a fresh page load, before the artifact store
    # has been populated by a live fetch.
    yield {
        "type": "model_council_result",
        "artifact_id": artifact_id,
        "artifact_type": _ARTIFACT_TYPE,
        "answer": synthesis_text,
        "cast": [member["name"] for member in cast],
        "deliberation_style": deliberation_style,
        "judgment_type": judgment_type,
        "orchestration_mode": orchestration_mode,
        "max_turns": max_turns,
        "rounds_run": _rounds_run(content["turns"]),
        "turns_run": _completed_turn_count(content["turns"]),
    }
