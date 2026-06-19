import pytest

from framework.toolkits import ToolKitTool, build_toolkit_manifest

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
            tools=["syncly_toolkit_ping"],  # type: ignore[list-item]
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
