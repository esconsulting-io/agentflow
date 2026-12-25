# pyright: reportArgumentType=false
"""Compare-variant turns: one chat turn fanned out into several model variants.

Allocates per-variant root calls, builds each variant run, merges their event streams and
cancels the variants with the turn. Split out of ``app.agent_start_service`` (ORG-1).
"""

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
import contextlib
import copy
from dataclasses import dataclass, replace
from typing import Any

from agentflow_core import conversation_part_store
from agentflow_core.agent_chat_error_classifier import (
    enrich_error_info,
)
from agentflow_core.app.endpoints.detached_stream import (
    _detached_stream_error_payload,
)
from agentflow_core.app.endpoints.shared import (
    BaseAgentRequest,
    ChatResponseVariant,
    logger,
)
from agentflow_core.app.runtime_call_ids import ensure_runtime_call_id_available
from agentflow_core.cancellation import cancel_call, deregister_call
from agentflow_core.chat_runs import agent_chat_runtime
from agentflow_core.context.call_registration import register_call
from agentflow_core.database.base import (
    COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR,
    compare_variant_group,
)
from agentflow_core.database.connection import tenant_write_scope
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.database.response_write_fences import register_response_roots_in_session
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution_contract import RootTurnAuthorityLost
from agentflow_core.models.executable import Event, EventMetadata
from agentflow_core.security.redaction import error_payload_from_exception, redact_text
from agentflow_core.utils.kwargs_utils import (
    build_call_id,
)


def compare_variant_root_call_id(turn_root_call_id: str, variant_index: int) -> str:
    """Derive a per-variant cancellation handle from the turn's root call id.

    Variant 0 reuses the turn id so the ``conversation_runs`` row, the
    cancellation handle the client already received via ``run.started``, and
    ``derive_run_status_from_events`` all keep pointing at a real execution.
    Later variants need distinct ids because the runtime call registry rejects
    a second in-flight run under the same handle.
    """
    if variant_index == 0:
        return turn_root_call_id
    return f"{turn_root_call_id}{COMPARE_VARIANT_ROOT_CALL_ID_SEPARATOR}{variant_index}"


def _compare_group_id(turn_root_call_id: str) -> str:
    """The group key streamed live, identical to the one a reload rebuilds.

    ``TimelineService`` publishes ``compare_variant_group(root_call_id)`` on the
    rebuilt assistant message. Streaming any other key (a decorated id, say)
    would make one turn look like two different groups depending on whether the
    client watched it live or reloaded the conversation.
    """
    group_id = compare_variant_group(turn_root_call_id)
    if group_id is None:
        raise ValueError("turn_root_call_id must be a non-empty string")
    return group_id


def _variant_runtime_kwargs(
    base_kwargs: Mapping[str, object], variant: ChatResponseVariant, *, agent_default_model: str | None
) -> dict[str, object]:
    """Layer one variant's LLM overrides over the turn's own overrides.

    Only fields the variant actually set are applied, so an empty variant runs
    with the turn's settings (and then the agent default) rather than being
    forced onto some placeholder model or temperature.

    The turn's reasoning was chosen for the turn's model, so a variant that
    states its own reasoning or runs a different model does not carry it; a
    different-model variant with no reasoning of its own runs on the agent
    default. "Different" is measured against the model the turn actually runs:
    its own override, or the agent default when the request names none.
    """
    variant_kwargs = dict(base_kwargs)
    turn_model = base_kwargs.get("model", agent_default_model)
    if variant.reasoning is not None or (variant.model is not None and variant.model != turn_model):
        variant_kwargs.pop("reasoning", None)
    if variant.model is not None:
        variant_kwargs["model"] = variant.model
    if variant.temperature is not None:
        variant_kwargs["temperature"] = variant.temperature
    if variant.reasoning is not None:
        variant_kwargs["reasoning"] = variant.reasoning
    return variant_kwargs


