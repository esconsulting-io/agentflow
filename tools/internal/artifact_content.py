"""
Tool for retrieving full artifact content by artifact_id.

When artifact content is too large for the system_context summary, the
model receives a compact summary with the artifact_id. This tool lets
the agent retrieve the full original content for analysis.
"""

from typing import Any

from framework.decorators import tool
from framework.exceptions import ToolError
from framework.services.artifact_service import ArtifactService


@tool(
    agent=None,
    name="get_artifact_content",
    label="Get Artifact Content",
    description=(
        "Retrieve the full content of an artifact by its ID. "
        "Use this when an artifact summary in the conversation is insufficient "
        "and you need the complete data for analysis."
    ),
    tags=["artifact", "retrieval"],
    group="Agent Capabilities",
    icon="circle_stack",
)
async def get_artifact_content(
    artifact_id: str,
    **kwargs: Any,
) -> dict[str, Any]:
    """Retrieve full artifact content by artifact_id.

    Args:
        artifact_id: The artifact identifier (art_...) from the conversation.
    """
    artifact = await ArtifactService.get_artifact(artifact_id)
    if not artifact:
        raise ToolError(
            f"Artifact '{artifact_id}' not found.",
            tool_name="get_artifact_content",
        )

    return artifact.content if isinstance(artifact.content, dict) else {}
