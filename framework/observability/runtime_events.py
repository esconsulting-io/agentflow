"""Structured diagnostics shared by runtime call sites.

Callers own state and control flow and supply their original logger and evaluated context.
Exception handlers pass ``exc_info`` explicitly so traceback ownership remains visible at
the call site; helpers log synchronously while that exception is still active.
"""

from typing import Any

from framework.observability.enhanced_logger import EnhancedLogger


def log_chat_turn_lock_release_failed(logger: EnhancedLogger, conversation_id: Any, *, exc_info: bool) -> None:
    logger.warning(
        f"Turn lock release failed for {conversation_id}",
        exc_info=exc_info,
        event="chat.turn_lock.release_failed",
        data={"conversation_id": conversation_id},
    )


def log_chat_lock_release_failed(logger: EnhancedLogger, conversation_id: Any, *, exc_info: bool) -> None:
    logger.warning(
        f"Chat lock release failed for {conversation_id}",
        exc_info=exc_info,
        event="chat.lock.release_failed",
        data={"conversation_id": conversation_id},
    )


def log_chat_execution_failed(logger: EnhancedLogger, *, exc_info: bool) -> None:
    logger.error("Error chatting with agent", event="chat.execution.failed", exc_info=exc_info)


def log_agent_lab_recommendation_failure_publish_failed(
    logger: EnhancedLogger, session_id: Any, *, exc_info: bool
) -> None:
    logger.error(
        "Failed to publish Agent Lab recommendation queue failure",
        data={"session_id": session_id},
        event="agent_lab.recommendation_failure.publish_failed",
        exc_info=exc_info,
    )


def log_chat_user_message_integrity_error(
    logger: EnhancedLogger,
    log_label: Any,
    conversation_id: Any,
    message_id: Any,
    seq: Any,
    db_constraint: Any,
    db_sqlstate: Any,
    *,
    exc_info: bool,
) -> None:
    logger.error(
        (
            f"Failed to persist {log_label}"
            f" user message due to database integrity error conversation_id="
            f"{conversation_id} message_id={message_id} seq={seq}"
            f" constraint={db_constraint} sqlstate={db_sqlstate}"
        ),
        exc_info=exc_info,
        event="chat.user_message.integrity_error",
        data={
            "log_label": log_label,
            "conversation_id": conversation_id,
            "message_id": message_id,
            "seq": seq,
            "db_constraint": db_constraint,
            "db_sqlstate": db_sqlstate,
        },
    )


def log_chat_user_message_seq_collision(
    logger: EnhancedLogger,
    conversation_id: Any,
    message_id: Any,
    seq: Any,
    db_constraint: Any,
    db_sqlstate: Any,
    *,
    exc_info: bool,
) -> None:
    logger.warning(
        (
            f"User message conversation seq collision conversation_id={conversation_id}"
            f" message_id={message_id} seq={seq} constraint={db_constraint}"
            f" sqlstate={db_sqlstate}; will retry with a fresh reserved seq"
        ),
        exc_info=exc_info,
        event="chat.user_message.seq_collision",
        data={
            "conversation_id": conversation_id,
            "message_id": message_id,
            "seq": seq,
            "db_constraint": db_constraint,
            "db_sqlstate": db_sqlstate,
        },
    )


def log_chat_user_message_seq_retries_exhausted(
    logger: EnhancedLogger,
    conversation_id: Any,
    message_id: Any,
    attempt: Any,
    seq_to_persist: Any,
    error_code: Any,
    *,
    exc_info: bool,
) -> None:
    logger.error(
        (
            f"Exhausted user message seq collision retries conversation_id="
            f"{conversation_id} message_id={message_id} attempts={attempt}"
            f" last_seq={seq_to_persist} error_code={error_code}"
        ),
        exc_info=exc_info,
        event="chat.user_message.seq_retries_exhausted",
        data={
            "conversation_id": conversation_id,
            "message_id": message_id,
            "attempt": attempt,
            "seq_to_persist": seq_to_persist,
            "error_code": error_code,
        },
    )


