from __future__ import annotations

import uuid

import pytest

from agentflow_core.connections.requirements import Connection
from agentflow_core.decorators.exceptions import InvalidDefinitionError
from agentflow_core.decorators.tool import tool
from agentflow_core.tools.runtime_context import ToolRuntimeContext


def test_workspace_requirements_are_validated_when_the_tool_is_defined() -> None:
    """Fails when a workspace requirement names a provider that is not an API-key integration, a capability the
    provider does not declare, a non-selectable capability without a provider, or is declared alongside
    integration_dependencies."""
    with pytest.raises(ValueError, match="API-key integrations"):
        Connection("slack_agent", capabilities=["channels_read"], owner="workspace")
    with pytest.raises(ValueError, match="does not declare capabilities"):
        Connection("youtube", capabilities=["company_news"], owner="workspace")
    with pytest.raises(ValueError, match="selectable capability"):
        Connection(capabilities=["video_search"], owner="workspace")
    with pytest.raises(InvalidDefinitionError, match="must not also declare integration_dependencies"):

        @tool(
            name=f"workspace_key_both_{uuid.uuid4().hex[:8]}",
            auth="internal",
            integration_dependencies=({"provider_id": "youtube", "capability": "video_search"},),
            requires=[Connection("youtube", capabilities=["video_search"], owner="workspace")],
        )
        async def both(query: str, *, runtime: ToolRuntimeContext) -> str:
            """Search.

            Args:
                query: Query.
            """
            return query
