from unittest.mock import AsyncMock, patch

import pytest

from framework.exceptions import ToolError
from framework.services.artifact_service import ArtifactService
from framework.tools.runtime_context import build_tool_runtime_context
from tools.internal._model_panel_artifacts import (
    complete_model_panel_artifact,
    mark_model_panel_state,
    update_model_panel_artifact,
)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_update_model_panel_artifact_requires_persisted_content() -> None:
    with (
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(return_value=None)),
        pytest.raises(RuntimeError, match="updating content"),
    ):
        await update_model_panel_artifact("art_1", {"answer": "partial"}, "message_1")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_complete_model_panel_artifact_requires_persisted_terminal_state() -> None:
    with (
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(return_value=object())),
        patch.object(ArtifactService, "update_artifact_state", new=AsyncMock(return_value=None)),
        pytest.raises(RuntimeError, match="marking it complete"),
    ):
        await complete_model_panel_artifact("art_1", {"answer": "done"}, "message_1")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_mark_model_panel_state_requires_persisted_state() -> None:
    with (
        patch.object(ArtifactService, "update_artifact_content", new=AsyncMock(return_value=object())),
        patch.object(ArtifactService, "update_artifact_state", new=AsyncMock(return_value=None)),
        pytest.raises(RuntimeError, match="marking it error"),
    ):
        await mark_model_panel_state(
            "art_1",
            {"answer": "partial"},
            "message_1",
            stream_status="error",
        )


@pytest.mark.parametrize("tool_name", ["model_council", "model_election"])
@pytest.mark.parametrize(
    ("invalid_values", "message", "error_type"),
    [
        ({"question": "   "}, "question is required", "ToolError"),
        ({"council_size": 99}, "council_size must be between 2 and 5", "ToolError"),
        ({"deliberation_style": "not-a-style"}, "deliberation_style must be one of", "INVALID_DELIBERATION_STYLE"),
    ],
)
@pytest.mark.unit
@pytest.mark.asyncio
async def test_panel_tools_validate_shared_parameters_at_the_tool_boundary(
    tool_name: str,
    invalid_values: dict[str, object],
    message: str,
    error_type: str,
) -> None:
    """Both public tools must reject the same invalid shared parameters before I/O."""
    if tool_name == "model_council":
        from tools.internal.model_council import model_council

        panel_tool = model_council
        base_values: dict[str, object] = {"question": "Should we ship?"}
    else:
        from tools.internal.model_election import model_election

        panel_tool = model_election
        base_values = {"question": "Should we ship?", "ballot_type": "true_false"}

    base_values.update(invalid_values)
    runtime = build_tool_runtime_context(
        call_id="call_validation",
        conversation_id="conversation_validation",
        message_id="message_validation",
        tenant_id="tenant_validation",
    )

    with pytest.raises(ToolError, match=message) as exc_info:
        async for _ in panel_tool(**base_values, runtime=runtime):
            pass

    assert exc_info.value.tool_name == tool_name
    assert exc_info.value.error_type == error_type