def log_chat_user_message_seq_recovered(
    logger: EnhancedLogger, conversation_id: Any, message_id: Any, attempt: Any, seq_to_persist: Any, recovered_seq: Any
) -> None:
    logger.warning(
        (
            f"Recovered user message seq collision conversation_id={conversation_id}"
            f" message_id={message_id} attempt={attempt} original_seq="
            f"{seq_to_persist} recovered_seq={recovered_seq}"
        ),
        event="chat.user_message.seq_recovered",
        data={
            "conversation_id": conversation_id,
            "message_id": message_id,
            "attempt": attempt,
            "seq_to_persist": seq_to_persist,
            "recovered_seq": recovered_seq,
        },
    )


def log_chat_attachment_link_failed(
    logger: EnhancedLogger, conversation_id: Any, message_id: Any, attachment_ids: Any
) -> None:
    logger.error(
        (
            f"Failed to link attachments to user message conversation_id="
            f"{conversation_id} message_id={message_id} attachment_ids="
            f"{attachment_ids}"
        ),
        event="chat.user_message.attachment_link_failed",
        data={"conversation_id": conversation_id, "message_id": message_id, "attachment_ids": attachment_ids},
    )


def log_chat_prompt_preload_failed(logger: EnhancedLogger, agent_name: Any, error_type: Any, *, exc_info: bool) -> None:
    logger.warning(
        f"Prompt block preload failed for agent {agent_name!r}: {error_type}",
        exc_info=exc_info,
        event="chat.prompt_preload.failed",
        data={"agent_name": agent_name, "error_type": error_type},
    )


def log_chat_prompt_snapshot_persist_failed(logger: EnhancedLogger, error_type: Any, *, exc_info: bool) -> None:
    logger.warning(
        f"Failed to persist conversation-start prompt snapshots: {error_type}",
        exc_info=exc_info,
        event="chat.prompt_snapshot.persist_failed",
        data={"error_type": error_type},
    )


def log_chat_context_refs_resolve_failed(
    logger: EnhancedLogger, failure_label: Any, error_type: Any, *, exc_info: bool
) -> None:
    logger.warning(
        f"{failure_label} failed (non-fatal): {error_type}",
        exc_info=exc_info,
        event="chat.context_refs.resolve_failed",
        data={"failure_label": failure_label, "error_type": error_type},
    )


def log_chat_knowledge_search_failed(
    logger: EnhancedLogger, failure_label: Any, error_type: Any, *, exc_info: bool
) -> None:
    logger.warning(
        f"{failure_label} failed (non-fatal): {error_type}",
        exc_info=exc_info,
        event="chat.knowledge_search.failed",
        data={"failure_label": failure_label, "error_type": error_type},
    )


def log_chat_preparation_optional_task_timeout(logger: EnhancedLogger, label: Any, timeout_sec: Any) -> None:
    logger.warning(
        f"Pre-LLM gather task '{label}' timed out after {timeout_sec:.1f}s — proceeding without it",
        event="chat.preparation.optional_task_timeout",
        data={"label": label, "timeout_sec": timeout_sec},
    )


def log_chat_preparation_required_task_timeout(logger: EnhancedLogger, label: Any, timeout_sec: Any) -> None:
    logger.warning(
        f"Required pre-LLM task '{label}' timed out after {timeout_sec:.1f}s",
        event="chat.preparation.required_task_timeout",
        data={"label": label, "timeout_sec": timeout_sec},
    )


def log_chat_prompt_preload_sub_agent_load_failed(
    logger: EnhancedLogger, sub_agent_id: Any, error: Any, result: Any
) -> None:
    logger.warning(
        f"Could not load sub-agent {sub_agent_id!r} for prompt-block preload: {result}",
        event="chat.prompt_preload.sub_agent_load_failed",
        data={"sub_agent_id": sub_agent_id, "error": error},
    )


