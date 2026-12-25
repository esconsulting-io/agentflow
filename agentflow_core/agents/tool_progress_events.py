"""Synthetic progress events for tools that declare no live progress of their own."""

from typing import Any

from agentflow_core.live_content import TOOL_PROGRESS_CONTENT_TYPE
from agentflow_core.models.executable import Event, EventMetadata, ExecutionContext
from agentflow_core.tools.progress import ToolProgress


def _has_declared_progress(tool_obj: Any, *, is_sub_agent: bool) -> bool:
    if tool_obj is None:
        return False
    if is_sub_agent:
        return bool(type(tool_obj)._sub_agent_definition.progress_phrases)
    progress_updates = getattr(tool_obj, "progress_updates", None)
    if progress_updates is None:
        # Lightweight test doubles or custom executable shims may stream their
        # own live progress without exposing Tool's declarative attribute. Treat
        # unknown non-Tool surfaces as self-managed; real Tool instances always
        # define ``progress_updates``.
        return True
    return bool(progress_updates)


def _synthetic_progress_event(
    *,
    context: ExecutionContext,
    tool_call_id: str,
    tool_name: str,
    phase: str,
    status: str,
    display_metadata: dict[str, Any] | None,
) -> Event:
    payload = ToolProgress(phase=phase, status=status)
    metadata = EventMetadata(
        icon=(display_metadata or {}).get("icon"),
        icon_color=(display_metadata or {}).get("icon_color"),
        animation_type=(display_metadata or {}).get("animation_type"),
        display_name=(display_metadata or {}).get("display_name") or tool_name,
        description=(display_metadata or {}).get("description"),
        content_type=TOOL_PROGRESS_CONTENT_TYPE,
        show_prompt_to_user=(display_metadata or {}).get("show_prompt_to_user", False),
        show_in_timeline=(display_metadata or {}).get("show_in_timeline", True),
        show_in_panel=False,
        source_type=(display_metadata or {}).get("source_type"),
        additional_data={"live_output": True, "synthetic_progress": True},
    )
    return Event.delta(
        call_id=tool_call_id,
        content=payload.model_dump(),
        parent_call_id=context.call_id,
        root_call_id=context.root_call_id,
        metadata=metadata,
        seq=context.next_seq(),
    )
