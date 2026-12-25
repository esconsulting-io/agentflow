"""Reads shared by conversation replay and the application service."""

from collections.abc import Collection
from typing import Any

from agentflow_core.batch.background_follow_up import background_follow_up_call_id, background_follow_up_seed_part_id
from agentflow_core.context.child_notice import CHILD_NOTICE_RESULT_KEY, ChildNoticeResult
from agentflow_core.database.base import ConversationHistoryCursor, ConversationPartData
from agentflow_core.database.child_notice_receipts import is_root_receipt
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_call_store import ConversationCallStore
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from agentflow_core.database.conversation_read_store import ConversationReadStore
from agentflow_core.execution.runtime_partition import current_runtime_scope_partition
from agentflow_core.utils.json_types import JsonObject


def attach_child_notice_result(message: JsonObject, part: Any) -> None:
    """Project only a canonical persisted root receipt, never client message metadata."""

    if part.extra_metadata is None or CHILD_NOTICE_RESULT_KEY not in part.extra_metadata:
        return
    if is_root_receipt(
        part_type=part.part_type, parent_call_id=part.parent_call_id, extra_metadata=part.extra_metadata
    ):
        task_id = part.extra_metadata["task_id"]
        recipient_task_id = part.extra_metadata.get("recipient_task_id", task_id)
        result = ChildNoticeResult.model_validate(part.extra_metadata[CHILD_NOTICE_RESULT_KEY])
        if (
            part.id != background_follow_up_seed_part_id(task_id)
            or part.root_call_id != background_follow_up_call_id(task_id)
            or result.tool_call_id != part.extra_metadata["child_call_id"]
            or result.task_id not in (None, recipient_task_id)
        ):
            raise ValueError("Child notice result requires its canonical persisted source identity")
        message[CHILD_NOTICE_RESULT_KEY] = result.model_copy(update={"task_id": recipient_task_id})


class ConversationHistoryReader:
    """Fetch replay data in the current tenant and runtime partition."""

    @staticmethod
    async def get_history_cursor(conversation_id: str) -> ConversationHistoryCursor | None:
        """Internal history freshness read; never a grant or content lookup."""
        db = await get_database()
        return await ConversationReadStore(db).get_conversation_history_cursor(
            conversation_id, scope_partition_key=current_runtime_scope_partition()
        )

    @staticmethod
    async def get_conversation_parts(
        conversation_id: str,
        parent_call_id: str | None = "__unset__",
        limit: int | None = None,
        min_seq: int | None = None,
        part_type: str | None = None,
        part_types: Collection[str] | None = None,
        root_call_id: str | None = None,
        extra_metadata_contains: JsonObject | None = None,
        include_replaced: bool = False,
        omit_summarized_tool_output: bool = False,
        *,
        max_seq: int | None = None,
        hydrate_trace_payloads: bool = True,
        newest_first: bool = False,
        root_scope_only: bool = False,
        session: Any | None = None,
    ) -> list[ConversationPartData]:
        """Get conversation parts, optionally filtered by parent_call_id.

        ``omit_summarized_tool_output`` leaves ``output_data`` unloaded (``None``)
        on tool_response rows whose cached summary stands in for it, for readers
        such as the timeline that render the summary instead of the full output.

        Canonical replay readers should rely on the unbounded default; ``limit`` caps
        the read and ``min_seq`` continues it.
        If min_seq is provided, only parts with seq > min_seq are returned.
        If max_seq is provided, only parts with seq <= max_seq are returned.
        If part_type (exact) or part_types (any-of set) or root_call_id are
        provided, only matching rows are returned.
        If ``include_replaced`` is true, the active-view filter is bypassed —
        cancellation needs to see replaced rows whose underlying execution may
        still be running. LLM replay skips diagnostic payload hydration while
        retaining every row for cache cursor accounting.
        """
        return await ConversationPartReadStore(await get_database()).get_conversation_parts(
            conversation_id,
            parent_call_id=parent_call_id,
            limit=limit,
            min_seq=min_seq,
            max_seq=max_seq,
            part_type=part_type,
            part_types=part_types,
            root_call_id=root_call_id,
            extra_metadata_contains=extra_metadata_contains,
            include_replaced=include_replaced,
            omit_summarized_tool_output=omit_summarized_tool_output,
            hydrate_trace_payloads=hydrate_trace_payloads,
            newest_first=newest_first,
            root_scope_only=root_scope_only,
            session=session,
        )

    @staticmethod
    async def get_finished_sub_agent_invocation_call_ids(
        conversation_id: str,
        tool_name: str,
        before_seq: int,
    ) -> list[str]:
        """Get the sorted call_ids of finished prior invocations of a named sub-agent."""
        calls = ConversationCallStore(await get_database())
        return await calls.get_finished_sub_agent_invocation_call_ids(conversation_id, tool_name, before_seq)

    @staticmethod
    async def get_sub_agent_history(
        conversation_id: str,
        tool_name: str,
        before_seq: int,
        *,
        min_seq: int | None = None,
    ) -> list[ConversationPartData]:
        """Get scoped sub-agent conversation history from finished previous invocations."""
        calls = ConversationCallStore(await get_database())
        return await calls.get_sub_agent_history_parts(conversation_id, tool_name, before_seq, min_seq=min_seq)
