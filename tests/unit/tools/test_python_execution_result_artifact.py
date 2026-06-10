import pytest

from framework.artifacts import compute_artifact_preview
from framework.artifacts.defaults import get_artifact_default, load_artifact_defaults
from framework.tools.result_summarizers import _REGISTRY as RESULT_SUMMARIZER_REGISTRY

pytestmark = [pytest.mark.unit, pytest.mark.smoke]

load_artifact_defaults()


def test_python_execution_result_preview_includes_code_and_output():
    preview = compute_artifact_preview(
        "python_execution_result",
        {
            "status": "success",
            "code_executed": "print('hello')",
            "stdout": "hello\n",
            "result": {"rows": 3},
            "execution_time": 0.12,
            "filename": "analysis.py",
        },
    )

    assert preview is not None
    assert preview["title"] == "Python completed"
    assert preview["status"] == "success"
    assert preview["has_code"] is True
    assert preview["has_output"] is True
    assert preview["stdout_preview"] == "hello"
    assert preview["code_preview"] == "print('hello')"
    assert preview["filename"] == "analysis.py"


def test_python_execution_result_preview_marks_errors():
    preview = compute_artifact_preview(
        "python_execution_result",
        {
            "status": "error",
            "code_executed": "raise RuntimeError('boom')",
            "stderr": "RuntimeError: boom",
            "return_code": 1,
        },
    )

    assert preview is not None
    assert preview["title"] == "Python failed"
    assert preview["has_error"] is True
    assert preview["has_output"] is True
    assert preview["stderr_preview"] == "RuntimeError: boom"


def test_python_execution_result_is_not_live_until_sandboxed_tools_are_enabled():
    default = get_artifact_default("python_execution_result")

    assert default is not None
    assert default.default_agents == ["MainAgent"]
    assert default.auto_open == "on_complete"
    assert "python_runner" not in RESULT_SUMMARIZER_REGISTRY
    assert "python_analysis" not in RESULT_SUMMARIZER_REGISTRY
    assert "python_stats" not in RESULT_SUMMARIZER_REGISTRY
