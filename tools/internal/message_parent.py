"""Direct replay of saved calls made before agent messaging was consolidated."""

from typing import Any

from framework import ToolRuntimeContext, tool
from framework.artifacts import ProgressPhrase
from framework.services.agent_message_service import send_parent_message
from framework.services.sub_agent_messaging_service import (
    AgentMessage,
    MessageMode,
    SendAndWaitTimeout,
)


@tool(
    concurrency="coordination",
    label="Message Parent Agent",
    runtime_visibility="direct_only",
    requires_background_run=True,
    progress_updates=(
        ProgressPhrase(phase="messaging", status="Messaging the parent agent..."),
        ProgressPhrase(phase="waiting", status="Waiting for the parent agent to reply..."),
    ),
    tags=["sub_agent", "background", "capability"],
    group="Agent Capabilities",
    icon="chat_bubble_left_right",
    description="Replay a saved parent-message call. New calls use message_agent with a parent recipient.",
)
async def message_parent(
    message: AgentMessage,
    mode: MessageMode = "send",
    timeout_seconds: SendAndWaitTimeout = None,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Replay a persisted call using the shared parent-delivery contract."""
    return await send_parent_message(
        message=message, mode=mode, timeout_seconds=timeout_seconds, runtime=runtime, tool_name="message_parent"
    )