def log_chat_prompt_preload_sub_agent_warm_failed(
    logger: EnhancedLogger, sub_agent_id: Any, error: Any, result: Any
) -> None:
    logger.warning(
        f"Could not warm prompt blocks for sub-agent {sub_agent_id!r}: {result}",
        event="chat.prompt_preload.sub_agent_warm_failed",
        data={"sub_agent_id": sub_agent_id, "error": error},
    )


def log_subscriber_attach_failed(logger: EnhancedLogger, root_call_id: Any, error: Any, *, exc_info: bool) -> None:
    logger.warning(
        f"Stream subscriber attach failed for root call {root_call_id}: {error}",
        exc_info=exc_info,
        event="conversation.subscriber.attach_failed",
        data={"root_call_id": root_call_id, "error": error},
    )


def log_subscriber_detach_failed(logger: EnhancedLogger, root_call_id: Any, error: Any, *, exc_info: bool) -> None:
    logger.warning(
        f"Stream subscriber detach failed for root call {root_call_id}: {error}",
        exc_info=exc_info,
        event="conversation.subscriber.detach_failed",
        data={"root_call_id": root_call_id, "error": error},
    )


def log_subscriber_refresh_error(logger: EnhancedLogger, root_call_id: Any, error_type: Any, *, exc_info: bool) -> None:
    logger.warning(
        f"Stream subscriber refresh failed for {root_call_id}: {error_type}",
        exc_info=exc_info,
        event="conversation.subscriber.refresh_failed",
        data={"root_call_id": root_call_id, "error_type": error_type},
    )


def log_conversation_stale_run_mark_failed(
    logger: EnhancedLogger, conversation_id: Any, run_id: Any, error: Any
) -> None:
    logger.warning(
        f"Failed to mark stale conversation run {run_id}",
        data={"conversation_id": conversation_id, "run_id": run_id, "error": error},
        event="conversation.stale_run.mark_failed",
    )


def log_llm_api_key_resolve_failed(logger: EnhancedLogger, tenant: Any, provider: Any, *, exc_info: bool) -> None:
    logger.error(
        f"Failed to resolve API key for tenant={tenant} provider={provider}",
        exc_info=exc_info,
        event="llm.api_key.resolve_failed",
        data={"tenant": tenant, "provider": provider},
    )


def log_llm_recommendation_request_failed(logger: EnhancedLogger, agent_id: Any, error: Any, error_type: Any) -> None:
    logger.warning(
        "LLM recommendation request failed",
        data={"agent_id": agent_id, "error": error, "error_type": error_type},
        event="llm.recommendation.request_failed",
    )


def log_llm_autocomplete_request_failed(logger: EnhancedLogger, agent_id: Any, error: Any, error_type: Any) -> None:
    logger.warning(
        "LLM autocomplete request failed",
        data={"agent_id": agent_id, "error": error, "error_type": error_type},
        event="llm.autocomplete.request_failed",
    )


def log_llm_chat_request_failed(logger: EnhancedLogger, agent_id: Any, error: Any, error_type: Any) -> None:
    logger.warning(
        "LLM chat request failed",
        data={"agent_id": agent_id, "error": error, "error_type": error_type},
        event="llm.chat.request_failed",
    )


def log_llm_chat_stream_setup_failed(logger: EnhancedLogger, agent_id: Any, error: Any, error_type: Any) -> None:
    logger.warning(
        "LLM chat stream setup failed",
        data={"agent_id": agent_id, "error": error, "error_type": error_type},
        event="llm.chat.stream_setup_failed",
    )


def log_conversation_stale_run_recovered(
    logger: EnhancedLogger, conversation_id: Any, message_id: Any, run_id: Any, observed_status: Any
) -> None:
    logger.warning(
        f"Recovered stale conversation run {run_id} during dedup replay",
        data={
            "conversation_id": conversation_id,
            "message_id": message_id,
            "run_id": run_id,
            "observed_status": observed_status,
        },
        event="conversation.stale_run.recovered",
    )


