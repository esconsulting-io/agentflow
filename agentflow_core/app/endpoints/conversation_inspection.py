"""Inspect LLM messages, call snapshots, traces and context usage."""

from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query

from agentflow_core.agent_lab.conversations import is_agent_lab_candidate_conversation
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.conversations.conversation_trace_service import (
    RequestSnapshotWithheld,
    get_conversation_trace,
    get_public_request_snapshot,
)
from agentflow_core.app.endpoints.conversation_context_usage import (
    context_metadata_redaction_limits,
    context_usage_assistant_call_ids,
    context_usage_json_segments,
)
from agentflow_core.app.endpoints.conversation_principal import get_conversation_principal
from agentflow_core.app.endpoints.conversation_trace_models import (
    ConversationRequestSnapshotResponse,
    ConversationTraceResponse,
)
from agentflow_core.app.endpoints.conversation_views import (
    ConversationContextUsageDetailPayloadResponse,
    ConversationContextUsageDetailResponse,
    ConversationContextUsageSummaryResponse,
    ConversationLlmFinalStateResponse,
    ConversationLlmFormatResponse,
    ConversationLlmMessageResponse,
    ConversationLlmRawPartResponse,
    _to_iso,
    get_conversation_debug_principal,
)
from agentflow_core.artifacts.child_drafts import withhold_artifact_drafts
from agentflow_core.citations.egress import expand_visible_citation_parts
from agentflow_core.context_usage import (
    CONTEXT_USAGE_PRIVACY_SCAN_VERSION,
    DEBUG_CAPTURE_METRIC_KEY,
    context_usage_detail_from_metrics,
    context_usage_value_contains_sensitive_data,
    public_context_usage_from_metrics,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations import history_rebuilder
from agentflow_core.database.base import AGENT_LAB_ORIGIN_TYPE
from agentflow_core.database.connection import get_database
from agentflow_core.database.execution_metric_store import ExecutionMetricStore
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text, redact_value
from agentflow_core.streaming.artifact_draft_projection import (
    load_artifact_privacy_context,
    public_model_messages,
    withhold_drafts_from_parts,
)

logger = get_logger()

router = APIRouter()


@router.get("/{conversation_id}/llm-format", response_model=ConversationLlmFormatResponse)
async def get_conversation_llm_format(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_debug_principal),
) -> ConversationLlmFormatResponse:
    """
    Get conversation history in the exact format passed to the LLM.

    This endpoint returns the conversation messages exactly as they would be
    formatted and sent to the LLM, including:
    - System messages
    - User messages
    - Assistant messages with tool calls
    - Tool response messages

    Additionally, it reconstructs the conversation state at each turn to show
    what context was available when each message was generated.

    This is useful for debugging and understanding what context the LLM receives.

    Args:
        conversation_id: The unique conversation identifier

    Returns:
        Complete conversation debug information including:
        - Final conversation state (all messages)
        - Per-turn context (what was passed to agent for each message)
    """
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
    )

    conv_parts, llm_history, artifact_privacy = await asyncio.gather(
        ConversationService.get_conversation_parts(conversation_id, limit=None, omit_summarized_tool_output=True),
        history_rebuilder.rebuild(conversation_id, parent_call_id=None),
        load_artifact_privacy_context(conversation_id),
    )
    llm_messages = []
    for h in llm_history:
        role = h.get("role")
        role = getattr(role, "value", role)
        llm_messages.append(
            {
                "role": role,
                "content": h.get("content", ""),
                **({"tool_calls": h["tool_calls"]} if "tool_calls" in h else {}),
                **({"tool_call_id": h["tool_call_id"]} if "tool_call_id" in h else {}),
                **({"name": h["name"]} if "name" in h else {}),
            }
        )

    public_messages = withhold_artifact_drafts(
        public_model_messages(llm_messages, artifact_privacy), artifact_privacy.draft_ids, historical_snapshots=True
    )
    reconstruction_note = "Reconstructed from conversation_parts"
    if public_messages != llm_messages:
        reconstruction_note += (
            "; artifact-private payloads withheld from this public projection, not exact provider input"
        )
    # Provider messages above are diagnostic input evidence; these separate
    # assistant-part displays use only the authority saved on each response.
    conv_parts = withhold_drafts_from_parts(conv_parts, artifact_privacy)
    conv_parts = await expand_visible_citation_parts(conv_parts, surface="llm_format_part_display")
    raw_parts = [
        {
            "id": p.id,
            "part_type": p.part_type,
            "seq": p.seq,
            "content": p.content,
            "input_data": p.input_data,
            "call_id": p.call_id,
            "parent_call_id": p.parent_call_id,
            "tool_name": p.tool_name,
            "status": p.status,
            "enrichment_data": p.enrichment_data,
            "feedback": p.feedback,
            "feedback_updated_at": _to_iso(p.feedback_updated_at),
        }
        for p in conv_parts
    ]

    return ConversationLlmFormatResponse(
        conversation_id=conversation_id,
        source="conversation_parts",
        message_count=len(llm_messages),
        final_state=ConversationLlmFinalStateResponse(
            messages=[ConversationLlmMessageResponse(**message) for message in public_messages],
            note=reconstruction_note,
        ),
        raw_parts=[ConversationLlmRawPartResponse(**part) for part in raw_parts],
    )


