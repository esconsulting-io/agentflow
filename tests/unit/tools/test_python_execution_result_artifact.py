import pytest

from framework.agents.new_agent_template import NEW_AGENT_DEFAULT_ARTIFACT_TYPES
from framework.artifacts import compute_artifact_preview
from framework.artifacts.defaults import get_artifact_default, load_artifact_defaults
from framework.tools.catalog import is_default_for_new_agent
from tests.fixtures.artifact_contracts import MINIMAL_CONTENT_BY_TYPE
from tools.data.python_analysis import python_analysis

pytestmark = [pytest.mark.unit, pytest.mark.smoke]

load_artifact_defaults()


def test_python_execution_result_preview_names_outcome_and_dataset():
    content = {
        **MINIMAL_CONTENT_BY_TYPE["python_execution_result"],
        "status": "error",
        "result": None,
        "error": "Traceback (most recent call last):\n  File \"<analysis>\", line 1\nKeyError: 'amount'",
        "execution_time": 1.5,
        "dataset": {"cache_id": "cr_0123456789ab", "rows": 1200, "truncated": False},
    }

    preview = compute_artifact_preview("python_execution_result", content)

    assert preview is not None
    assert preview["title"] == "Python failed"
    assert preview["subtitle"] == "1,200 rows from cr_0123456789ab · 1.50 s"
    assert preview["error_preview"].endswith("KeyError: 'amount'")
    assert preview["result_preview"] is None


def test_python_execution_result_follows_the_python_analysis_assignment():
    default = get_artifact_default("python_execution_result")

    assert default is not None
    assert default.default_agents == []
    assert "python_execution_result" not in NEW_AGENT_DEFAULT_ARTIFACT_TYPES
    assert not is_default_for_new_agent("python_analysis")
    assert python_analysis.get().required_artifacts == frozenset({"python_execution_result"})