def log_chat_error_persist_failed(logger: EnhancedLogger, conversation_id: Any, error: Any, *, exc_info: bool) -> None:
    logger.error(
        f"Failed to persist error for conversation_id={conversation_id}: {error}",
        exc_info=exc_info,
        event="conversation.error.persist_failed",
        data={"conversation_id": conversation_id, "error": error},
    )


def log_agent_text_segment_persist_failed(
    logger: EnhancedLogger,
    phase: Any,
    error: Any,
    conversation_id: Any,
    call_id: Any,
    seq: Any,
    content_chars: Any,
    *,
    exc_info: bool,
) -> None:
    logger.error(
        (
            f"record_agent_text_segment ({phase}) failed: {error} | conv="
            f"{conversation_id} call={call_id} seq={seq} len="
            f"{content_chars}"
        ),
        exc_info=exc_info,
        event="agent.text_segment.persist_failed",
        data={
            "phase": phase,
            "error": error,
            "conversation_id": conversation_id,
            "call_id": call_id,
            "seq": seq,
            "content_chars": content_chars,
        },
    )


def log_agent_metrics_record_failed(
    logger: EnhancedLogger, error: Any, call_id: Any, conversation_id: Any, *, exc_info: bool
) -> None:
    logger.error(
        f"log_execution_metrics failed for agent call: {error} | call={call_id} conversation={conversation_id}",
        exc_info=exc_info,
        event="agent.metrics.record_failed",
        data={"error": error, "call_id": call_id, "conversation_id": conversation_id},
    )


def log_agent_response_stream_diverged(logger: EnhancedLogger, streamed_chars: Any, final_chars: Any) -> None:
    logger.warning(
        (
            f"Streamed content diverged from final_response (streamed {streamed_chars}"
            f" chars, final {final_chars} chars); keeping streamed buffer"
        ),
        event="agent.response.stream_diverged",
        data={"streamed_chars": streamed_chars, "final_chars": final_chars},
    )


def log_sub_agent_failure(logger: EnhancedLogger, sub_agent: Any, error: Any, *, exc_info: bool) -> None:
    logger.error(
        f"Failed to load sub-agent {sub_agent}: {error}",
        exc_info=exc_info,
        event="agent.sub_agent.load_failed",
        data={"sub_agent": sub_agent, "error": error},
    )


def log_agent_response_empty_retry(logger: EnhancedLogger, turn: Any, empty_response_retries: Any) -> None:
    logger.warning(
        f"LLM returned empty response on turn {turn}, retrying (attempt {empty_response_retries})",
        event="agent.response.empty_retry",
        data={"turn": turn, "empty_response_retries": empty_response_retries},
    )


def log_agent_llm_observation_completion_failed(
    logger: EnhancedLogger, agent_name: Any, error: Any, *, exc_info: bool
) -> None:
    logger.warning(
        f"LLMObs completion annotation failed for agent '{agent_name}': {error}",
        event="agent.llm_observation.completion_failed",
        data={"agent_name": agent_name, "error": error},
        exc_info=exc_info,
    )


def log_agent_tool_delta_processing_failed(logger: EnhancedLogger, error: Any) -> None:
    logger.warning(
        f"Error processing tool call delta: {error}", event="agent.tool_delta.processing_failed", data={"error": error}
    )


def log_agent_prompt_guardrail_failed(logger: EnhancedLogger, *, exc_info: Any) -> None:
    logger.error(
        "Blocking prompt guardrail evaluation failed", exc_info=exc_info, event="agent.prompt_guardrail.failed"
    )


def log_agent_history_rebuild_failed(logger: EnhancedLogger, conversation_id: Any, error: Any) -> None:
    logger.warning(
        f"LLM history rebuild from parts failed for '{conversation_id}': {error}",
        event="agent.history.rebuild_failed",
        data={"conversation_id": conversation_id, "error": error},
    )


def log_pending_message_check_failed(
    logger: EnhancedLogger, conversation_id: Any, error: Any, *, exc_info: bool
) -> None:
    logger.warning(
        f"Pending message check failed ({conversation_id}): {error}",
        event="agent.pending_message.check_failed",
        data={"conversation_id": conversation_id, "error": error},
        exc_info=exc_info,
    )