@router.get(
    "/{conversation_id}/calls/{call_id}/request-snapshot",
    response_model=ConversationRequestSnapshotResponse,
)
async def get_conversation_call_request_snapshot(
    conversation_id: str = Path(..., description="The conversation ID"),
    call_id: str = Path(..., description="The provider call ID"),
    usage_event_key: Annotated[
        str | None, Query(min_length=1, description="One usage event of this call; reads that request, not the latest.")
    ] = None,
    current_user: AuthenticatedPrincipal = Depends(get_conversation_debug_principal),
) -> ConversationRequestSnapshotResponse:
    """Return the stored provider request snapshot for one call, or for one of its usage events."""
    await require_conversation_access(conversation_id, current_user.user_id)
    try:
        payload = await get_public_request_snapshot(conversation_id, call_id, usage_event_key=usage_event_key)
    except RequestSnapshotWithheld as exc:
        message = "The exact request snapshot contains private artifact authoring payloads."
        error_detail = {"code": "artifact_private_snapshot_withheld", "message": message}
        raise ApiError(
            403, ErrorCode.ARTIFACT_PRIVATE_SNAPSHOT_WITHHELD, message, error_detail, legacy_detail=error_detail
        ) from exc
    if payload is None:
        raise ApiError(
            404, ErrorCode.CONVERSATION_REQUEST_SNAPSHOT_NOT_FOUND, f"Request snapshot for call {call_id} not found"
        )
    return ConversationRequestSnapshotResponse(
        conversation_id=conversation_id,
        call_id=call_id,
        source="llm_request_snapshots",
        snapshot=payload,
    )


@router.get("/{conversation_id}/trace", response_model=ConversationTraceResponse)
async def get_conversation_trace_view(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_debug_principal),
) -> ConversationTraceResponse:
    """Return joined request snapshot metadata, usage, phase timings, and parts."""
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
    )

    return ConversationTraceResponse(**await get_conversation_trace(conversation_id))


