import agentflow_core.bundled.tools.goals.artifact_response  # noqa: F401
import agentflow_core.bundled.tools.goals.lifecycle  # noqa: F401
import agentflow_core.bundled.tools.goals.primitives  # noqa: F401
from agentflow_core.goals import GOAL_STATE_TOOL_NAMES
from agentflow_core.tools.registry import tool_registry


def test_only_goal_activation_tools_are_visible_without_an_active_goal() -> None:
    visibility = {name: tool_registry.get_tool(name).runtime_visibility for name in GOAL_STATE_TOOL_NAMES}

    assert visibility == {
        name: "always" if name in {"start_goal", "reopen_goal"} else "goal_mode" for name in GOAL_STATE_TOOL_NAMES
    }