def log_agent_artifact_rescue_failed(logger: EnhancedLogger, *, exc_info: bool) -> None:
    logger.warning(
        "Artifact rescue on stream cancel/timeout failed",
        exc_info=exc_info,
        event="agent.artifact.rescue_failed",
    )


def log_agent_response_guardrail_failed(logger: EnhancedLogger, *, exc_info: bool) -> None:
    logger.error(
        "Blocking response guardrail evaluation failed", event="agent.response_guardrail.failed", exc_info=exc_info
    )


def log_memory_checkpoint_repair_failed(
    logger: EnhancedLogger, conversation_id: Any, checkpoint_scope: Any, error: Any
) -> None:
    logger.warning(
        "Failed to repair memory checkpoint summary",
        data={"conversation_id": conversation_id, "checkpoint_scope": checkpoint_scope, "error": error},
        event="memory.checkpoint.repair_failed",
    )


def log_memory_checkpoint_retries_exhausted(
    logger: EnhancedLogger, conversation_id: Any, checkpoint_scope: Any
) -> None:
    logger.warning(
        "Failed to persist memory checkpoint after retries",
        data={"conversation_id": conversation_id, "checkpoint_scope": checkpoint_scope},
        event="memory.checkpoint.retries_exhausted",
    )


def log_memory_checkpoint_load_failed(
    logger: EnhancedLogger, conversation_id: Any, checkpoint_scope: Any, error: Any
) -> None:
    logger.warning(
        "Failed to load memory checkpoint",
        data={"conversation_id": conversation_id, "checkpoint_scope": checkpoint_scope, "error": error},
        event="memory.checkpoint.load_failed",
    )


def log_memory_checkpoint_persist_failed(
    logger: EnhancedLogger, conversation_id: Any, checkpoint_scope: Any, error: Any
) -> None:
    logger.warning(
        "Failed to persist memory checkpoint",
        data={"conversation_id": conversation_id, "checkpoint_scope": checkpoint_scope, "error": error},
        event="memory.checkpoint.persist_failed",
    )


def log_memory_compaction_context_persist_failed(logger: EnhancedLogger, conversation_id: Any, error: Any) -> None:
    logger.warning(
        "Failed to write compaction context",
        data={"conversation_id": conversation_id, "error": error},
        event="memory.compaction_context.persist_failed",
    )


def log_memory_compaction_event_persist_failed(logger: EnhancedLogger, conversation_id: Any, error: Any) -> None:
    logger.warning(
        "Failed to record compaction visibility event",
        data={"conversation_id": conversation_id, "error": error},
        event="memory.compaction_event.persist_failed",
    )


def log_history_compaction_unknown_block(
    logger: EnhancedLogger, part_id: Any, part_type: Any, inner_block_name: Any
) -> None:
    logger.warning(
        "Hidden history compaction system event has unknown block name; replaying to LLM history",
        data={"part_id": part_id, "part_type": part_type, "inner_block_name": inner_block_name},
        event="history.compaction.unknown_block",
    )


def log_history_part_call_id_missing(
    logger: EnhancedLogger, conversation_id: Any, parent_call_id: Any, part_id: Any
) -> None:
    logger.warning(
        "Skipping tool/sub-agent part missing call_id",
        data={"conversation_id": conversation_id, "parent_call_id": parent_call_id, "part_id": part_id},
        event="history.part.call_id_missing",
    )


def log_history_execution_response_orphan(
    logger: EnhancedLogger, call_id: Any, conversation_id: Any, parent_call_id: Any
) -> None:
    logger.warning(
        "Skipping orphan execution response without matching request",
        data={"call_id": call_id, "conversation_id": conversation_id, "parent_call_id": parent_call_id},
        event="history.execution_response.orphan",
    )


