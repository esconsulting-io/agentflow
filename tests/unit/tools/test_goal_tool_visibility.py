from framework.registry import tool_registry
from tools.goals import GOAL_STATE_TOOL_NAMES
import tools.goals.artifact_creation  # noqa: F401
import tools.goals.artifact_response  # noqa: F401
import tools.goals.lifecycle  # noqa: F401
import tools.goals.primitives  # noqa: F401


def test_only_goal_activation_tools_are_visible_without_an_active_goal() -> None:
    visibility = {name: tool_registry.get_tool(name).runtime_visibility for name in GOAL_STATE_TOOL_NAMES}

    assert visibility == {
        name: "always" if name in {"start_goal", "reopen_goal", "search_workflow_events"} else "goal_mode"
        for name in GOAL_STATE_TOOL_NAMES
    }