def _tag_compare_variant_event(
    event: Any,
    *,
    variant_index: int,
    compare_group_id: str,
    variant_root_call_id: str,
) -> Any:
    """Stamp variant identity where the client actually receives it.

    ``Agent.run`` yields ``Event`` dataclasses and ``event_to_base_dict`` is a
    field whitelist, so an extra attribute (or a key set on the event object)
    never reaches the wire. ``metadata.additional_data`` is the one channel the
    serializer splats through verbatim, and it lands the tags under
    ``metadata`` — the same place a reload publishes them from
    ``TimelineService`` — so the live and rebuilt contracts agree.
    """
    identity = {"compare_group_id": compare_group_id, "variant_index": variant_index}
    if isinstance(event, Event):
        # An event without metadata still has to be demultiplexable, so
        # synthesize the container rather than dropping the tags.
        event_metadata = event.metadata or EventMetadata()
        return replace(
            event,
            root_call_id=event.root_call_id or variant_root_call_id,
            metadata=replace(event_metadata, additional_data={**event_metadata.additional_data, **identity}),
        )
    if isinstance(event, dict):
        dict_metadata = event.get("metadata")
        return {
            **event,
            "root_call_id": event.get("root_call_id") or variant_root_call_id,
            "metadata": {**dict_metadata, **identity} if isinstance(dict_metadata, dict) else dict(identity),
        }
    return event


def _compare_variant_error_event(variant_root_call_id: str, exc: BaseException) -> dict[str, Any]:
    """Report a dead variant in the canonical root-error shape.

    ``is_root_error_event`` matches ``call_id == root_call_id`` and reads
    ``content.error_type``/``content.error_message``; a bespoke shape leaves
    variant 0 — the variant that owns the turn's ``conversation_runs`` row —
    finalizing as ``completed`` after it blew up. The exception text is
    redacted because this payload is client-visible.
    """
    error_info = enrich_error_info(
        {
            "error_type": redact_text(type(exc).__name__, max_chars=256),
            "error_message": redact_text(str(exc)),
            "root_call_id": variant_root_call_id,
        },
        exc=exc,
        request_id=variant_root_call_id,
    )
    return _detached_stream_error_payload(variant_root_call_id, error_info)


async def _merged_compare_variant_stream(
    *,
    variant_streams: list[tuple[int, str, AsyncIterator[Any]]],
    compare_group_id: str,
) -> AsyncIterator[Any]:
    """Interleave N compare variant runs into one tagged event stream.

    Presenting the fan-out as a single generator keeps every consumer below it
    (``consume_agent_chat_stream`` and its run/lock/watchdog/memory handling)
    unchanged — it still sees one stream for one turn.

    Each event is stamped with ``variant_index`` and ``compare_group_id`` so the
    client can demultiplex, and carries the variant's own ``root_call_id`` so
    persisted parts stay groupable per variant.

    Variants fail independently: a variant that raises yields a variant-scoped
    error event and the remaining variants keep streaming.
    """
    queue: asyncio.Queue[tuple[int, str, Any] | None] = asyncio.Queue()

    async def _pump(variant_index: int, variant_root_call_id: str, events: AsyncIterator[Any]) -> None:
        try:
            async with contextlib.aclosing(events) as guarded:
                async for event in guarded:
                    await queue.put((variant_index, variant_root_call_id, event))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - one variant failing must not abort the others
            logger.error(
                "Compare variant run failed",
                event="compare_variant.run.failed",
                data={
                    "compare_group_id": compare_group_id,
                    "variant_index": variant_index,
                    "root_call_id": variant_root_call_id,
                    "error": redact_text(str(exc)),
                },
                exc_info=True,
            )
            error_event = _compare_variant_error_event(variant_root_call_id, exc)
            await queue.put((variant_index, variant_root_call_id, error_event))
        finally:
            await queue.put(None)

    pumps = [
        asyncio.create_task(
            _pump(variant_index, variant_root_call_id, events),
            name=f"compare_variant_{compare_group_id}_{variant_index}",
        )
        for variant_index, variant_root_call_id, events in variant_streams
    ]

    remaining = len(pumps)
    try:
        while remaining > 0:
            item = await queue.get()
            if item is None:
                remaining -= 1
                continue
            variant_index, variant_root_call_id, event = item
            yield _tag_compare_variant_event(
                event,
                variant_index=variant_index,
                compare_group_id=compare_group_id,
                variant_root_call_id=variant_root_call_id,
            )
    finally:
        for pump in pumps:
            if not pump.done():
                pump.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)