def log_history_tool_call_results_missing(
    logger: EnhancedLogger, missing_tool_call_ids: Any, conversation_id: Any, parent_call_id: Any
) -> None:
    logger.warning(
        "Tool calls missing results; stripping those tool turns",
        data={
            "missing_tool_call_ids": missing_tool_call_ids,
            "conversation_id": conversation_id,
            "parent_call_id": parent_call_id,
        },
        event="history.tool_call.results_missing",
    )


def log_history_tool_result_orphan(
    logger: EnhancedLogger, tool_call_id: Any, conversation_id: Any, parent_call_id: Any
) -> None:
    logger.warning(
        "Stripping orphan tool result",
        data={"tool_call_id": tool_call_id, "conversation_id": conversation_id, "parent_call_id": parent_call_id},
        event="history.tool_result.orphan",
    )


def log_history_user_turn_invalid(logger: EnhancedLogger, conversation_id: Any, part_id: Any) -> None:
    logger.warning(
        "Invalid persisted user turn input; falling back to raw content",
        data={"conversation_id": conversation_id, "part_id": part_id},
        event="history.user_turn.invalid",
    )


def log_history_execution_request_duplicate(
    logger: EnhancedLogger, call_id: Any, conversation_id: Any, parent_call_id: Any
) -> None:
    logger.warning(
        "Duplicate execution request rows; keeping latest",
        data={"call_id": call_id, "conversation_id": conversation_id, "parent_call_id": parent_call_id},
        event="history.execution_request.duplicate",
    )


def log_history_tool_result_duplicate(
    logger: EnhancedLogger, tool_call_id: Any, conversation_id: Any, parent_call_id: Any
) -> None:
    logger.warning(
        "Stripping duplicate tool results",
        data={"tool_call_id": tool_call_id, "conversation_id": conversation_id, "parent_call_id": parent_call_id},
        event="history.tool_result.duplicate",
    )


def log_history_execution_response_duplicate(
    logger: EnhancedLogger, call_id: Any, conversation_id: Any, parent_call_id: Any
) -> None:
    logger.warning(
        "Duplicate execution response rows; keeping latest",
        data={"call_id": call_id, "conversation_id": conversation_id, "parent_call_id": parent_call_id},
        event="history.execution_response.duplicate",
    )


def log_tool_event_queue_drain_timeout(
    logger: EnhancedLogger, timeout_seconds: Any, expected_tools: Any, completed_count: Any
) -> None:
    logger.error(
        (
            f"ToolExecutor event queue drain timed out after {timeout_seconds}"
            f"s — possible hung tool task (expected={expected_tools}, completed="
            f"{completed_count})"
        ),
        data={"timeout_seconds": timeout_seconds, "expected_tools": expected_tools, "completed_count": completed_count},
        event="tool.event_queue.drain_timeout",
    )


def log_tool_result_cache_failed(
    logger: EnhancedLogger, tool_name: Any, tool_call_id: Any, error: Any, *, exc_info: bool
) -> None:
    logger.warning(
        "Tool result caching failed after successful execution; preserving the full result",
        data={"tool_name": tool_name, "tool_call_id": tool_call_id, "error": error},
        event="tool.result_cache.failed",
        exc_info=exc_info,
    )


def log_tool_arguments_malformed(
    logger: EnhancedLogger, agent_name: Any, tool_call_id: Any, function_name: Any, message: Any
) -> None:
    logger.warning(
        message,
        data={"agent.name": agent_name, "tool_call_id": tool_call_id, "function_name": function_name},
        event="tool.arguments.malformed",
    )


def log_tool_interaction_persist_skipped(
    logger: EnhancedLogger, call_id: Any, event_type: Any, error_message: Any
) -> None:
    logger.warning(
        f"Skipping interaction persistence: {error_message}",
        data={"call_id": call_id, "event_type": event_type},
        event="tool.interaction.persist_skipped",
    )


def log_tool_event_timeout(logger: EnhancedLogger, tool_name: Any, call_id: Any, timeout_seconds: Any) -> None:
    logger.error(
        f"Tool/sub-agent {tool_name} ({call_id}) timed out waiting for next event",
        data={"tool_name": tool_name, "call_id": call_id, "timeout_seconds": timeout_seconds},
        event="tool.event.timeout",
    )


