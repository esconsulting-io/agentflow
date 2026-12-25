from __future__ import annotations

from agentflow_core.tools.retired import retired_tool_error


def test_reissued_update_plan_call_names_the_artifact_editor() -> None:
    error = retired_tool_error("update_plan")
    assert error is not None
    assert error.error_type == "TOOL_RETIRED"
    assert "read_artifact" in str(error) and "update_artifact" in str(error)