def build_chat_variant_run(
    *,
    agent: Any,
    request: BaseAgentRequest,
    prepared_run: Any,
    conversation_id: str,
    message_id: str,
    persist_trace_phases: bool,
    request_started_at: float,
    guardrail_execution_plan: Any,
    conversation_run_id: str | None,
    variant_root_call_id: str,
    variant_initial_seq: int,
    variant_seq_block_end: int,
    variant_request_context: RuntimeContext,
    variant_kwargs: Mapping[str, object],
    variant_cancellation_token: asyncio.Event | None = None,
) -> AsyncIterator[Any]:
    """Start one completion for a turn.

    The single-completion path and every compare variant go through here, so a
    variant differs from an ordinary answer only in its call id, seq slot,
    context, and LLM overrides — never in how it is run.

    Passing ``variant_cancellation_token`` hands the run a token somebody else
    owns, so it neither registers nor deregisters its own handle; leaving it
    ``None`` keeps the default self-registration.
    """
    return agent.run(
        input=prepared_run.agent_input,
        stream=True,
        verbose=request.verbose,
        call_id=variant_root_call_id,
        cancellation_token=variant_cancellation_token,
        conversation_id=conversation_id,
        message_id=message_id,
        conversation_history=prepared_run.conversation_history,
        request_context=variant_request_context,
        initial_seq=variant_initial_seq,
        seq_block_end=variant_seq_block_end,
        user_turn_started_at=prepared_run.user_turn_started_at,
        persist_trace_phases=persist_trace_phases,
        request_started_at=request_started_at,
        history_preloaded=True,
        guardrail_execution_plan=guardrail_execution_plan,
        prompt_background_job_scheduled=True,
        guardrail_run_id=conversation_run_id,
        guardrail_user_prompt=request.message,
        **variant_kwargs,
    )


@dataclass(slots=True)
class CompareVariantSlot:
    """One variant's pre-reserved execution resources."""

    variant_index: int
    root_call_id: str
    initial_seq: int
    seq_block_end: int
    request_context: RuntimeContext
    variant: ChatResponseVariant
    cancellation_handle: str
    cancellation_token: asyncio.Event
    started: bool = False
    registration_owned: bool = True

    async def release_registration(self) -> None:
        if not self.registration_owned:
            return
        self.registration_owned = False
        await deregister_call(self.cancellation_handle)

    async def release_unstarted_registration(self) -> None:
        if not self.started:
            await self.release_registration()


async def allocate_compare_variant_slots(
    *,
    response_variants: list[ChatResponseVariant],
    turn_root_call_id: str,
    conversation_id: str,
    base_initial_seq: int,
    base_seq_block_end: int,
    base_request_context: RuntimeContext,
    resources: contextlib.AsyncExitStack,
) -> list[CompareVariantSlot]:
    """Reserve each variant's seq block, cancellation handle, and context.

    Allocated before the run starts because prompt guardrails need every
    variant's assistant seq up front — a verdict has to be able to reach all of
    them, not just the one that inherits the turn's identity.

    Variant 0 inherits the turn's seq slot and prepared context. Every response
    has its own cancellation handle, separate from the whole-turn handle.
    """
    slots: list[CompareVariantSlot] = []
    for variant_index, variant in enumerate(response_variants):
        variant_root_call_id = compare_variant_root_call_id(turn_root_call_id, variant_index)
        if variant_index == 0:
            variant_initial_seq = base_initial_seq
            variant_seq_block_end = base_seq_block_end
            variant_request_context = base_request_context
        else:
            await ensure_runtime_call_id_available(variant_root_call_id)
            variant_initial_seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation_id)
            variant_seq_block_end = variant_initial_seq + conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE
            # RuntimeContext is mutated during a run, so concurrent variants each get their own copy.
            variant_request_context = copy.deepcopy(base_request_context)
        # The public primary ID remains the whole-turn Stop handle.
        cancellation_handle = build_call_id("compare_response") if variant_index == 0 else variant_root_call_id
        response_token = await register_call(cancellation_handle, require_distributed=True)
        slots.append(
            CompareVariantSlot(
                variant_index=variant_index,
                root_call_id=variant_root_call_id,
                initial_seq=variant_initial_seq,
                seq_block_end=variant_seq_block_end,
                request_context=variant_request_context,
                variant=variant,
                cancellation_handle=cancellation_handle,
                cancellation_token=response_token,
            )
        )
        resources.push_async_callback(slots[-1].release_unstarted_registration)

    lease = current_root_turn()
    if lease is None or lease.run_id is None:
        raise RootTurnAuthorityLost("Compare responses require their actual admitted root")
    async with tenant_write_scope(None) as session:
        await register_response_roots_in_session(
            session,
            lease.run_id,
            [slot.root_call_id for slot in slots],
            cancellation_handles={slot.root_call_id: slot.cancellation_handle for slot in slots},
        )
    lease.response_root_call_ids = tuple(slot.root_call_id for slot in slots)
    return slots