def log_tool_abort_drain_timeout(logger: EnhancedLogger) -> None:
    logger.error(
        "ToolExecutor tasks did not unwind within 5s after abort; some tool-result messages may be missing",
        event="tool.abort.drain_timeout",
    )


def log_tool_llm_observation_input_failed(
    logger: EnhancedLogger, tool_name: Any, error_type: Any, *, exc_info: bool
) -> None:
    logger.warning(
        f"LLMObs input annotation failed ({tool_name}): {error_type}",
        event="tool.llm_observation.input_failed",
        data={"tool_name": tool_name, "error_type": error_type},
        exc_info=exc_info,
    )


def log_tool_llm_observation_output_failed(
    logger: EnhancedLogger, tool_name: Any, error_type: Any, *, exc_info: bool
) -> None:
    logger.warning(
        f"LLMObs output annotation failed ({tool_name}): {error_type}",
        event="tool.llm_observation.output_failed",
        data={"tool_name": tool_name, "error_type": error_type},
        exc_info=exc_info,
    )


def log_llm_context_window_unavailable(logger: EnhancedLogger, model: Any, label: Any) -> None:
    logger.warning(
        f"Missing context window info for model {model!r} in {label} completion - metrics will be partial",
        event="llm.context_window.unavailable",
        data={"model": model, "label": label},
    )


def log_llm_batch_failed(logger: EnhancedLogger, error: Any) -> None:
    logger.error(f"Unexpected error in batch completion: {error}", event="llm.batch.failed", data={"error": error})


def log_llm_batch_item_failed(logger: EnhancedLogger, error: Any) -> None:
    logger.error(f"Batch completion item failed: {error}", event="llm.batch.item_failed", data={"error": error})


def log_llm_tenant_key_bedrock_missing(logger: EnhancedLogger, tenant_id: Any) -> None:
    logger.error(
        (
            f"Tenant {tenant_id}"
            f" opted in to use custom keys but no Bedrock credentials were "
            f"found. Tenant must provide Bedrock credentials before calling "
            f"this provider."
        ),
        event="llm.tenant_key.bedrock_missing",
        data={"tenant_id": tenant_id},
    )


def log_llm_tenant_key_provider_unsupported(logger: EnhancedLogger, tenant_id: Any, provider: Any) -> None:
    logger.error(
        (
            f"Tenant {tenant_id} is configured for BYO LLMs but provider "
            f"{provider!r} is not supported for encrypted tenant key storage."
        ),
        event="llm.tenant_key.provider_unsupported",
        data={"tenant_id": tenant_id, "provider": provider},
    )


def log_llm_tenant_key_missing(logger: EnhancedLogger, tenant_id: Any, provider: Any) -> None:
    logger.error(
        (
            f"Tenant {tenant_id}"
            f" opted in to use custom keys but no key found for provider {provider}"
            f". Tenant must provide their own key before calling this provider."
        ),
        event="llm.tenant_key.missing",
        data={"tenant_id": tenant_id, "provider": provider},
    )


def log_artifact_stream_transition_skipped(
    logger: EnhancedLogger, stream_status: Any, artifact_type: Any, artifact_id: Any, reason: Any, error: Any
) -> None:
    logger.warning(
        (
            f"Skipping incomplete streaming artifact {stream_status} transition for "
            f"{artifact_type}:{artifact_id} ({reason}): {error}"
        ),
        event="artifact.stream.transition_skipped",
        data={
            "stream_status": stream_status,
            "artifact_type": artifact_type,
            "artifact_id": artifact_id,
            "reason": reason,
            "error": error,
        },
    )


