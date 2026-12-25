"""Direct replay of saved calls made before agent messaging was consolidated."""

from typing import Any

from agentflow_core import ToolRuntimeContext, tool
from agentflow_core.artifacts import ProgressPhrase
from agentflow_core.conversations.agent_message_service import send_parent_message
from agentflow_core.conversations.sub_agent_messaging_service import (
    AgentMessage,
)


@tool(
    concurrency="coordination",
    label="Message Parent Agent",
    runtime_visibility="direct_only",
    requires_background_run=True,
    progress_updates=(ProgressPhrase(phase="messaging", status="Messaging the parent agent..."),),
    tags=["sub_agent", "background", "capability"],
    group="Agent Capabilities",
    icon="chat_bubble_left_right",
    description="Send an asynchronous parent message using the historical name. New calls use message_agent.",
)
async def message_parent(
    message: AgentMessage,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Replay a persisted call using the shared parent-delivery contract."""
    return await send_parent_message(message=message, runtime=runtime, tool_name="message_parent")
