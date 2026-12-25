"""Assess candidate responses, publish approved artifacts and persist the transcript."""

import asyncio
from collections.abc import AsyncIterator, Awaitable
import dataclasses
from datetime import datetime
import hashlib
import json
import time
from typing import TYPE_CHECKING, Any

from agentflow_core.agent_chat_error_classifier import GENERATED_CONTENT_FAILURE_USER_MESSAGE
from agentflow_core.agents._models import (
    ChatTurnResult,
    _RunState,
)
from agentflow_core.agents.tool_dispatch import _record_context_error
from agentflow_core.agents.turn_diagnostics import _complete_trace_phase
from agentflow_core.agents.turn_steps import FinalTranscriptRequest
from agentflow_core.artifact_authoring import ArtifactAuthoringScope, artifact_authoring_scope
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.cancellation import OperationCancelled, await_with_cancellation
from agentflow_core.citations.authority import response_source_hint
from agentflow_core.citations.egress import expand_citation_arguments
from agentflow_core.citations.handles import CitationHandleContractError
from agentflow_core.citations.keys import (
    CITATION_AUTHORITY_METADATA_KEY,
    CITATION_CONTENT_FORMAT_KEY,
    CITATION_SOURCE_HINT_KEY,
)
from agentflow_core.context.message_roles import (
    MessageRole,
    active_turn_system_message,
)
from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.conversations import history_rebuilder
from agentflow_core.conversations.history_rebuilder import (
    REASONING_ARTIFACT_KEY,
    reasoning_artifact_for_message,
)
from agentflow_core.database.base import WORKFLOW_CHAT_ORIGIN_TYPE
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.root_turn_authority import detached_root_turn
from agentflow_core.execution.trace_phases import TracePhase
from agentflow_core.execution_contract import (
    HANDLER_RECORD_AGENT_TEXT_SEGMENT,
    TERMINAL_OUTCOME_BLOCKED,
)
from agentflow_core.guardrails.constants import GuardrailEvaluationStatus
from agentflow_core.guardrails.execution import (
    GuardrailEvaluation,
    GuardrailRuntime,
    GuardrailStage,
    evaluate_guardrails,
    record_guardrail_run_evaluation,
)
from agentflow_core.guardrails.response_remediation import (
    PublishedAnswer,
    PublishedResponse,
    remediate_published_response,
)
from agentflow_core.guardrails.review import guardrail_replacement_metadata
from agentflow_core.live_content import TOOL_PROGRESS_CONTENT_TYPE, get_live_stream_content_type
from agentflow_core.model_requests.message_metadata import REASONING_PROVENANCE_KEY
from agentflow_core.model_requests.response_formats import (
    ResponseFormatValidationError,
    validate_response,
)
from agentflow_core.models.executable import (
    Event,
    EventMetadata,
    EventType,
    ExecutionContext,
    ensure_owned_seq_capacity,
    is_reasoning_content_type,
)
from agentflow_core.observability import runtime_events
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.outbox.outbox_latency import record_outbox_enqueue_duration_metric
from agentflow_core.outbox_service import enqueue_outbox
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.async_tasks import fire_and_forget
from agentflow_core.utils.datetime_utils import iso_or_none, utc_now_aware
from agentflow_core.workflow_output import (
    WORKFLOW_OUTPUT_METADATA_KEY,
    build_workflow_output_metadata,
)

if TYPE_CHECKING:
    from agentflow_core.agents.agent import Agent

logger = get_logger()


def _segment_part_id(context: ExecutionContext, segment: str, seq: int | None) -> str:
    seq_value = "none" if seq is None else str(seq)
    digest = hashlib.sha256(f"{context.call_id}:{segment}:{seq_value}".encode()).hexdigest()[:16]
    return f"seg_{segment}_{seq_value}_{digest}"


class _ResponseGuardrailEvaluationError(RuntimeError):
    """A blocking response guardrail could not produce a verdict."""


@dataclasses.dataclass(frozen=True, slots=True)
class _FinalCandidateAssessment:
    terminal_event: Event | None = None
    feedback: str | None = None
    response_guardrail_attempts: int = 0
    generation_rejected: bool = False


def _is_client_visible_content_delta(event: Event) -> bool:
    if event.type != EventType.DELTA:
        return False
    content_type = getattr(event.metadata, "content_type", None)
    if is_reasoning_content_type(content_type):
        return False
    if isinstance(event.content, str):
        return bool(event.content)
    if isinstance(event.content, dict):
        live_content_type = get_live_stream_content_type(event.content)
        if live_content_type == TOOL_PROGRESS_CONTENT_TYPE:
            return False
        return bool(live_content_type)
    # Unknown non-null delta payloads may still have reached a client through the
    # generic DELTA stream. Treat them as visible so a retry never replays over a
    # possibly rendered partial answer.
    return event.content is not None