def log_artifact_stream_rescue_parse_failed(
    logger: EnhancedLogger, artifact_type: Any, artifact_id: Any, failure_reason: Any, error_type: Any
) -> None:
    logger.warning(
        f"Rescue parse failed for partial {artifact_type}:{artifact_id} ({failure_reason}): {error_type}",
        event="artifact.stream.rescue_parse_failed",
        data={
            "artifact_type": artifact_type,
            "artifact_id": artifact_id,
            "failure_reason": failure_reason,
            "error_type": error_type,
        },
    )


def log_artifact_stream_buffer_large(logger: EnhancedLogger, buffer_bytes: Any, in_tag: Any, tag_type: Any) -> None:
    logger.warning(
        (
            f"Stream buffer is large: {buffer_bytes} bytes (in_tag={in_tag}"
            f", tag={tag_type}). Possible unclosed tag or very large content."
        ),
        event="artifact.stream.buffer_large",
        data={"buffer_bytes": buffer_bytes, "in_tag": in_tag, "tag_type": tag_type},
    )


def log_artifact_stream_partial_tag_buffer_exceeded(logger: EnhancedLogger, max_buffer_bytes: Any) -> None:
    logger.error(
        (
            f"Stream buffer exceeded max size ({max_buffer_bytes}"
            f" bytes) on an unresolved partial tag outside any tag. Releasing "
            f"the malformed partial-tag prefix as text."
        ),
        event="artifact.stream.partial_tag_buffer_exceeded",
        data={"max_buffer_bytes": max_buffer_bytes},
    )


def log_artifact_stream_tag_buffer_exceeded(logger: EnhancedLogger, tag_type: Any, max_buffer_bytes: Any) -> None:
    logger.error(
        (
            f"Tag buffer for <{tag_type}> exceeded max size ({max_buffer_bytes}"
            f" bytes). Flushing incomplete tag as raw content."
        ),
        event="artifact.stream.tag_buffer_exceeded",
        data={"tag_type": tag_type, "max_buffer_bytes": max_buffer_bytes},
    )


def log_artifact_stream_incomplete_tag(logger: EnhancedLogger, tag_type: Any) -> None:
    logger.warning(
        f"Stream ended with incomplete {tag_type} tag",
        event="artifact.stream.incomplete_tag",
        data={"tag_type": tag_type},
    )


def log_artifact_cache_ref_malformed(
    logger: EnhancedLogger, cache_id: Any, conversation_id: Any, tag_name: Any
) -> None:
    logger.warning(
        "Malformed cache ref tag; dropping tag",
        data={"cache_id": cache_id, "conversation_id": conversation_id, "tag_name": tag_name},
        event="artifact.cache_ref.malformed",
    )


def log_artifact_cache_ref_lookup_failed(logger: EnhancedLogger, cache_id: Any, error: Any, result: Any) -> None:
    logger.warning(
        f"Cache lookup failed for {cache_id}: {result}",
        event="artifact.cache_ref.lookup_failed",
        data={"cache_id": cache_id, "error": error},
    )


def log_artifact_stream_progress_failed(logger: EnhancedLogger, tag_type: Any, error: Any) -> None:
    logger.warning(
        f"Failed to persist {tag_type} artifact progress: {error}",
        event="artifact.stream.progress_failed",
        data={"tag_type": tag_type, "error": error},
    )


def log_artifact_stream_initialize_failed(logger: EnhancedLogger, error: Any) -> None:
    logger.warning(
        f"Failed to initialize streaming artifact: {error}",
        event="artifact.stream.initialize_failed",
        data={"error": error},
    )


def log_artifact_stream_executing_failed(logger: EnhancedLogger, error: Any) -> None:
    logger.warning(
        f"Failed to mark streaming artifact as executing: {error}",
        event="artifact.stream.executing_failed",
        data={"error": error},
    )


def log_tool_client_initialize_failed(logger: EnhancedLogger, client_name: Any, tool_name: Any, error: Any) -> None:
    logger.warning(
        f"Failed to initialize client dependency '{client_name}' for tool '{tool_name}': {error}",
        event="tool.client.initialize_failed",
        data={"client_name": client_name, "tool_name": tool_name, "error": error},
    )
