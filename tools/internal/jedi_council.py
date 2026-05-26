"""
Jedi Council — a bounded multi-LLM debate tool.

Convenes N Jedi (each a fresh ``JediAgent`` sub-agent instance with its
own persona + model) to deliberate on a user question across M rounds, then
synthesizes their transcript into a single well-reasoned answer. Produces a
``jedi_council_debate`` artifact that streams into the right-side canvas panel.

Shape of a single invocation:
  1. Create artifact (state=in_progress) with initial content skeleton
  2. Cast the council — one Sonnet-class LLM call returns strict JSON
     {"cast": [{"name", "pov", "model"}, ...]}
  3. For each round r in 1..rounds:
       For each Jedi j in cast (sequential within round):
         Instantiate a fresh JediAgent, call execute_as_tool(model=j.model,
         message=<question + transcript + round/turn context>). Capture the
         Jedi's contribution from the END event. Append to transcript + artifact.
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
import random
from typing import Annotated, Any

from pydantic import Field

from agents.jedi_agent import JediAgent
from config.settings import LLM_LONG_TOOL_REQUEST_TIMEOUT
from framework import tool
from framework.artifacts.progress import artifact_result_delta_payload
from framework.cancellation import OperationCancelled
from framework.exceptions import ToolError
from framework.llm.model_registry import get_model_provider
from framework.logging.enhanced_logger import get_logger
from framework.models.executable import EventType
from framework.security.redaction import redact_text
from framework.services.artifact_service import ArtifactService
from framework.services.service_registry import ServiceRegistry
from framework.tools.progress import ArtifactProgress
from tools.internal._jedi_council_personas import (
    CAST_ASSEMBLED_TEMPLATE,
    CASTING_MODELS,
    CASTING_STATUS,
    COMPLETE_STATUS,
    JEDI_ABSENT_LINES,
    JEDI_ROSTER,
    JEDI_SPEAKING_TEMPLATE,
    MODEL_POOL,
    POV_EXAMPLES,
    ROUND_FINAL_STATUS,
    ROUND_MIDDLE_STATUS,
    ROUND_OPENING_STATUS,
    SYNTHESIS_STATUS,
    SYNTHESIZER_MODELS,
)
from tools.internal._jedi_council_prompts import (
    CASTING_RESPONSE_FORMAT,
    build_casting_prompt,
    build_debater_user_prompt,
    build_synthesis_prompt,
)

logger = get_logger()

_ARTIFACT_TYPE = "jedi_council_debate"

# Bounds — protect against runaway LLM costs from over-eager parameters.
_COUNCIL_SIZE_MIN, _COUNCIL_SIZE_MAX = 2, 5
_ROUNDS_MIN, _ROUNDS_MAX = 1, 4

CouncilSize = Annotated[
    int,
    Field(ge=_COUNCIL_SIZE_MIN, le=_COUNCIL_SIZE_MAX, description="Number of council members to convene."),
]
RoundCount = Annotated[
    int,
    Field(ge=_ROUNDS_MIN, le=_ROUNDS_MAX, description="Number of debate rounds to run."),
]

# Update the artifact (and therefore trigger a frontend refetch) at most
# every N characters of streamed synthesis. Prevents DB thrashing on fast
# streams; the user still sees near-real-time updates.
_SYNTHESIS_UPDATE_STRIDE = 80


def _require_question(question: str) -> str:
    if not isinstance(question, str) or not question.strip():
        raise ToolError("question is required.", tool_name="jedi_council")
    return question.strip()


def _require_int_bound(value: int, *, field_name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(f"{field_name} must be an integer.", tool_name="jedi_council")
    if value < lo or value > hi:
        raise ToolError(f"{field_name} must be between {lo} and {hi}.", tool_name="jedi_council")
    return value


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


def _jedi_progress(artifact_id: str, phase: str, **extra: Any) -> ArtifactProgress:
    # ``status_label`` drives the artifact panel header; ``status`` is the
    # canonical field the inline chat loading message reads. Carry the same
    # copy in both so an ``ArtifactProgress`` delta never clears the user-visible
    # loading line just because ``status`` was missing.
    status = extra.get("status_label")
    return ArtifactProgress(
        artifact_id=artifact_id,
        artifact_type=_ARTIFACT_TYPE,
        phase=phase,
        status=status,
        **extra,
    )


def _jedi_result_delta(
    artifact_id: str,
    content: dict[str, Any],
    *,
    state: dict[str, Any],
    artifact: Any | None = None,
    **extra: Any,
) -> dict[str, Any]:
    payload_extra = dict(extra)
    conversation_id = payload_extra.pop("conversation_id", None)
    payload = artifact_result_delta_payload(
        artifact=artifact,
        artifact_id=artifact_id,
        artifact_type=_ARTIFACT_TYPE,
        conversation_id=conversation_id,
        content=content,
        state=state,
        **payload_extra,
    )
    if payload is not None:
        return payload
    fallback = {
        "type": "artifact_result_delta",
        "artifact_id": artifact_id,
        "artifact_type": _ARTIFACT_TYPE,
        "content": content,
        "state": state,
        **payload_extra,
    }
    if conversation_id:
        fallback["conversation_id"] = conversation_id
    return fallback


async def _create_initial_artifact(
    conversation_id: str,
    message_id: str,
    question: str,
) -> Any:
    return await ArtifactService.create_artifact(
        conversation_id=conversation_id,
        artifact_type=_ARTIFACT_TYPE,
        content={
            "question": question,
            "phase": "casting",
            "status_label": CASTING_STATUS,
            "cast": [],
            "turns": [],
            "synthesis": None,
        },
        created_by_part_id=message_id,
        state={"stream_status": "in_progress"},
    )


async def _update_artifact(artifact_id: str, content: dict[str, Any], message_id: str) -> Any:
    try:
        return await ArtifactService.update_artifact_content(
            artifact_id=artifact_id,
            content=content,
            updated_by_part_id=message_id,
        )
    except (ValueError, TypeError, RuntimeError) as e:
        logger.warning(
            "Failed to update jedi_council_debate artifact",
            event="jedi_council.artifact_update_failed",
            data={"artifact_id": artifact_id, "error": redact_text(str(e))},
        )
    return None


async def _mark_complete(artifact_id: str, content: dict[str, Any], message_id: str) -> Any:
    artifact = await _update_artifact(artifact_id, content, message_id)
    try:
        state_artifact = await ArtifactService.update_artifact_state(
            artifact_id=artifact_id,
            state={"stream_status": "complete"},
        )
        return state_artifact or artifact
    except (ValueError, TypeError, RuntimeError) as e:
        logger.warning(
            "Failed to mark jedi_council_debate artifact complete",
            event="jedi_council.artifact_state_failed",
            data={"artifact_id": artifact_id, "error": redact_text(str(e))},
        )
    return artifact


async def _mark_error(artifact_id: str, message_id: str, error: str, content: dict[str, Any]) -> Any:
    content["phase"] = "error"
    content["status_label"] = f"The Council falters: {error[:120]}"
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
    tenant_id: str | None,
) -> list[dict[str, str]]:
    """One LLM call returning strict JSON. Cascades through CASTING_MODELS on
    failure (billing, rate limit, provider outage).

    Raises ``ToolError`` when no casting model produces any usable Jedi —
    silently fabricating a full cast from the roster hides systemic outages and
    produces a debate where no member's POV came from the LLM. Partial casts
    (LLM returned at least one valid Jedi but fewer than ``council_size``) are
    still backfilled from the roster — that's a recoverable shape mismatch,
    not a total failure.
    """
    prompt = build_casting_prompt(question, council_size)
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
                "Jedi Council casting attempt failed; trying next model",
                event="jedi_council.casting_retry",
                data={"model": model, "error": redact_text(str(e), max_chars=240)},
            )
            continue

    # Validate the strict JSON cast against the known roster/model pool.
    roster_set = set(JEDI_ROSTER)
    pool_set = set(MODEL_POOL)
    clean: list[dict[str, str]] = []
    used_names: set[str] = set()
    for entry in cast:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name", "")).strip()
        pov = str(entry.get("pov", "")).strip()
        model = str(entry.get("model", "")).strip()
        if name not in roster_set or name in used_names:
            continue
        if model not in pool_set:
            continue
        if not pov:
            continue
        clean.append({"name": name, "pov": pov, "model": model})
        used_names.add(name)
        if len(clean) == council_size:
            break

    if not clean:
        # Every casting model either errored or returned a cast with no usable
        # Jedi (empty, all unknown names, all invalid models). Raise instead of
        # silently fabricating a full cast — backfill belongs to partial
        # results, not to systemic outages or universally broken outputs.
        raise ToolError(
            "Jedi Council casting failed: no casting model produced a usable Jedi.",
            tool_name="jedi_council",
            details={"last_error": redact_text(str(last_error), max_chars=240)} if last_error else None,
            error_type="CASTING_EXHAUSTED",
        )

    if len(clean) < council_size:
        # Partial cast — the LLM returned fewer valid Jedi than we asked for
        # (e.g. picked an unknown name, repeated one, dropped a model id).
        # Backfill from roster/pool deterministically so the council always
        # convenes at the requested size, cycling through POV_EXAMPLES and
        # MODEL_POOL by index.
        remaining_names = [n for n in JEDI_ROSTER if n not in used_names]
        for i, name in enumerate(remaining_names):
            if len(clean) >= council_size:
                break
            clean.append(
                {
                    "name": name,
                    "pov": POV_EXAMPLES[i % len(POV_EXAMPLES)],
                    "model": MODEL_POOL[i % len(MODEL_POOL)],
                }
            )

    return clean


def _extract_jedi_text_from_end_event(end_event: Any) -> str:
    """Pull the Jedi's contribution out of the sub-agent's END event content."""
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


def _build_jedi_fallback_chain(primary_model: str) -> list[str]:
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


async def _run_jedi_turn_with_model(
    model: str,
    message: str,
    conversation_id: str | None,
    message_id: str | None,
    parent_call_id: str | None,
    cancellation_token: asyncio.Event | None,
) -> tuple[str, Exception | None]:
    """One attempt at a Jedi turn with a specific model.

    Returns ``(text, error)``. ``text`` is non-empty on success, empty on failure.
    ``error`` is set when the attempt failed (either via exception during
    iteration or via an ``EventType.ERROR`` event surfaced by the sub-agent).

    ``cancellation_token`` is the parent's token (from the framework kwargs the
    tool runner injects). Forwarding it into ``execute_as_tool`` ensures a root
    ``cancel_call`` propagates into each Jedi sub-agent's ``_do`` loop instead
    of letting the debate run to completion on a cancelled session.
    """
    debater = JediAgent()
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

    text = _extract_jedi_text_from_end_event(final_end_event) if final_end_event else ""
    if not text and accumulated_text:
        text = accumulated_text.strip()
    return text, None


async def _run_jedi_turn(
    jedi: dict[str, str],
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
    """Invoke JediAgent for a single Jedi's turn, falling back across models on failure."""
    message = build_debater_user_prompt(
        question=question,
        cast=cast,
        transcript=transcript,
        round_num=round_num,
        total_rounds=total_rounds,
    )
    # Prepend the per-Jedi persona so each invocation carries a distinct voice
    # even though the base role on JediAgent is shared.
    message = f"YOU ARE {jedi['name']}.\nYOUR POV: {jedi['pov']}\n\n{message}"

    chain = _build_jedi_fallback_chain(jedi["model"])
    last_error: Exception | None = None
    for attempt_model in chain:
        text, error = await _run_jedi_turn_with_model(
            model=attempt_model,
            message=message,
            conversation_id=conversation_id,
            message_id=message_id,
            parent_call_id=parent_call_id,
            cancellation_token=cancellation_token,
        )
        if text:
            if attempt_model != jedi["model"]:
                logger.info(
                    "Jedi turn succeeded with fallback model",
                    event="jedi_council.debater_fallback_success",
                    data={
                        "jedi": jedi["name"],
                        "primary_model": jedi["model"],
                        "fallback_model": attempt_model,
                        "round": round_num,
                    },
                )
            return text
        last_error = error
        logger.warning(
            "Jedi turn failed; trying next model in chain",
            event="jedi_council.debater_retry",
            data={
                "jedi": jedi["name"],
                "model": attempt_model,
                "round": round_num,
                "error": redact_text(str(error), max_chars=240) if error else "empty_response",
            },
        )

    logger.warning(
        "Jedi turn exhausted all fallback models",
        event="jedi_council.debater_exhausted",
        data={
            "jedi": jedi["name"],
            "primary_model": jedi["model"],
            "round": round_num,
            "error": redact_text(str(last_error), max_chars=240) if last_error else "empty_response",
        },
    )
    return random.choice(JEDI_ABSENT_LINES).format(name=jedi["name"])