@router.get("/{conversation_id}/context-usage/{call_id}", response_model=ConversationContextUsageDetailResponse)
async def get_conversation_context_usage_detail(
    conversation_id: str = Path(..., description="The conversation ID"),
    call_id: str = Path(..., description="The assistant execution call ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> ConversationContextUsageDetailResponse:
    """Return captured context detail with private items redacted.

    Agent Lab candidate conversations remain addressable by their ownership
    contract. Ordinary conversations must prove that the
    execution was explicitly captured with ``request.debug``.
    """
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
    )
    conversation = await ConversationService.get_conversation(conversation_id)
    if conversation is None:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation '{conversation_id}' not found")
    is_agent_lab_candidate = is_agent_lab_candidate_conversation(conversation)
    if getattr(conversation, "origin_type", None) == AGENT_LAB_ORIGIN_TYPE and not is_agent_lab_candidate:
        raise ApiError(
            404,
            ErrorCode.AGENT_LAB_CANDIDATE_CONVERSATION_NOT_FOUND,
            f"Conversation '{conversation_id}' is not an Agent Lab candidate conversation",
        )

    db = await get_database()
    metrics = await ExecutionMetricStore(db).get_execution_metrics(call_id)
    metric = next((item for item in metrics if item.conversation_id == conversation_id), None)
    if metric is None:
        raise ApiError(
            404, ErrorCode.CONVERSATION_CONTEXT_USAGE_NOT_FOUND, f"Context usage for call {call_id} not found"
        )

    custom_metrics = metric.custom_metrics or {}
    if not is_agent_lab_candidate and custom_metrics.get(DEBUG_CAPTURE_METRIC_KEY) is not True:
        raise ApiError(
            404,
            ErrorCode.CONVERSATION_CONTEXT_USAGE_NOT_FOUND,
            f"Context usage for call {call_id} was not captured in debug mode",
        )
    summary = public_context_usage_from_metrics(custom_metrics)
    detail = context_usage_detail_from_metrics(custom_metrics)
    if summary is None or detail is None:
        raise ApiError(
            404, ErrorCode.CONVERSATION_CONTEXT_USAGE_NOT_FOUND, f"Context usage for call {call_id} not found"
        )

    privacy_call_ids = [call_id]
    assistant_tool_call_ids_by_item: dict[int, tuple[list[str], bool]] = {}
    for category in detail["categories"]:
        for item in category["items"]:
            if item["source_type"] == "tool":
                tool_call_id = item["metadata"].get("tool_call_id")
                if isinstance(tool_call_id, str) and tool_call_id and tool_call_id == tool_call_id.strip():
                    privacy_call_ids.append(tool_call_id)
            elif item["source_type"] == "assistant":
                assistant_call_ids, invalid = context_usage_assistant_call_ids(item)
                assistant_tool_call_ids_by_item[id(item)] = (assistant_call_ids, invalid)
                privacy_call_ids.extend(assistant_call_ids)
    privacy = await load_artifact_privacy_context(conversation_id, call_ids=list(dict.fromkeys(privacy_call_ids)))
    private_call_ids = privacy.private_result_call_ids | frozenset(privacy.producer_types)
    redactions = _redact_context_items(
        detail=detail,
        assistant_tool_call_ids_by_item=assistant_tool_call_ids_by_item,
        private_call_ids=private_call_ids,
        privacy=privacy,
        call_id=call_id,
    )

    # The stored detail includes separate item copies; never return an unprojected ordered view.
    detail["ordered_items"] = sorted(
        (item for category in detail["categories"] for item in category["items"]),
        key=lambda item: item["render_order"],
    )
    if redactions:
        logger.info(
            "Redacted captured response context",
            event="context_usage_items_redacted",
            data={"conversation_id": conversation_id, "call_id": call_id, "categories": redactions},
        )

    return ConversationContextUsageDetailResponse(
        conversation_id=conversation_id,
        call_id=call_id,
        source="execution_metrics.custom_metrics",
        summary=ConversationContextUsageSummaryResponse(**summary),
        detail=ConversationContextUsageDetailPayloadResponse(**detail),
    )


def _redact_context_items(
    *,
    detail,
    assistant_tool_call_ids_by_item: dict[int, tuple[list[str], bool]],
    private_call_ids,
    privacy,
    call_id: str,
) -> dict[str, dict[str, int]]:
    redactions: dict[str, dict[str, int]] = {}
    for category in detail["categories"]:
        for item in category["items"]:
            content = item["content"]
            stored_metadata = item["metadata"]
            scan_version = stored_metadata.get("_privacy_scan_version")
            scan_result = stored_metadata.get("_contains_sensitive_data")
            structured_secret = scan_result is True
            scan_state_invalid = (scan_version is None) != (scan_result is None) or (
                scan_version is not None
                and (
                    type(scan_version) is not int
                    or scan_version != CONTEXT_USAGE_PRIVACY_SCAN_VERSION
                    or type(scan_result) is not bool
                )
            )
            assistant_call_ids, assistant_call_ids_invalid = assistant_tool_call_ids_by_item.get(id(item), ([], False))
            assistant_arguments_private = bool(private_call_ids.intersection(assistant_call_ids))
            if scan_version is None and scan_result is None:
                structured_secret = context_usage_value_contains_sensitive_data(content) or any(
                    context_usage_value_contains_sensitive_data(value) for value in context_usage_json_segments(content)
                )
            metadata = {
                key: value
                for key, value in stored_metadata.items()
                if key not in {"_privacy_scan_version", "_contains_sensitive_data", "_assistant_tool_call_ids"}
            }
            item["metadata"] = metadata
            message = {"role": item["source_type"], "content": content}
            identity_keys = {"tool_call_id", "tool_use_id", "call_id"}
            present_identity_keys = identity_keys.intersection(metadata)
            private_result_identity_key = "tool_call_id" if item["source_type"] == "tool" else None
            identity_metadata_invalid = bool(
                present_identity_keys - ({private_result_identity_key} if private_result_identity_key else set())
            )
            if private_result_identity_key is not None and private_result_identity_key in metadata:
                message[private_result_identity_key] = metadata[private_result_identity_key]
            private_result = public_model_messages(message, privacy) != message
            private_result_identity = metadata.get(private_result_identity_key)
            missing_tool_identity = (
                private_result_identity_key is not None
                and privacy.private_result_call_ids
                and private_result_identity is None
            )
            if private_result_identity is not None and (
                not isinstance(private_result_identity, str)
                or not private_result_identity
                or private_result_identity != private_result_identity.strip()
            ):
                identity_metadata_invalid = True
            if item["source_type"] == "assistant" and assistant_call_ids_invalid:
                identity_metadata_invalid = True
            historical_snapshots = call_id in privacy.delegated_call_ids
            projected_content = withhold_artifact_drafts(
                content,
                privacy.draft_ids,
                historical_snapshots=historical_snapshots,
            )
            structured_draft_content = False
            for value in context_usage_json_segments(content):
                if item["source_type"] == "assistant" and isinstance(value, list):
                    for tool_call in value:
                        if not isinstance(tool_call, dict) or not isinstance(tool_call.get("function"), dict):
                            continue
                        tool_call_id = tool_call.get("id")
                        call_is_delegated = isinstance(tool_call_id, str) and tool_call_id in privacy.delegated_call_ids
                        if (
                            withhold_artifact_drafts(
                                tool_call,
                                privacy.draft_ids,
                                historical_snapshots=call_is_delegated,
                            )
                            != tool_call
                        ):
                            structured_draft_content = True
                            break
                    if structured_draft_content:
                        break
                elif (
                    withhold_artifact_drafts(
                        value,
                        privacy.draft_ids,
                        historical_snapshots=historical_snapshots,
                    )
                    != value
                ):
                    structured_draft_content = True
                    break
            projected_metadata = withhold_artifact_drafts(
                metadata,
                privacy.draft_ids,
                historical_snapshots=historical_snapshots,
            )
            max_depth, max_items, max_string = context_metadata_redaction_limits(metadata)
            redacted_metadata = redact_value(
                metadata,
                max_depth=max_depth,
                max_items=max_items,
                max_string=max_string,
            )
            if scan_state_invalid or identity_metadata_invalid or missing_tool_identity:
                reason = "unverified_provenance"
                explanation = "privacy provenance could not be verified"
            elif (
                private_result
                or assistant_arguments_private
                or projected_content != content
                or structured_draft_content
                or projected_metadata != metadata
            ):
                reason = "private_artifact"
                explanation = "private artifact data"
            elif (
                structured_secret
                or redact_text(content, max_chars=max(1, len(content))) != content
                or redacted_metadata != metadata
                or context_usage_value_contains_sensitive_data(item["label"])
            ):
                reason = "sensitive_data"
                explanation = "potential credential data"
            else:
                continue
            item["label"] = "Redacted context item"
            item["content"] = f"[Redacted: {explanation}.]"
            item["metadata"] = {"redaction_reason": reason}
            category_redactions = redactions.setdefault(category["id"], {})
            category_redactions[reason] = category_redactions.get(reason, 0) + 1
    return redactions