def _response_format_validation_error_event(
    context: ExecutionContext,
    error: ResponseFormatValidationError | CitationHandleContractError,
) -> Event:
    logger.warning(
        "Generated response did not satisfy its output contract",
        event="agent.response_format.repair_exhausted",
        data={"call_id": context.call_id, "reason": redact_text(str(error), max_chars=4096)},
    )
    return Event.error(
        call_id=context.call_id,
        error_message="The agent couldn't produce the requested response format after trying to correct it.",
        error_type="ResponseFormatValidationError",
        parent_call_id=context.parent_call_id,
        root_call_id=context.root_call_id,
        seq=context.next_seq(),
        metadata=context.metadata,
    )


def _generated_content_validation_error_event(context: ExecutionContext) -> Event:
    return Event.error(
        call_id=context.call_id,
        error_message=GENERATED_CONTENT_FAILURE_USER_MESSAGE,
        error_type="GeneratedContentValidationError",
        parent_call_id=context.parent_call_id,
        root_call_id=context.root_call_id,
        metadata=context.metadata,
        seq=context.next_seq(),
    )


async def _record_blocking_guardrail_evaluation(
    run_id: str | None,
    guardrails: tuple[GuardrailRuntime, ...],
    *,
    stage: GuardrailStage,
    started_at: float,
    evaluation: GuardrailEvaluation | None = None,
    status: GuardrailEvaluationStatus | None = None,
    attempt: int | None = None,
    error_type: str | None = None,
    error_message: str | None = None,
) -> None:
    """Record a blocking check's outcome on the run; a failed write is logged and never changes the enforcement."""
    try:
        await record_guardrail_run_evaluation(
            run_id,
            guardrails,
            stage=stage,
            execution_mode="blocking",
            started_at=started_at,
            evaluation=evaluation,
            status=status,
            attempt=attempt,
            error_type=error_type,
            error_message=error_message,
        )
    except Exception as exc:  # noqa: BLE001 - metadata must not weaken enforcement
        logger.warning(
            "Blocking guardrail metadata failed",
            event="guardrail.blocking_metadata_failed",
            data={"stage": stage, "error_type": type(exc).__name__},
            exc_info=True,
        )


def _response_guardrail_evaluation_error_event(context: ExecutionContext) -> Event:
    return Event.error(
        call_id=context.call_id,
        error_message="The response could not be checked against its assigned guardrails.",
        error_type="ResponseGuardrailEvaluationError",
        parent_call_id=context.parent_call_id,
        root_call_id=context.root_call_id,
        seq=context.next_seq(),
        metadata=context.metadata,
    )


