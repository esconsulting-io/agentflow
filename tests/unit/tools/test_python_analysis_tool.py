from types import SimpleNamespace

import pytest

from tools.data import python_analysis as python_analysis_module

# Mark all tests in this module
pytestmark = [pytest.mark.smoke, pytest.mark.unit]


class _FakeSecureExecutor:
    last_mode = None

    def __init__(self, timeout, mode):
        self.timeout = timeout
        self.mode = mode
        type(self).last_mode = mode

    def execute_securely(self, code, function_name, args, kwargs):
        return SimpleNamespace(
            success=True,
            output='analysis log\n{"result": {"a": 1}}',
            error=None,
            execution_time=0.123,
        )


class _FailingSecureExecutor:
    def __init__(self, timeout, mode):
        self.timeout = timeout
        self.mode = mode

    def execute_securely(self, code, function_name, args, kwargs):
        return SimpleNamespace(
            success=False,
            output="partial output",
            error="boom",
            execution_time=0.456,
        )


def test_python_analysis_simple_result(monkeypatch):
    _FakeSecureExecutor.last_mode = None
    monkeypatch.setattr(python_analysis_module, "SecureExecutor", _FakeSecureExecutor)
    monkeypatch.setattr(python_analysis_module, "get_duckdb_connection", lambda: object())

    resp = python_analysis_module.python_analysis(code='result = {"a": 1}')

    assert isinstance(resp, dict)
    assert resp.get("status") == "success"
    assert resp.get("result") == {"result": {"a": 1}}
    assert resp.get("output") == "analysis log\nAnalysis completed successfully!"
    assert resp.get("stdout") == "analysis log"
    assert _FakeSecureExecutor.last_mode == "auto"


def test_python_analysis_reports_executor_errors(monkeypatch):
    monkeypatch.setattr(python_analysis_module, "SecureExecutor", _FailingSecureExecutor)
    monkeypatch.setattr(python_analysis_module, "get_duckdb_connection", lambda: object())

    resp = python_analysis_module.python_analysis(code='result = {"a": 1}')

    assert isinstance(resp, dict)
    assert resp.get("status") == "error"
    assert resp.get("message") == "Python execution failed: boom"
    assert resp.get("output") == "partial output"
    assert resp.get("execution_time") == 0.456
