import pytest

from tools.data.python_analysis import python_analysis

# Mark all tests in this module
pytestmark = [pytest.mark.smoke, pytest.mark.unit]


def test_python_analysis_simple_print_and_result():
    code = """
print("hello world")
result = {"a": 1}
"""
    resp = python_analysis(code=code)
    assert isinstance(resp, dict)
    assert resp.get("status") == "success"
    # Final parsed result should be present
    assert resp.get("result") == {"result": {"a": 1}}


def test_python_analysis_reports_errors():
    code = """
raise ValueError("boom")
"""
    resp = python_analysis(code=code)
    assert isinstance(resp, dict)
    assert resp.get("status") == "error"
    # Should include message about failure
    assert (
        "failed" in resp.get("message", "").lower()
        or "error" in resp.get("message", "").lower()
    )
