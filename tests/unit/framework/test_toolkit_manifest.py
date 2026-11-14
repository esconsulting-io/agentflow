import pytest

from framework import tool
from framework.toolkits import ToolKitTool, build_toolkit_manifest
from framework.tools.integration_dependencies import ToolIntegrationDependency

pytestmark = pytest.mark.unit


def test_build_toolkit_manifest_rejects_empty_tool_list() -> None:
    with pytest.raises(ValueError, match="at least one tool"):
        build_toolkit_manifest(
            toolkit_id="empty",
            name="Empty",
            version="0.1.0",
            description="No tools",
            tools=[],
        )


def test_build_toolkit_manifest_rejects_unsupported_mode() -> None:
    with pytest.raises(ValueError, match="mode must be 'local'"):
        build_toolkit_manifest(
            toolkit_id="remote",
            name="Remote",
            version="0.1.0",
            description="Remote mode is not implemented by the local proof helper",
            tools=[ToolKitTool(name="missing_tool")],
            mode="remote",  # type: ignore[arg-type]
        )


def test_build_toolkit_manifest_requires_toolkit_tool_entries() -> None:
    with pytest.raises(TypeError, match="ToolKitTool instances"):
        build_toolkit_manifest(
            toolkit_id="bad",
            name="Bad",
            version="0.1.0",
            description="Malformed entries",
            tools=["not_a_toolkit_tool"],  # type: ignore[list-item]
        )


def test_build_toolkit_manifest_rejects_unregistered_tool_reference() -> None:
    with pytest.raises(ValueError, match="references unregistered tool '__missing_toolkit_test_tool__'"):
        build_toolkit_manifest(
            toolkit_id="missing",
            name="Missing",
            version="0.1.0",
            description="References a tool that has not been registered",
            tools=[ToolKitTool(name="__missing_toolkit_test_tool__")],
        )


def test_build_toolkit_manifest_includes_integration_dependencies(isolated_service_registry) -> None:  # noqa: ARG001
    @tool(
        name="toolkit_dependency_tool",
        integration_dependencies=(ToolIntegrationDependency(provider_id="perplexity", capability="web_search"),),
    )
    async def toolkit_dependency_tool(query: str) -> str:
        """Fixture toolkit dependency tool."""
        return query

    manifest = build_toolkit_manifest(
        toolkit_id="research",
        name="Research",
        version="0.1.0",
        description="Research tools",
        tools=[ToolKitTool(name=toolkit_dependency_tool.get().name, visible_to_agents=("MainAgent",))],
    )

    assert manifest["tools"][0]["integration_dependencies"] == [
        {
            "provider_id": "perplexity",
            "required": True,
            "visibility": "catalog",
            "capability": "web_search",
        }
    ]