async def _stream_synthesis(
    llm_service: Any,
    question: str,
    cast: list[dict[str, str]],
    transcript: list[dict[str, Any]],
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
    prompt = build_synthesis_prompt(question, cast, transcript)
    messages = [{"role": "user", "content": prompt}]

    synthesis_text = ""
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
            logger.warning(
                "Jedi Council synthesis attempt failed; trying next model",
                event="jedi_council.synthesis_retry",
                data={"model": model, "error": redact_text(str(e), max_chars=240)},
            )
            continue

    if last_error is not None and not synthesis_text:
        # Every synthesis model failed before producing a single token. Raise
        # so the tool surfaces a real error instead of returning a canned
        # "could not converge" string the caller can't distinguish from a
        # successful synthesis. Partial streams (synthesis_text non-empty)
        # are still persisted below.
        raise ToolError(
            "Jedi Council synthesis failed: every synthesis model errored.",
            tool_name="jedi_council",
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


@tool(
    agent=["MainAgent"],
    name="jedi_council",
    label="Convene the Jedi Council",
    description=(
        "Convene a council of diverse LLMs (each with its own persona, model, and "
        "read-only tool access) to debate an open-ended question and return a "
        "synthesized answer. Use for judgment-heavy questions where a single "
        "perspective is insufficient — strategy, tradeoffs, ambiguous classifications, "
        "recommendations, contested calls. Do NOT use for factual lookups, "
        "simple arithmetic, or questions with a clear one-line answer."
    ),
    tags=["reasoning", "multi-llm", "debate", "deliberation"],
    group="Reasoning",
    icon="chats",
    show_in_panel=True,
    timeout=900,
)
async def jedi_council(
    question: str,
    council_size: CouncilSize = 3,
    rounds: RoundCount = 3,
    **kwargs: Any,
) -> AsyncGenerator[dict[str, Any] | ArtifactProgress, None]:
    """
    Convene the Jedi Council to deliberate on a question.

    Args:
        question: The question or decision to deliberate. Phrase it the way you
            want the Council to consider it — they see this verbatim.
        council_size: How many Jedi to convene. Must be between 2 and 5. Default 3.
        rounds: How many debate rounds. Must be between 1 and 4. Default 3. Each
            round, each Jedi speaks once, in order. The final round nudges
            them toward convergence.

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

    conversation_id = kwargs.get("conversation_id")
    message_id = kwargs.get("message_id")
    parent_call_id = kwargs.get("call_id")
    tenant_id = kwargs.get("tenant_id")
    # Parent's cancellation token (injected by the framework's tool runner) so
    # cancelling the root call propagates into each Jedi sub-agent's loop.
    cancellation_token = kwargs.get("cancellation_token")

    if not conversation_id or not message_id:
        raise ValueError("jedi_council requires conversation_id and message_id to persist the artifact")

    llm_service = ServiceRegistry.get("llm_service")

    # --- 0. Create the artifact up front so the sidebar opens early ----------
    artifact = await _create_initial_artifact(conversation_id, message_id, question)
    artifact_id = artifact.id
    # Keep a local mirror of content to avoid round-tripping through the DB
    # for every update; we write to ArtifactService and reflect the same data
    # in-memory here so subsequent updates can build on it.
    content: dict[str, Any] = {
        "question": question,
        "phase": "casting",
        "status_label": CASTING_STATUS,
        "cast": [],
        "turns": [],
        "synthesis": None,
    }
    try:
        yield _jedi_result_delta(
            artifact_id,
            content,
            artifact=artifact,
            state={"stream_status": "in_progress"},
            conversation_id=conversation_id,
        )
        yield _jedi_progress(
            artifact_id,
            "casting",
            status_label=content["status_label"],
        )

        # --- 1. Cast the council --------------------------------------------
        cast = await _cast_council(llm_service, question, council_size, tenant_id)
        if not cast:
            raise ValueError("casting produced an empty cast")

        content["cast"] = cast
        content["phase"] = "cast_assembled"
        content["status_label"] = CAST_ASSEMBLED_TEMPLATE.format(names=", ".join(j["name"] for j in cast))
        artifact = await _update_artifact(artifact_id, content, message_id)
        yield _jedi_result_delta(
            artifact_id,
            content,
            artifact=artifact,
            state={"stream_status": "in_progress"},
            conversation_id=conversation_id,
        )
        yield _jedi_progress(
            artifact_id,
            "cast_assembled",
            cast=[j["name"] for j in cast],
            status_label=content["status_label"],
        )

        # --- 2. Debate rounds (sequential within round) ---------------------
        for r in range(1, rounds + 1):
            content["phase"] = f"round_{r}"
            content["status_label"] = _round_status(r, rounds)
            artifact = await _update_artifact(artifact_id, content, message_id)
            yield _jedi_result_delta(
                artifact_id,
                content,
                artifact=artifact,
                state={"stream_status": "executing"},
                conversation_id=conversation_id,
            )
            yield _jedi_progress(
                artifact_id,
                f"round_{r}_start",
                round=r,
                rounds=rounds,
                completed_turns=_completed_turn_count(content["turns"]),
                total_turns=len(cast) * rounds,
                status_label=content["status_label"],
            )

            for jedi in cast:
                # Append an in-flight turn placeholder so the UI can show a
                # streaming card for this Jedi before any text exists.
                content["turns"].append(
                    {
                        "round": r,
                        "jedi": jedi["name"],
                        "pov": jedi["pov"],
                        "model": jedi["model"],
                        "argument": "",
                        "streaming": True,
                    }
                )
                content["status_label"] = JEDI_SPEAKING_TEMPLATE.format(name=jedi["name"])
                artifact = await _update_artifact(artifact_id, content, message_id)
                yield _jedi_result_delta(
                    artifact_id,
                    content,
                    artifact=artifact,
                    state={"stream_status": "executing"},
                    conversation_id=conversation_id,
                )
                yield _jedi_progress(
                    artifact_id,
                    f"round_{r}_turn",
                    round=r,
                    rounds=rounds,
                    speaker=jedi["name"],
                    model=jedi["model"],
                    completed_turns=_completed_turn_count(content["turns"]),
                    total_turns=len(cast) * rounds,
                    status_label=content["status_label"],
                )

                argument = await _run_jedi_turn(
                    jedi=jedi,
                    question=question,
                    cast=cast,
                    transcript=_finalized_transcript(content["turns"][:-1]),
                    round_num=r,
                    total_rounds=rounds,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    parent_call_id=parent_call_id,
                    cancellation_token=cancellation_token,
                )

                content["turns"][-1]["argument"] = argument
                content["turns"][-1]["streaming"] = False
                artifact = await _update_artifact(artifact_id, content, message_id)
                yield _jedi_result_delta(
                    artifact_id,
                    content,
                    artifact=artifact,
                    state={"stream_status": "executing"},
                    conversation_id=conversation_id,
                )
                yield _jedi_progress(
                    artifact_id,
                    f"round_{r}_turn_done",
                    round=r,
                    rounds=rounds,
                    speaker=jedi["name"],
                    completed_turns=_completed_turn_count(content["turns"]),
                    total_turns=len(cast) * rounds,
                    status_label=content["status_label"],
                )

        # --- 3. Synthesis ---------------------------------------------------
        content["phase"] = "synthesizing"
        content["status_label"] = SYNTHESIS_STATUS
        artifact = await _update_artifact(artifact_id, content, message_id)
        yield _jedi_result_delta(
            artifact_id,
            content,
            artifact=artifact,
            state={"stream_status": "executing"},
            conversation_id=conversation_id,
        )
        yield _jedi_progress(
            artifact_id,
            "synthesizing",
            completed_turns=_completed_turn_count(content["turns"]),
            total_turns=len(cast) * rounds,
            status_label=content["status_label"],
        )

        synthesis_text = ""
        async for update in _stream_synthesis(
            llm_service=llm_service,
            question=question,
            cast=cast,
            transcript=_finalized_transcript(content["turns"]),
            tenant_id=tenant_id,
            artifact_id=artifact_id,
            message_id=message_id,
            artifact_content=content,
        ):
            if "synthesis_text" in update:
                synthesis_text = update["synthesis_text"]
            yield _jedi_result_delta(
                artifact_id,
                content,
                artifact=update.get("artifact"),
                state={"stream_status": "executing"},
                conversation_id=conversation_id,
                synthesis_chars=update.get("synthesis_chars", len(synthesis_text)),
            )
            yield _jedi_progress(
                artifact_id,
                "synthesizing",
                synthesis_chars=update.get("synthesis_chars", len(synthesis_text)),
                completed_turns=_completed_turn_count(content["turns"]),
                total_turns=len(cast) * rounds,
                status_label=content["status_label"],
            )

        # --- 4. Mark complete -----------------------------------------------
        content["phase"] = "complete"
        content["status_label"] = COMPLETE_STATUS
        content["synthesis"] = synthesis_text
        artifact = await _mark_complete(artifact_id, content, message_id)
        yield _jedi_result_delta(
            artifact_id,
            content,
            artifact=artifact,
            state={"stream_status": "complete"},
            conversation_id=conversation_id,
        )
        yield _jedi_progress(
            artifact_id,
            "complete",
            answer_chars=len(synthesis_text),
            status_label=COMPLETE_STATUS,
        )

    except (asyncio.CancelledError, OperationCancelled, GeneratorExit):
        await _mark_cancelled(artifact_id, message_id, content)
        raise
    except Exception as e:  # noqa: BLE001 — top-level tool handler, surface cleanly
        safe_error = redact_text(str(e))
        logger.error(
            "Jedi Council failed",
            event="jedi_council.failed",
            data={"error": safe_error, "artifact_id": artifact_id},
            exc_info=True,
        )
        artifact = await _mark_error(artifact_id, message_id, safe_error, content)
        yield _jedi_result_delta(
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
            "type": "jedi_council_error",
            "artifact_id": artifact_id,
            "artifact_type": _ARTIFACT_TYPE,
            "error": safe_error,
            "answer": (
                "The Jedi Council could not complete its deliberation. "
                f"Partial transcript available in the panel. Error: {safe_error}"
            ),
        }
        return

    # --- 5. Tool result for the parent agent --------------------------------
    # ``artifact_type`` is included so the frontend's tool result card can
    # render the re-open chip on a fresh page load, before the artifact store
    # has been populated by a live fetch.
    yield {
        "type": "jedi_council_result",
        "artifact_id": artifact_id,
        "artifact_type": _ARTIFACT_TYPE,
        "answer": synthesis_text,
        "cast": [j["name"] for j in cast],
        "rounds_run": rounds,
    }
