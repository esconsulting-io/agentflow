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
from collections.abc import AsyncGenerator, Callable
import json
import math
import random
from typing import Annotated, Any, Literal, get_args

import jiter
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
from framework.utils.event_collection import get_end_event_result, visible_text_delta
from tools.internal._model_council_personas import (
    CAST_ASSEMBLED_TEMPLATE,
    CASTING_MODELS,
    CASTING_STATUS,
    COMPLETE_STATUS,
    COUNCIL_ABSENT_LINES,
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
    render_persona_header,
)
from tools.internal._model_panel_artifacts import (
    mark_model_panel_state,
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


def _planned_turns(orchestration_mode: str, cast_size: int, rounds: int, max_turns: int) -> int:
    """Total scheduled speaker turns for a panel run.

    round_robin hears every member once per round (size × rounds); directed is
    bounded by max_turns; independent is a single pass (one turn per member).
    """
    if orchestration_mode == "round_robin":
        return cast_size * rounds
    if orchestration_mode == "directed":
        return max_turns
    return cast_size  # independent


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
    return sum(1 for turn in turns if turn.get("argument") and not turn.get("failed"))


def _failed_turn_count(turns: list[dict[str, Any]]) -> int:
    return sum(1 for turn in turns if turn.get("failed"))


def _active_turns(turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return only the turns whose member actually spoke (``failed`` is falsey).

    A failed member's turn carries a ``COUNCIL_ABSENT_LINES`` placeholder, not a
    real position — feeding it to synthesis/rapporteur would surface an absence
    as if it were a stance. The all-failed case is short-circuited before
    synthesis runs (see the degraded path in ``model_council``), so this filter
    is only ever reached with at least one active turn.
    """
    return [turn for turn in turns if not turn.get("failed")]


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


def _initial_content(
    question: str,
    rounds: int,
    max_turns: int,
    orchestration_mode: str,
    deliberation_style: str,
    judgment_type: list[str],
) -> dict[str, Any]:
    """The 12-key artifact content skeleton used both to create the artifact and
    to seed the in-memory mirror the tool mutates as the debate progresses."""
    return {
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
    return await update_model_panel_artifact(
        artifact_id,
        content,
        message_id,
        event_prefix="model_council",
        artifact_label="model_council",
    )


async def _mark_complete(artifact_id: str, content: dict[str, Any], message_id: str) -> Any:
    return await mark_model_panel_state(
        artifact_id,
        content,
        message_id,
        stream_status="complete",
        event_prefix="model_council",
        artifact_label="model_council",
    )


async def _mark_error(artifact_id: str, message_id: str, error: str, content: dict[str, Any]) -> Any:
    content["phase"] = "error"
    content["status_label"] = f"The Council drops its chalk: {error[:120]}"
    return await mark_model_panel_state(
        artifact_id,
        content,
        message_id,
        stream_status="error",
        event_prefix="model_council",
        artifact_label="model_council",
    )


async def _mark_cancelled(artifact_id: str, message_id: str, content: dict[str, Any]) -> Any:
    content["phase"] = "cancelled"
    content["status_label"] = "Cancelled"
    return await mark_model_panel_state(
        artifact_id,
        content,
        message_id,
        stream_status="cancelled",
        event_prefix="model_council",
        artifact_label="model_council",
    )


async def _cascade_structured_call(
    llm_service: Any,
    *,
    models: list[str],
    messages: list[dict[str, str]],
    response_format: dict[str, Any],
    validate: Callable[[Any], Any],
    max_tokens: int,
    temperature: float,
    tenant_id: str | None,
    error_type: str,
    exhausted_message: str,
    tool_name: str,
    event_prefix: str,
    retry_event: str,
) -> Any:
    """Cascade one non-streaming structured-JSON call across ``models``.

    For each model: ``create_chat_completion(stream=False, response_format=...)``
    → ``json.loads`` → ``validate(parsed_json)``. ``validate`` returns the
    site-specific extracted result; raising from it (bad shape, empty payload)
    triggers fallover to the next model exactly like a provider error. Cancellation
    re-raises. When every model is exhausted, raises ``ToolError(error_type=...)``
    with the last error redacted into ``details``.
    """
    last_error: Exception | None = None
    for model in models:
        try:
            response = await llm_service.create_chat_completion(
                messages=messages,
                model=model,
                temperature=temperature,
                stream=False,
                response_format=response_format,
                max_tokens=max_tokens,
                tenant_id=tenant_id,
                model_use_case="tool",
                request_timeout=LLM_LONG_TOOL_REQUEST_TIMEOUT,
            )
            content = response.choices[0].message.content or ""
            payload = json.loads(content)
            return validate(payload)
        except (asyncio.CancelledError, OperationCancelled):
            raise
        except Exception as e:  # noqa: BLE001 — any provider/shape error is a fallover trigger
            last_error = e
            logger.warning(
                "Model Council structured call failed; trying next model",
                event=f"{event_prefix}.{retry_event}",
                data={"model": model, "error": redact_text(str(e), max_chars=240)},
            )
            continue

    raise ToolError(
        exhausted_message,
        tool_name=tool_name,
        details={"last_error": redact_text(str(last_error), max_chars=240)} if last_error else None,
        error_type=error_type,
    )


async def _cast_council(
    llm_service: Any,
    question: str,
    council_size: int,
    deliberation_style: str,
    tenant_id: str | None,
    *,
    tool_name: str = "model_council",
    event_prefix: str = "model_council",
    panel_label: str = "Model Council",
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

    def _extract_cast(payload: Any) -> list[Any]:
        cast = payload.get("cast") or []
        if not cast:
            # An empty cast is a fallover trigger, not a usable result — keep
            # cascading to the next model rather than breaking on nothing.
            raise ValueError("casting model returned an empty cast")
        return cast

    cast = await _cascade_structured_call(
        llm_service,
        models=CASTING_MODELS,
        messages=messages,
        response_format=CASTING_RESPONSE_FORMAT,
        validate=_extract_cast,
        max_tokens=1200,
        temperature=0.7,
        tenant_id=tenant_id,
        error_type="CASTING_EXHAUSTED",
        exhausted_message=f"{panel_label} casting failed: no casting model produced a usable council member.",
        tool_name=tool_name,
        event_prefix=event_prefix,
        retry_event="casting_retry",
    )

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
        # The cascade returned a non-empty cast, but every entry was unusable
        # (unknown names, invalid models/styles, blank POVs). Raise instead of
        # silently fabricating a full cast — backfill belongs to partial
        # results, not to universally broken outputs. (A cast that was empty
        # from every model already raised CASTING_EXHAUSTED inside the cascade.)
        raise ToolError(
            f"{panel_label} casting failed: no casting model produced a usable council member.",
            tool_name=tool_name,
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

    return await _cascade_structured_call(
        llm_service,
        models=CASTING_MODELS,
        messages=messages,
        response_format=DIRECTOR_RESPONSE_FORMAT,
        validate=_extract_decision,
        max_tokens=300,
        temperature=0.2,
        tenant_id=tenant_id,
        error_type="DIRECTOR_EXHAUSTED",
        exhausted_message="Model Council director failed: no scheduler model returned a usable next speaker decision.",
        tool_name=tool_name,
        event_prefix=event_prefix,
        retry_event="director_retry",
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
) -> tuple[str, bool, str]:
    """Prepend the persona to ``base_message`` and run the model fallback chain.

    Shared by the debate (``_run_member_turn``) and independent
    (``_run_independent_member_turn``) callers so the persona-prepend and
    fallback-chain logic live in exactly one place. Returns
    ``(text, failed, ran_model)``: on success the council member's contribution
    text, ``failed=False``, and the model that actually produced it (the primary
    or whichever fallback succeeded). When every model in the chain fails, a
    whimsical absent-line placeholder, ``failed=True``, and the primary model.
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
            return text, False, attempt_model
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
    return random.choice(COUNCIL_ABSENT_LINES).format(name=member["name"]), True, member["model"]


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
) -> tuple[str, bool, str]:
    """Invoke ModelCouncilAgent for a single council member's debate turn."""
    base_message = build_debater_user_prompt(
        question=question,
        cast=cast,
        transcript=transcript,
        round_num=round_num,
        total_rounds=total_rounds,
        is_final=is_final_round,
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
) -> tuple[str, bool, str]:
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
    is_final_round: bool,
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
            "failed": False,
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

    argument, failed, ran_model = await _run_member_turn(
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
    )

    content["turns"][-1]["argument"] = argument
    content["turns"][-1]["failed"] = failed
    content["turns"][-1]["model"] = ran_model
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
    update_artifact: Any,
    result_delta: Any,
    progress: Any,
    **progress_extra: Any,
) -> AsyncGenerator[dict[str, Any] | ArtifactProgress, None]:
    """Set the artifact phase/status, persist it, then yield the result-delta and
    progress pair — the repeated transition emit shared across every panel phase."""
    content["phase"] = phase
    content["status_label"] = status_label
    artifact = await update_artifact(artifact_id, content, message_id)
    yield result_delta(
        artifact_id,
        content,
        artifact=artifact,
        state={"stream_status": stream_status},
        conversation_id=conversation_id,
    )
    yield progress(
        artifact_id,
        progress_phase,
        status_label=status_label,
        **progress_extra,
    )


