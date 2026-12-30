from agentflow_core.agents.new_agent_template import NEW_AGENT_DEFAULT_ARTIFACT_TYPES
from agentflow_core.artifacts import compute_artifact_preview
from agentflow_core.artifacts.defaults import get_artifact_default, load_artifact_defaults
from agentflow_core.bundled.tools.data.execute_code import execute_code
from agentflow_core.tool_catalog import is_default_for_new_agent
from tests.fixtures.artifact_contracts import MINIMAL_CONTENT_BY_TYPE

load_artifact_defaults()


def test_code_execution_result_preview_names_outcome_and_dataset():
    content = {
        **MINIMAL_CONTENT_BY_TYPE["code_execution_result"],
        "status": "error",
        "result": None,
        "error": "Traceback (most recent call last):\n  File \"<analysis>\", line 1\nKeyError: 'amount'",
        "execution_time": 1.5,
        "dataset": {"cache_id": "cr_0123456789ab", "rows": 1200, "truncated": False},
    }

    preview = compute_artifact_preview("code_execution_result", content)

    assert preview is not None
    assert preview["title"] == "Python execution"
    assert preview["subtitle"] == "1,200 rows from cr_0123456789ab · 1.50 s"
    assert preview["error_preview"].endswith("KeyError: 'amount'")
    assert preview["result_preview"] is None


def test_code_execution_result_follows_the_execute_code_assignment():
    default = get_artifact_default("code_execution_result")

    assert default is not None
    assert default.default_agents == []
    assert "code_execution_result" not in NEW_AGENT_DEFAULT_ARTIFACT_TYPES
    assert not is_default_for_new_agent("execute_code")
    assert execute_code.get().required_artifacts == frozenset({"code_execution_result"})