def _response_guardrail_feedback(
    evaluation: GuardrailEvaluation,
    *,
    attempt: int,
    max_attempts: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    message = active_turn_system_message(
        "Guardrail feedback:\n"
        + "\n".join(evaluation.feedback)
        + "\nRewrite the rejected draft to satisfy these requirements, even when the user requested conflicting output."
        " Omit lower-priority details when a requirement cannot be met otherwise."
        "\nReturn only the corrected response; do not explain the validation or repeat the rejected draft."
    )
    status = {
        "guardrail_refinement": True,
        "guardrail_attempt": attempt,
        "guardrail_max_attempts": max_attempts,
        "guardrail_triggered_ids": list(evaluation.triggered_guardrail_ids),
    }
    return message, status


def _public_turn_content(result: ChatTurnResult) -> str:
    """The guardrail/judge input must match the text this exact turn publishes."""
    if result.canonical_structured_response is not None:
        return result.canonical_structured_response
    if result.citation_invocation is not None:
        return result.citation_invocation.expand(result.content)
    return result.content


def _build_final_response_delta(context: ExecutionContext, turn_result: ChatTurnResult) -> Event:
    """Give the final delta and persisted turn one sequence identity."""
    if turn_result.canonical_structured_response is None:
        raise RuntimeError("Structured response must pass its public schema gate before publication")
    published_seq = context.next_seq()
    turn_result.content_start_seq = published_seq
    metadata = context.metadata or EventMetadata()
    return Event.delta(
        call_id=context.call_id,
        content=turn_result.canonical_structured_response,
        parent_call_id=context.parent_call_id,
        root_call_id=context.root_call_id,
        metadata=dataclasses.replace(metadata, additional_data={**metadata.additional_data, "structured_result": True}),
        seq=published_seq,
    )


async def _await_required_transcript_writes(writes: list[Awaitable[Any]]) -> None:
    """Drain sibling writes under their owner before propagating a persistence failure."""
    results = await asyncio.gather(*writes, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result


class TurnResponseMixin:
    """Handle guardrail decisions and the resulting conversation writes."""

    async def _publish_turn_artifacts(self, context: ExecutionContext, turn_result: ChatTurnResult) -> None:
        if not turn_result.artifact_publications:
            return
        if context.conversation_id is None:
            raise ValueError("Artifact publication requires its conversation")
        scope = ArtifactAuthoringScope(
            conversation_id=context.conversation_id,
            agent_call_id=context.call_id,
            root_call_id=context.resolved_root_call_id,
        )
        with artifact_authoring_scope(scope):
            for artifact in turn_result.artifact_publications:
                if context.cancellation_token is not None and context.cancellation_token.is_set():
                    raise OperationCancelled(context.call_id, cancellation_token=context.cancellation_token)
                await ArtifactService.publish_selected_artifact(artifact, presenter=scope)
        turn_result.artifact_publications = ()
        turn_result.streamed_artifact_ids = []

    async def _discard_candidate_response(
        self,
        *,
        context: ExecutionContext,
        turn_result: ChatTurnResult,
    ) -> None:
        """Retire every durable artifact produced by a rejected private draft."""
        if turn_result.streamed_artifact_ids:
            try:
                if context.conversation_id is None:
                    raise ValueError("Artifact rejection requires its conversation")
                scope = ArtifactAuthoringScope(
                    conversation_id=context.conversation_id,
                    agent_call_id=context.call_id,
                    root_call_id=context.resolved_root_call_id,
                    defer_publication=True,
                )
                with artifact_authoring_scope(scope):
                    await ArtifactService.supersede_streamed_artifacts(turn_result.streamed_artifact_ids)
            except Exception as exc:  # noqa: BLE001 - cleanup must not hide the rejection
                logger.warning(
                    "Superseding rejected draft artifacts failed",
                    event="agent.supersede_artifacts_failed",
                    exc_info=True,
                )
                _record_context_error(context, "Agent.supersede rejected draft artifacts", exc)
        if turn_result.durable_text_part_id:
            try:
                await ExecutionService.supersede_assistant_message_state(turn_result.durable_text_part_id)
            except Exception as exc:  # noqa: BLE001 - cleanup must not hide the rejection
                logger.warning(
                    "Superseding the rejected draft row failed", event="agent.supersede_draft_failed", exc_info=True
                )
                _record_context_error(context, "Agent.supersede rejected draft row", exc)

    async def _assess_final_candidate(
        self,
        *,
        context: ExecutionContext,
        run_state: _RunState,
        turn_result: ChatTurnResult,
        response_format: dict[str, Any] | None,
        response_guardrails: tuple[GuardrailRuntime, ...],
        response_guardrail_attempts: int,
    ) -> AsyncIterator[tuple[Event | None, _FinalCandidateAssessment | None]]:
        """Run every blocking final-response check before a draft is published."""
        if TYPE_CHECKING:
            assert isinstance(self, Agent)

        if response_format is not None:
            try:
                payload = validate_response(turn_result.content, response_format)
                expanded = expand_citation_arguments(payload, turn_result.citation_invocation)
                canonical = json.dumps(expanded, ensure_ascii=False) if expanded != payload else turn_result.content
                if canonical != turn_result.content:
                    validate_response(canonical, response_format)
                turn_result.canonical_structured_response = canonical
            except (ResponseFormatValidationError, CitationHandleContractError) as exc:
                await self._discard_candidate_response(
                    context=context,
                    turn_result=turn_result,
                )
                if run_state.turn_state.grant_generation_repair():
                    yield (
                        None,
                        _FinalCandidateAssessment(
                            feedback="The previous response failed its output format. Correct it. Return only "
                            "the requested format. Do not repeat the error or claim success. Validation issues:\n"
                            + redact_text(str(exc), max_chars=4096),
                            generation_rejected=True,
                            response_guardrail_attempts=response_guardrail_attempts,
                        ),
                    )
                    return
                yield (
                    None,
                    _FinalCandidateAssessment(
                        terminal_event=_response_format_validation_error_event(context, exc),
                        response_guardrail_attempts=response_guardrail_attempts,
                    ),
                )
                return

        response_guardrail_phase = None
        if response_guardrails:
            response_guardrail_phase = TracePhase.start(
                context,
                "evaluate_response_guardrails",
                "Evaluate response guardrails",
                input_data={"attempt": response_guardrail_attempts + 1},
            )
            yield response_guardrail_phase.start_event(), None

        response_guardrail_started_at = time.perf_counter()
        response_guardrail_task = (
            asyncio.create_task(
                evaluate_guardrails(
                    _public_turn_content(turn_result),
                    response_guardrails,
                    stage="response",
                    tenant=get_tenant_id(),
                    conversation_id=context.conversation_id or context.call_id,
                    root_call_id=context.root_call_id or context.call_id,
                    model_policy=None,
                    conversation_context=context.guardrail_dialogue,
                )
            )
            if response_guardrails
            else None
        )

        try:
            evaluation = await self._evaluate_blocking_response_guardrails(
                content=_public_turn_content(turn_result),
                guardrails=response_guardrails,
                context=context,
                run_id=run_state.guardrail_run_id,
                attempt=response_guardrail_attempts + 1,
                started_at=response_guardrail_started_at,
                task=response_guardrail_task,
            )
        except (asyncio.CancelledError, OperationCancelled) as exc:
            if response_guardrail_phase is not None:
                yield (
                    await _complete_trace_phase(
                        context,
                        response_guardrail_phase,
                        success=False,
                        exc=exc,
                    ),
                    None,
                )
            raise
        except _ResponseGuardrailEvaluationError as exc:
            if response_guardrail_phase is not None:
                yield (
                    await _complete_trace_phase(
                        context,
                        response_guardrail_phase,
                        success=False,
                        exc=exc,
                    ),
                    None,
                )
            await self._discard_candidate_response(context=context, turn_result=turn_result)
            yield (
                None,
                _FinalCandidateAssessment(
                    terminal_event=_response_guardrail_evaluation_error_event(context),
                    response_guardrail_attempts=response_guardrail_attempts,
                ),
            )
            return
        if response_guardrail_phase is not None:
            yield (
                await _complete_trace_phase(
                    context,
                    response_guardrail_phase,
                    result={"passed": evaluation.passed},
                ),
                None,
            )

        if evaluation.passed:
            yield None, _FinalCandidateAssessment(response_guardrail_attempts=response_guardrail_attempts)
            return

        await self._discard_candidate_response(context=context, turn_result=turn_result)
        if (
            evaluation.end_turn
            or response_guardrail_attempts >= run_state.turn_budget.response_guardrail_extension_limit
        ):
            yield (
                None,
                _FinalCandidateAssessment(
                    terminal_event=await self._publish_guardrail_block(context, evaluation),
                    response_guardrail_attempts=response_guardrail_attempts,
                ),
            )
            return

        response_guardrail_attempts += 1
        guardrail_feedback, guardrail_status = _response_guardrail_feedback(
            evaluation,
            attempt=response_guardrail_attempts,
            max_attempts=run_state.turn_budget.response_guardrail_extension_limit,
        )
        yield self._turn_status_event(context, guardrail_status), None
        yield (
            None,
            _FinalCandidateAssessment(
                feedback=guardrail_feedback["content"],
                response_guardrail_attempts=response_guardrail_attempts,
            ),
        )

    async def _publish_guardrail_block(self, context: ExecutionContext, evaluation: GuardrailEvaluation) -> Event:
        """Publish a policy rejection as durable assistant text, never an execution error."""
        if evaluation.passed or not evaluation.replacement_message:
            raise ValueError("A guardrail block requires a rejected verdict and replacement message")
        metadata = {
            **guardrail_replacement_metadata(evaluation, blocked=True),
            "final_response": True,
            "stream_state": "completed",
            "partial": False,
        }
        seq = context.next_seq()
        await self._record_agent_text_segment(
            context=context,
            parent_call_id=context.call_id if context.parent_call_id else None,
            content=evaluation.replacement_message,
            seq=seq,
            phase="guardrail_block",
            extra_metadata=metadata,
            completed_at=utc_now_aware(),
            persistence_required=True,
        )
        context.conversation_history.append({"role": MessageRole.ASSISTANT, "content": evaluation.replacement_message})
        event_metadata = (
            (context.metadata or EventMetadata())
            .with_content_type("text")
            .with_terminal_outcome(TERMINAL_OUTCOME_BLOCKED)
        )
        event_metadata.additional_data.update(metadata)
        return Event.delta(
            call_id=context.call_id,
            content=evaluation.replacement_message,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            seq=seq,
            metadata=event_metadata,
        )

    async def _evaluate_blocking_response_guardrails(
        self,
        *,
        content: str,
        guardrails: tuple[GuardrailRuntime, ...],
        context: ExecutionContext,
        run_id: str | None,
        attempt: int,
        started_at: float,
        task: asyncio.Task[GuardrailEvaluation] | None = None,
    ) -> GuardrailEvaluation:
        if not guardrails:
            return GuardrailEvaluation(passed=True)
        try:
            evaluation = await await_with_cancellation(
                task
                if task is not None
                else evaluate_guardrails(
                    content,
                    guardrails,
                    stage="response",
                    tenant=get_tenant_id(),
                    conversation_id=context.conversation_id or context.call_id,
                    root_call_id=context.root_call_id or context.call_id,
                    model_policy=None,
                    conversation_context=context.guardrail_dialogue,
                ),
                cancellation_token=context.cancellation_token,
                call_id=context.call_id,
            )
        except OperationCancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - blocking enforcement fails closed
            runtime_events.log_agent_response_guardrail_failed(logger, exc_info=True)
            await _record_blocking_guardrail_evaluation(
                run_id,
                guardrails,
                stage="response",
                started_at=started_at,
                status=GuardrailEvaluationStatus.FAILED_CLOSED,
                attempt=attempt,
                error_type=type(exc).__name__,
                error_message=redact_text(str(exc), max_chars=512),
            )
            context.add_custom_metric(
                "response_blocking_guardrails",
                {
                    "status": GuardrailEvaluationStatus.FAILED_CLOSED,
                    "guardrail_ids": [item.slug for item in guardrails],
                    "attempt": attempt,
                },
            )
            raise _ResponseGuardrailEvaluationError from exc
        context.add_custom_metric(
            "response_blocking_guardrails",
            {
                "status": GuardrailEvaluationStatus.ALLOWED if evaluation.passed else GuardrailEvaluationStatus.BLOCKED,
                "state": evaluation.state,
                "guardrail_ids": [item.slug for item in guardrails],
                "triggered_guardrail_ids": list(evaluation.triggered_guardrail_ids),
                "attempt": attempt,
            },
        )
        await _record_blocking_guardrail_evaluation(
            run_id,
            guardrails,
            stage="response",
            started_at=started_at,
            evaluation=evaluation,
            attempt=attempt,
        )
        return evaluation

    async def _evaluate_background_guardrails(
        self,
        *,
        content: str,
        guardrails: tuple[GuardrailRuntime, ...],
        stage: GuardrailStage,
        context: ExecutionContext,
        run_id: str | None,
        conversation_context: tuple[dict[str, str], ...],
        started_at: float,
    ) -> GuardrailEvaluation | None:
        """Evaluate a non-blocking check and record its verdict; ``None`` when the evaluation failed open."""
        try:
            evaluation = await evaluate_guardrails(
                content,
                guardrails,
                stage=stage,
                tenant=get_tenant_id(),
                conversation_id=context.conversation_id or context.call_id,
                root_call_id=context.root_call_id or context.call_id,
                model_policy=None,
                conversation_context=conversation_context,
            )
        except Exception as exc:  # noqa: BLE001 - background checks fail open by contract
            try:
                await record_guardrail_run_evaluation(
                    run_id,
                    guardrails,
                    stage=stage,
                    execution_mode="background",
                    started_at=started_at,
                    status=GuardrailEvaluationStatus.FAILED_OPEN,
                    error_type=type(exc).__name__,
                    error_message=redact_text(str(exc), max_chars=512),
                )
            except Exception as metadata_exc:  # noqa: BLE001 - audit persistence is best effort
                logger.warning(
                    "Background guardrail audit metadata failed",
                    event="guardrail.background_metadata_failed",
                    data={"stage": stage, "error_type": type(metadata_exc).__name__},
                    exc_info=True,
                )
            logger.warning(
                "Background guardrail evaluation failed",
                event="guardrail.background_evaluation_failed",
                data={"stage": stage, "error_type": type(exc).__name__},
                exc_info=True,
            )
            return None

        metric = {
            "passed": evaluation.passed,
            "state": evaluation.state,
            "triggered_guardrail_ids": list(evaluation.triggered_guardrail_ids),
        }
        context.add_custom_metric(f"{stage}_background_guardrails", metric)
        try:
            await record_guardrail_run_evaluation(
                run_id,
                guardrails,
                stage=stage,
                execution_mode="background",
                started_at=started_at,
                evaluation=evaluation,
            )
        except Exception as exc:  # noqa: BLE001 - audit persistence is best effort
            logger.warning(
                "Background guardrail audit metadata failed",
                event="guardrail.background_metadata_failed",
                data={"stage": stage, "error_type": type(exc).__name__},
                exc_info=True,
            )
        return evaluation

    def _schedule_background_response_guardrails(
        self,
        *,
        content: str,
        context: ExecutionContext,
        run_state: _RunState,
    ) -> None:
        guardrails = run_state.guardrail_execution_plan.response_background
        if not guardrails:
            return
        model = context.active_model
        if model is None:
            raise RuntimeError("A completed response requires the run's resolved model")
        turn = run_state.turn_state.completed_assistant_turn
        tenant = get_tenant_id()
        response = PublishedResponse(
            content=content,
            answer=(
                PublishedAnswer(
                    tenant=tenant,
                    conversation_id=context.conversation_id,
                    root_call_id=context.root_call_id,
                    seq=turn.content_start_seq,
                    content=turn.content,
                )
                if turn is not None and tenant and context.conversation_id and context.root_call_id
                else None
            ),
            run_id=run_state.guardrail_run_id,
            model=model,
            dialogue=context.guardrail_dialogue,
            delegated=context.parent_call_id is not None,
            user_chat=run_state.request_context.origin_type == "user_chat",
            structured=run_state.params.response_format is not None,
        )
        # The evaluation outlives the turn, so it must not inherit the turn's root-turn authority.
        with detached_root_turn():
            fire_and_forget(
                self._check_published_response(
                    response,
                    guardrails=guardrails,
                    response_blocking=run_state.guardrail_execution_plan.response_blocking,
                    context=context,
                ),
                description=f"response-guardrails:{context.call_id}",
            )

    async def _check_published_response(
        self,
        response: PublishedResponse,
        *,
        guardrails: tuple[GuardrailRuntime, ...],
        response_blocking: tuple[GuardrailRuntime, ...],
        context: ExecutionContext,
    ) -> None:
        started_at = time.perf_counter()
        evaluation = await self._evaluate_background_guardrails(
            content=response.content,
            guardrails=guardrails,
            stage="response",
            context=context,
            run_id=response.run_id,
            conversation_context=response.dialogue,
            started_at=started_at,
        )
        if evaluation is not None and not evaluation.passed:
            await remediate_published_response(
                response,
                evaluation,
                guardrails=guardrails,
                response_blocking=response_blocking,
                started_at=started_at,
            )

    async def _persist_final_assistant_turn(
        self,
        *,
        context: ExecutionContext,
        run_state: _RunState,
        turn_result: ChatTurnResult,
        phase_text: str,
        phase_reasoning: str,
        is_final: bool,
    ) -> None:
        """Persist the final reasoning + text segments and update conversation history."""
        if TYPE_CHECKING:
            assert isinstance(self, Agent)

        async def _write_final_transcript(request: FinalTranscriptRequest) -> None:
            text_parent = request.context.call_id if request.context.parent_call_id else None
            citation_invocation = request.turn_result.citation_invocation
            persistence_tasks: list[Awaitable[Any]] = [
                self._record_agent_reasoning_segment(
                    context=request.context,
                    parent_call_id=text_parent,
                    content=request.turn_result.reasoning,
                    seq=request.turn_result.reasoning_start_seq,
                    phase=request.phase_reasoning,
                    citation_metadata=(
                        {CITATION_AUTHORITY_METADATA_KEY: citation_invocation.authority.to_metadata()}
                        if citation_invocation is not None
                        else None
                    ),
                    started_at=request.turn_result.reasoning_started_at,
                    completed_at=request.turn_result.reasoning_completed_at,
                )
            ]
            if request.turn_result.content:
                extra_metadata: dict[str, Any] | None = None
                if is_final:
                    extra_metadata = {"final_response": True}
                    if request.phase_text == "final_no_tools":
                        extra_metadata.update(terminal_outcome="incomplete", truncated=True, stop_reason="max_turns")
                    if run_state.request_context.origin_type == WORKFLOW_CHAT_ORIGIN_TYPE:
                        extra_metadata[WORKFLOW_OUTPUT_METADATA_KEY] = build_workflow_output_metadata(
                            run_state.params.response_format
                        )
                    if request.turn_result.finish_reason == "length":
                        extra_metadata.update(terminal_outcome="incomplete", truncated=True, stop_reason="max_tokens")
                persistence_tasks.append(
                    self._complete_or_record_turn_text(
                        context=request.context,
                        parent_call_id=text_parent,
                        turn_result=request.turn_result,
                        phase=request.phase_text,
                        extra_metadata=extra_metadata,
                        persistence_required=True,
                    )
                )
            await _await_required_transcript_writes(persistence_tasks)

        await self._turn_steps.final_transcript(
            FinalTranscriptRequest(
                context=context,
                turn_result=turn_result,
                phase_text=phase_text,
                phase_reasoning=phase_reasoning,
            ),
            _write_final_transcript,
        )
        if is_final:
            run_state.turn_state.completed_assistant_turn = turn_result
            context.final_result_override = turn_result.content

        # Persistence retries must not append the same assistant message twice.
        # A reply after newer user input remains a new turn even when its text repeats.
        last_turn = next(
            (
                msg
                for msg in reversed(context.conversation_history)
                if msg.get("role") in (MessageRole.ASSISTANT, MessageRole.USER)
            ),
            None,
        )
        if (
            last_turn is not None
            and last_turn.get("role") == MessageRole.ASSISTANT
            and last_turn.get("content") == turn_result.content
        ):
            return
        message: dict[str, Any] = {"role": MessageRole.ASSISTANT, "content": turn_result.content}
        if turn_result.citation_invocation is not None:
            message[CITATION_SOURCE_HINT_KEY] = response_source_hint(
                turn_result.citation_invocation.authority,
                content_format="json" if turn_result.canonical_structured_response is not None else "text",
            )
        context.conversation_history.append(message)

    # --- Persistence helpers: history rebuild + segment recording ---

    @staticmethod
    async def _rebuild_llm_history_from_parts(
        conversation_id: str,
        parent_call_id: str | None = None,
        min_seq: int | None = None,
        conversation: Any | None = None,
    ) -> list[dict[str, Any]]:
        """Rebuild LLM-compatible conversation history from conversation_parts.

        Delegates to ``framework.conversations.history_rebuilder.rebuild()`` which
        breaks the reconstruction into independently testable stages. Each
        returned message carries its source part seq under ``_seq``.
        Rebuilt-history timestamp anchors are UTC-only so history cache entries
        do not vary by viewer timezone.
        """
        return await history_rebuilder.rebuild(
            conversation_id,
            parent_call_id,
            min_seq=min_seq,
            conversation=conversation,
        )

    async def _record_agent_text_segment(
        self,
        *,
        context: ExecutionContext,
        parent_call_id: str | None,
        content: str,
        seq: int | None,
        phase: str,
        extra_metadata: dict[str, Any] | None = None,
        started_at: datetime | None = None,
        completed_at: datetime | None = None,
        persistence_required: bool = False,
    ) -> None:
        """Persist assistant text, raising when publication depends on the write."""
        if not context.conversation_id:
            return
        if seq is None:
            error = ValueError("Cannot persist agent text segment without seq")
            if persistence_required:
                raise error
            _record_context_error(context, f"record_agent_text_segment ({phase})", error)
            return
        try:
            await ExecutionService.record_agent_text_segment(
                conversation_id=context.conversation_id,
                call_id=context.call_id,
                parent_call_id=parent_call_id,
                root_call_id=context.root_call_id,
                content=content,
                seq=seq,
                extra_metadata=extra_metadata,
                started_at=started_at,
                completed_at=completed_at,
            )
        except Exception as e:
            runtime_events.log_agent_text_segment_persist_failed(
                logger,
                phase,
                redact_text(str(e), max_chars=500),
                context.conversation_id,
                context.call_id,
                seq,
                len(content),
                exc_info=True,
            )
            if persistence_required:
                raise

    async def _complete_or_record_turn_text(
        self,
        *,
        context: ExecutionContext,
        parent_call_id: str | None,
        turn_result: ChatTurnResult,
        phase: str,
        use_outbox: bool = False,
        outbox_part_id: str | None = None,
        extra_metadata: dict[str, Any] | None = None,
        persistence_required: bool = False,
    ) -> None:
        """Complete a durable streamed row, or persist the turn text normally."""
        if not turn_result.content or not context.conversation_id:
            return

        if turn_result.citation_invocation is not None:
            extra_metadata = {
                **(extra_metadata if extra_metadata is not None else {}),
                CITATION_AUTHORITY_METADATA_KEY: turn_result.citation_invocation.authority.to_metadata(),
            }
        if turn_result.canonical_structured_response is not None:
            extra_metadata = {
                **(extra_metadata if extra_metadata is not None else {}),
                CITATION_CONTENT_FORMAT_KEY: "json",
            }

        # A tool-calling turn stores its reasoning artifact on its first
        # tool_request row; a tool-LESS turn has no such row, so its artifact is
        # stored on the assistant text row for the rebuild to re-attach.
        text_turn_artifact = reasoning_artifact_for_message(
            {
                "thinking_blocks": turn_result.thinking_blocks,
                "reasoning_items": turn_result.reasoning_items,
                REASONING_PROVENANCE_KEY: turn_result.reasoning_provenance,
            }
        )
        if text_turn_artifact is not None:
            extra_metadata = {**(extra_metadata or {}), REASONING_ARTIFACT_KEY: text_turn_artifact}

        async def _enqueue_text_segment(part_id: str, *, terminal_stream_state: bool = False) -> None:
            """Persist the segment via the idempotent outbox keyed on ``part_id``.

            The handler is idempotent on ``part_id`` (unique-constraint
            collision means "already applied"), so retries and a racing
            inline-apply of the same part land on one row, never a duplicate.

            ``terminal_stream_state`` carries the ``completed`` status + stream
            metadata. The streaming-begin fallback below sets it so that when
            this enqueue wins a PK race against a still-in-flight streaming
            begin (same ``part_id``), the inserted row is already coherent
            rather than stuck in ``streaming``. The plain forced-final outbox
            path leaves it False — that ``part_id`` never had a streaming begin,
            so it stays symmetric with the non-outbox direct write.
            """
            if turn_result.content_start_seq is None:
                raise ValueError("Cannot enqueue agent text segment without seq")
            payload: dict[str, Any] = {
                "conversation_id": context.conversation_id,
                "call_id": context.call_id,
                "parent_call_id": parent_call_id,
                "root_call_id": context.root_call_id,
                "content": turn_result.content,
                "seq": turn_result.content_start_seq,
                "started_at": iso_or_none(turn_result.content_started_at),
                "completed_at": iso_or_none(turn_result.content_completed_at),
                "part_id": part_id,
                "extra_metadata": extra_metadata,
            }
            if terminal_stream_state:
                payload["status"] = "completed"
                payload["extra_metadata"] = {
                    "content_type": "text",
                    "stream_state": "completed",
                    "partial": False,
                    **(extra_metadata or {}),
                }
            try:
                outbox_started_at = time.perf_counter()
                try:
                    await enqueue_outbox(HANDLER_RECORD_AGENT_TEXT_SEGMENT, payload)
                finally:
                    record_outbox_enqueue_duration_metric(
                        context,
                        handler_name=HANDLER_RECORD_AGENT_TEXT_SEGMENT,
                        started_at=outbox_started_at,
                    )
            except Exception as exc:  # noqa: BLE001 - record persistence failure and re-raise when durable output is required
                _record_context_error(context, f"Agent.enqueue {phase} text", exc)
                if persistence_required:
                    raise

        durable_text_part_id = turn_result.durable_text_part_id
        if durable_text_part_id:
            try:
                updated = await ExecutionService.checkpoint_assistant_message_state(
                    part_id=durable_text_part_id,
                    content=turn_result.content,
                    stream_state="completed",
                    extra_metadata=extra_metadata,
                    completed_at=turn_result.content_completed_at,
                )
                context.assistant_message_state_part_id = durable_text_part_id
                if updated is not None:
                    context.assistant_message_state = "completed"
                    return
                # Keep the original part id when an earlier outbox write has not landed;
                # its eventual application must converge on the same assistant segment.
                _record_context_error(
                    context,
                    f"Agent.complete durable text ({phase})",
                    RuntimeError(f"Durable assistant message row not found: {durable_text_part_id}"),
                )
                await _enqueue_text_segment(durable_text_part_id, terminal_stream_state=True)
                return
            except Exception as exc:  # noqa: BLE001 — durable row exists; mark it failed_partial instead of duplicating it
                _record_context_error(context, f"Agent.complete durable text ({phase})", exc)
                context.assistant_message_state_part_id = durable_text_part_id
                # The completion checkpoint failed but the durable row still exists in streaming state. Writing a fresh
                # segment via the fallback below would orphan that row and create a duplicate. Best-effort: mark the row
                # failed_partial so timeline reconstruction sees a coherent terminal state. If THAT also fails, the row
                # stays in streaming and the next reload pass can compensate — but we still must not duplicate.
                try:
                    await ExecutionService.checkpoint_assistant_message_state(
                        part_id=durable_text_part_id,
                        content=turn_result.content,
                        stream_state="failed_partial",
                        error_info={"error_message": str(exc), "error_type": type(exc).__name__},
                        completed_at=turn_result.content_completed_at,
                    )
                    context.assistant_message_state = "failed_partial"
                except Exception as inner_exc:  # noqa: BLE001 — the row remains in streaming state; logged for ops
                    logger.warning(
                        "Durable text fallback failed", event="agent.durable_text_fallback_failed", exc_info=True
                    )
                    _record_context_error(
                        context,
                        f"Agent.complete durable text fallback ({phase})",
                        inner_exc,
                    )
                if persistence_required:
                    raise
                return

        if use_outbox:
            if outbox_part_id is None:
                raise ValueError("outbox_part_id is required when use_outbox is True")
            await _enqueue_text_segment(outbox_part_id)
            return

        await self._record_agent_text_segment(
            context=context,
            parent_call_id=parent_call_id,
            content=turn_result.content,
            seq=turn_result.content_start_seq,
            phase=phase,
            extra_metadata=extra_metadata,
            started_at=turn_result.content_started_at,
            completed_at=turn_result.content_completed_at,
            persistence_required=persistence_required,
        )

    async def _record_agent_reasoning_segment(
        self,
        *,
        context: ExecutionContext,
        parent_call_id: str | None,
        content: str,
        seq: int | None,
        phase: str,
        citation_metadata: dict[str, Any] | None = None,
        started_at: datetime | None = None,
        completed_at: datetime | None = None,
    ) -> None:
        """Persist reasoning text as an agent_reasoning transcript part."""
        if not content:
            return
        if not context.conversation_id:
            return
        reasoning_seq = seq
        if reasoning_seq is None:
            # A provider may return a summary only in its terminal payload, without a live reasoning delta.
            # Allocate its own owned position rather than borrowing another part's seq (or inventing zero).
            await ensure_owned_seq_capacity(context)
            reasoning_seq = context.next_seq()
        try:
            await ExecutionService.record_agent_reasoning_segment(
                conversation_id=context.conversation_id,
                call_id=context.call_id,
                parent_call_id=parent_call_id,
                root_call_id=context.root_call_id,
                content=content,
                seq=reasoning_seq,
                extra_metadata={
                    **(citation_metadata if citation_metadata is not None else {}),
                    "show_in_timeline": bool(parent_call_id),
                },
                started_at=started_at,
                completed_at=completed_at,
            )
        except Exception as e:
            e.add_note(
                f"record_agent_reasoning_segment ({phase}) failed | conv={context.conversation_id} "
                f"call={context.call_id} seq={reasoning_seq} len={len(content)}"
            )
            raise