async def run_panel_deliberation(
    *,
    llm_service: Any,
    question: str,
    council_size: int,
    deliberation_style: str,
    rounds: int,
    max_turns: int,
    orchestration_mode: str,
    content: dict[str, Any],
    artifact_id: str,
    message_id: str,
    conversation_id: str,
    parent_call_id: str | None,
    tenant_id: str | None,
    cancellation_token: Any,
    update_artifact_fn: Any,
    result_delta_fn: Any,
    progress_fn: Any,
    tool_name: str,
    event_prefix: str,
    panel_label: str,
    convene_destination: str,
    allow_independent: bool,
) -> AsyncGenerator[dict[str, Any] | ArtifactProgress, None]:
    """Shared casting + scheduling driver for the council and election panels.

    Owns the phases both tools share verbatim: cast the panel, emit
    ``cast_assembled``, compute ``planned_turns``, and run the round_robin /
    directed / independent speaker loops — yielding result-delta + progress
    deltas through the injected ``*_fn`` callbacks so each tool decorates the
    same shape with its own artifact type. The tool-specific tail (council:
    synthesis/rapporteur; election: voting/tally) stays in each tool. The
    ``independent`` mode is council-only and gated behind ``allow_independent``.
    """
    update_artifact = update_artifact_fn
    result_delta = result_delta_fn
    progress = progress_fn

    # --- 1. Cast the panel --------------------------------------------------
    cast = await _cast_council(
        llm_service,
        question,
        council_size,
        deliberation_style,
        tenant_id,
        tool_name=tool_name,
        event_prefix=event_prefix,
        panel_label=panel_label,
    )
    if not cast:
        raise ValueError("casting produced an empty cast")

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
        update_artifact=update_artifact,
        result_delta=result_delta,
        progress=progress,
        cast=[member["name"] for member in cast],
    ):
        yield update

    # --- 2. Speaker scheduling ----------------------------------------------
    planned_turns = _planned_turns(orchestration_mode, len(cast), rounds, max_turns)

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
                update_artifact=update_artifact,
                result_delta=result_delta,
                progress=progress,
                round=r,
                rounds=rounds,
                completed_turns=_completed_turn_count(content["turns"]),
                total_turns=planned_turns,
            ):
                yield update

            for member in cast:
                async for update in _run_visible_member_turn(
                    member=member,
                    question=question,
                    cast=cast,
                    content=content,
                    round_num=r,
                    total_rounds=rounds,
                    is_final_round=r == rounds,
                    total_turns=planned_turns,
                    turn_phase=f"round_{r}_turn",
                    turn_done_phase=f"round_{r}_turn_done",
                    artifact_id=artifact_id,
                    message_id=message_id,
                    conversation_id=conversation_id,
                    parent_call_id=parent_call_id,
                    cancellation_token=cancellation_token,
                    update_artifact_fn=update_artifact,
                    result_delta_fn=result_delta,
                    progress_fn=progress,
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
                convene_destination=convene_destination,
                tool_name=tool_name,
                event_prefix=event_prefix,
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
                update_artifact=update_artifact,
                result_delta=result_delta,
                progress=progress,
                round=round_num,
                rounds=directed_rounds,
                completed_turns=_completed_turn_count(content["turns"]),
                total_turns=max_turns,
            ):
                yield update

            async for update in _run_visible_member_turn(
                member=cast_by_name[decision["next_speaker"]],
                question=question,
                cast=cast,
                content=content,
                round_num=round_num,
                total_rounds=directed_rounds,
                is_final_round=False,
                total_turns=max_turns,
                turn_phase=f"directed_turn_{turn_number}",
                turn_done_phase=f"directed_turn_{turn_number}_done",
                artifact_id=artifact_id,
                message_id=message_id,
                conversation_id=conversation_id,
                parent_call_id=parent_call_id,
                cancellation_token=cancellation_token,
                update_artifact_fn=update_artifact,
                result_delta_fn=result_delta,
                progress_fn=progress,
            ):
                yield update
    elif allow_independent and orchestration_mode == "independent":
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
                    "failed": False,
                    "streaming": True,
                }
            )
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
            "independent_analysis_start",
            completed_turns=0,
            total_turns=planned_turns,
            status_label=content["status_label"],
        )

        async def _analyze(index: int, member: dict[str, str]) -> tuple[int, str, bool, str]:
            text, failed, ran_model = await _run_independent_member_turn(
                member=member,
                question=question,
                conversation_id=conversation_id,
                message_id=message_id,
                parent_call_id=parent_call_id,
                cancellation_token=cancellation_token,
            )
            return index, text, failed, ran_model

        tasks = [asyncio.ensure_future(_analyze(index, member)) for index, member in enumerate(cast)]
        try:
            for coro in asyncio.as_completed(tasks):
                index, text, failed, ran_model = await coro
                content["turns"][index]["argument"] = text
                content["turns"][index]["failed"] = failed
                content["turns"][index]["model"] = ran_model
                content["turns"][index]["streaming"] = False
                speaker = content["turns"][index]["speaker"]
                content["status_label"] = INDEPENDENT_MEMBER_DONE_TEMPLATE.format(name=speaker)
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
    else:
        raise ValueError(f"unsupported orchestration_mode for this panel: {orchestration_mode}")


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

    if last_error is not None:
        # A later fallback model may have emitted fewer tokens than an earlier
        # one before failing — keep whichever partial is longer rather than
        # discarding a better earlier attempt for a worse final one.
        synthesis_text = max([synthesis_text, best_partial_synthesis], key=len)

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