def compare_variant_guardrail_targets(slots: list[CompareVariantSlot]) -> tuple[tuple[str, int], ...]:
    """Variant targets beyond the first, for the prompt-guardrail job."""
    return tuple((slot.root_call_id, slot.initial_seq) for slot in slots[1:])


def _build_compare_variant_streams(
    *,
    slots: list[CompareVariantSlot],
    base_kwargs: Mapping[str, object],
    agent_default_model: str | None,
    build_run: Callable[..., AsyncIterator[Any]],
) -> list[tuple[int, str, AsyncIterator[Any]]]:
    """Start every variant over the shared prepared history.

    Each variant replays the SAME history and the SAME persisted user part, so
    they are true alternatives from one checkpoint rather than a sequence.

    Every response uses its pre-admitted private token. Whole-turn cancellation
    is mirrored to all of them; selecting a winner cancels only losing tokens.
    """
    return [
        (
            slot.variant_index,
            slot.root_call_id,
            _owned_compare_response_stream(
                slot,
                build_run(
                    variant_root_call_id=slot.root_call_id,
                    variant_initial_seq=slot.initial_seq,
                    variant_seq_block_end=slot.seq_block_end,
                    variant_request_context=slot.request_context,
                    variant_kwargs=_variant_runtime_kwargs(
                        base_kwargs, slot.variant, agent_default_model=agent_default_model
                    ),
                    variant_cancellation_token=slot.cancellation_token,
                ),
            ),
        )
        for slot in slots
    ]


async def _owned_compare_response_stream(slot: CompareVariantSlot, events: AsyncIterator[Any]) -> AsyncIterator[Any]:
    lease = current_root_turn()
    if lease is None or slot.root_call_id not in lease.response_root_call_ids:
        raise RuntimeError("Compare response has no admitted owner")
    slot.started = True
    try:
        async with contextlib.aclosing(events) as producer:
            async for event in producer:
                outcome = agent_chat_runtime.root_end_terminal_status(event, slot.root_call_id)
                if agent_chat_runtime.is_root_error_event(event, slot.root_call_id):
                    error = agent_chat_runtime.error_info_from_event(event)
                    outcome = (
                        ("cancelled", None) if error.get("error_type") == "OperationCancelled" else ("failed", error)
                    )
                elif outcome is None:
                    error = agent_chat_runtime.root_end_error_info(
                        event, slot.root_call_id
                    ) or agent_chat_runtime.root_max_turns_truncation_info(event, slot.root_call_id)
                    if error is not None:
                        outcome = ("failed", error)
                    elif (
                        agent_chat_runtime.is_root_end_event(event, slot.root_call_id)
                        and slot.root_call_id not in lease.response_outcomes
                    ):
                        outcome = ("completed", None)
                if outcome is not None:
                    lease.response_outcomes[slot.root_call_id] = outcome
                yield event
    except Exception as exc:
        lease.response_outcomes[slot.root_call_id] = ("failed", error_payload_from_exception(exc))
        raise
    finally:
        await slot.release_registration()


async def _cancel_compare_variants_on_turn_cancel(
    *,
    turn_cancellation_token: asyncio.Event,
    sibling_root_call_ids: list[str],
) -> None:
    """Fan a cancel of the turn out to the variant handles nobody else knows.

    A turn has exactly one ``conversation_runs`` row and its ``root_call_id`` is
    variant 0's handle, so /cancel/run and regenerate's preflight
    (``cancel_active_runs_for_conversation``) can only ever flip that one token.
    Without this mirror, variants 1..N keep running tools, burning tokens, and
    writing parts after the turn they belong to was stopped or replaced.

    Cancelling here is the internal cascade of an already-authorized turn
    cancel, so it uses the registry's admin wildcard the way the SSE-disconnect
    path does rather than re-resolving an owner.
    """
    await turn_cancellation_token.wait()
    for sibling_root_call_id in sibling_root_call_ids:
        try:
            await cancel_call(sibling_root_call_id)
        except Exception as exc:  # noqa: BLE001 - one sibling failing must not strand the others
            logger.warning(
                "Failed to cancel compare variant alongside its turn",
                event="compare_variant.cancel.failed",
                data={"root_call_id": sibling_root_call_id, "error": redact_text(str(exc))},
                exc_info=True,
            )


async def _compare_variant_fan_out(
    *,
    slots: list[CompareVariantSlot],
    turn_root_call_id: str,
    base_kwargs: Mapping[str, object],
    agent_default_model: str | None,
    build_run: Callable[..., AsyncIterator[Any]],
    turn_cancellation_token: asyncio.Event,
) -> AsyncIterator[Any]:
    """Run the compare fan-out under the turn's single cancellation handle.

    The turn registers that handle before it waits for root-turn ownership and
    keeps it until the turn settles, so a stop that lands after variant 0
    already finished still finds something to cancel. The mirror stops every
    response without making the primary response token the whole-turn token.
    """
    cancel_mirror = asyncio.create_task(
        _cancel_compare_variants_on_turn_cancel(
            turn_cancellation_token=turn_cancellation_token,
            sibling_root_call_ids=[slot.cancellation_handle for slot in slots],
        ),
        name=f"compare_variant_cancel_mirror_{turn_root_call_id}",
    )
    try:
        merged = _merged_compare_variant_stream(
            variant_streams=_build_compare_variant_streams(
                slots=slots,
                base_kwargs=base_kwargs,
                agent_default_model=agent_default_model,
                build_run=build_run,
            ),
            compare_group_id=_compare_group_id(turn_root_call_id),
        )
        async with contextlib.aclosing(merged) as guarded:
            async for event in guarded:
                yield event

        lease = current_root_turn()
        if lease is not None:
            lease.response_stream_finished = True
    finally:
        cancel_mirror.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cancel_mirror


def build_turn_event_generator(
    *,
    slots: list[CompareVariantSlot] | None,
    turn_root_call_id: str,
    base_initial_seq: int,
    base_seq_block_end: int,
    base_request_context: RuntimeContext,
    base_kwargs: Mapping[str, object],
    agent_default_model: str | None,
    build_run: Callable[..., AsyncIterator[Any]],
    turn_cancellation_token: asyncio.Event,
) -> AsyncIterator[Any]:
    """Build the turn's event stream: one completion, or a merged compare fan-out."""
    if slots is None:
        return build_run(
            variant_root_call_id=turn_root_call_id,
            variant_initial_seq=base_initial_seq,
            variant_seq_block_end=base_seq_block_end,
            variant_request_context=base_request_context,
            variant_kwargs=base_kwargs,
            variant_cancellation_token=turn_cancellation_token,
        )
    return _compare_variant_fan_out(
        slots=slots,
        turn_root_call_id=turn_root_call_id,
        base_kwargs=base_kwargs,
        agent_default_model=agent_default_model,
        build_run=build_run,
        turn_cancellation_token=turn_cancellation_token,
    )