def _extract_concordance(payload: Any) -> tuple[str, dict[str, list[str]]]:
    """Authoritative validation of a fully-parsed rapporteur payload.

    Enforces the SPA contract: a non-empty ``fused_answer`` string plus an
    ``analysis`` dict carrying all five list keys. Raising here triggers
    fallover to the next synthesizer model (bad shape == provider error).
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
) -> AsyncGenerator[dict[str, Any], None]:
    """Stream the Rapporteur concordance live into the artifact.

    The model emits one structured-JSON document (``fused_answer`` + the
    five-array ``analysis``). We stream it token-by-token and, on a throttled
    stride, best-effort parse the in-flight buffer so the fused answer grows
    into ``content.synthesis`` like the prose path and each ``analysis`` array
    fills in ``content.rapporteur.analysis`` as its elements arrive.

    SAFETY NET: incremental surfacing is UX-only. On stream completion the full
    buffer is authoritatively parsed via ``json.loads`` + ``_extract_concordance``;
    the final ``synthesis`` / ``rapporteur`` are set from THAT, so a flaky
    partial parse can never corrupt the result.

    Cascades through ``SYNTHESIZER_MODELS`` on any provider/parse error,
    mirroring ``_stream_synthesis``. Raises ``ToolError(RAPPORTEUR_EXHAUSTED)``
    when every model fails to produce a valid concordance. Cancellation re-raises.

    Yields ``{"artifact_id", "artifact", ...}`` deltas on each throttled update
    and a final delta carrying ``"synthesis_text"`` (the fused answer).
    """
    prompt = build_rapporteur_prompt(question, cast, transcript)
    messages = [{"role": "user", "content": prompt}]

    last_error: Exception | None = None
    for model in SYNTHESIZER_MODELS:
        buffer = ""
        last_surfaced_len = 0
        # Clear any partial state a prior failed attempt left behind so the UI
        # doesn't show stale tokens while the fallback model warms up.
        if artifact_content.get("synthesis") or artifact_content.get("rapporteur"):
            artifact_content["synthesis"] = None
            artifact_content["rapporteur"] = None
            artifact = await _update_artifact(artifact_id, artifact_content, message_id)
            yield {"artifact_id": artifact_id, "artifact": artifact}
        try:
            stream = await llm_service.create_chat_completion(
                messages=messages,
                model=model,
                temperature=0.3,
                stream=True,
                response_format=RAPPORTEUR_RESPONSE_FORMAT,
                max_tokens=2400,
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
            payload = json.loads(buffer)
            fused_answer, analysis = _extract_concordance(payload)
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

    if last_error is not None:
        raise ToolError(
            "Model Council rapporteur failed: every model errored before producing a valid concordance.",
            tool_name="model_council",
            details={"last_error": redact_text(str(last_error), max_chars=240)},
            error_type="RAPPORTEUR_EXHAUSTED",
        )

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
        "answer. Use model_election instead when the desired output is a tallied vote.\n"
        "orchestration_mode — round_robin/directed for debate where members hear "
        "and build on each other; independent for unbiased parallel takes that "
        "avoid anchoring (a Delphi panel, no cross-talk). "
        "judgment_type — consolidated_recommendation (the Chair's single answer, "
        "default); court (majority_opinion, optionally plus concurring_opinion/"
        "dissenting_opinion) when surfacing dissent is the point; rapporteur — "
        "best paired with independent — for one fused answer plus a structured map "
        "of agreement and divergence (consensus, contradictions, blind spots)."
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
    # Keep a local mirror of content to avoid round-tripping through the DB for
    # every update; we write to ArtifactService and reflect the same data
    # in-memory here so subsequent updates can build on it.
    content: dict[str, Any] = _initial_content(
        question,
        rounds,
        max_turns,
        orchestration_mode,
        deliberation_style,
        judgment_type,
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
            question=question,
            council_size=council_size,
            deliberation_style=deliberation_style,
            rounds=rounds,
            max_turns=max_turns,
            orchestration_mode=orchestration_mode,
            content=content,
            artifact_id=artifact_id,
            message_id=message_id,
            conversation_id=conversation_id,
            parent_call_id=parent_call_id,
            tenant_id=tenant_id,
            cancellation_token=cancellation_token,
            update_artifact_fn=_update_artifact,
            result_delta_fn=_model_council_result_delta,
            progress_fn=_model_council_progress,
            tool_name="model_council",
            event_prefix="model_council",
            panel_label="Model Council",
            convene_destination="synthesis",
            allow_independent=True,
        ):
            yield update

        cast = content["cast"]
        planned_turns = _planned_turns(orchestration_mode, len(cast), rounds, max_turns)

        # --- 3a. All-failed short-circuit -----------------------------------
        # If every member failed (no active turns), do NOT invoke any synthesizer.
        # Synthesizing over an empty room would fabricate a recommendation no
        # member produced. Surface an honest degraded result instead.
        if not _active_turns(content["turns"]):
            content["degraded"] = True
            content["rapporteur"] = None
            content["synthesis"] = COUNCIL_DEGRADED_SYNTHESIS
            content["phase"] = "complete"
            content["status_label"] = COUNCIL_DEGRADED_STATUS
            synthesis_text = COUNCIL_DEGRADED_SYNTHESIS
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
            yield {
                "type": "model_council_result",
                "artifact_id": artifact_id,
                "artifact_type": _ARTIFACT_TYPE,
                "answer": synthesis_text,
                "degraded": True,
                "cast": [member["name"] for member in cast],
                "deliberation_style": deliberation_style,
                "judgment_type": judgment_type,
                "orchestration_mode": orchestration_mode,
                "max_turns": max_turns,
                "rounds_run": _rounds_run(content["turns"]),
                "turns_run": _completed_turn_count(content["turns"]),
                "turns_failed": _failed_turn_count(content["turns"]),
            }
            return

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
            async for update in _stream_rapporteur_synthesis(
                llm_service=llm_service,
                question=question,
                cast=cast,
                transcript=_finalized_transcript(_active_turns(content["turns"])),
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
        else:
            async for update in _stream_synthesis(
                llm_service=llm_service,
                question=question,
                cast=cast,
                transcript=_finalized_transcript(_active_turns(content["turns"])),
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

    except (asyncio.CancelledError, OperationCancelled):
        # Real cancellation (not aclose): safe to emit one terminal progress so
        # the inline chip lands on a "stood down" line instead of freezing on
        # the last live phase, then re-raise to propagate the cancellation.
        await _mark_cancelled(artifact_id, message_id, content)
        yield _model_council_progress(
            artifact_id,
            "cancelled",
            status_label=COUNCIL_CANCELLED_STATUS,
        )
        raise
    except GeneratorExit:
        # ``aclose()`` is in progress — an async generator may not yield here
        # (it raises RuntimeError). Mark cancelled in content/panel only and
        # re-raise without emitting an inline progress event.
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
        # Land the inline chip on an in-voice terminal line. The raw/truncated
        # error stays confined to the result delta and the panel header
        # (``_mark_error`` set ``content["status_label"]``); the chip never
        # surfaces it.
        yield _model_council_progress(
            artifact_id,
            "error",
            status_label=COUNCIL_ERROR_STATUS,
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
        "degraded": False,
        "cast": [member["name"] for member in cast],
        "deliberation_style": deliberation_style,
        "judgment_type": judgment_type,
        "orchestration_mode": orchestration_mode,
        "max_turns": max_turns,
        "rounds_run": _rounds_run(content["turns"]),
        "turns_run": _completed_turn_count(content["turns"]),
        "turns_failed": _failed_turn_count(content["turns"]),
    }
