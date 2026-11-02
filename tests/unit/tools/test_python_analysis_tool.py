import re
from types import SimpleNamespace

import pytest

from framework.exceptions import ToolError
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


class _RaisingSecureExecutor:
    def __init__(self, timeout, mode):
        self.timeout = timeout
        self.mode = mode

    def execute_securely(self, code, function_name, args, kwargs):
        raise RuntimeError("sandbox backend exploded")


class _ResultFieldSecureExecutor:
    def __init__(self, timeout, mode):
        self.timeout = timeout
        self.mode = mode

    def execute_securely(self, code, function_name, args, kwargs):
        return SimpleNamespace(
            success=True,
            result={"result": {"a": 1}},
            output='analysis log\n{"result": {"a": 1}}',
            error=None,
            execution_time=0.123,
        )


class _WasmStyleSecureExecutor:
    def __init__(self, timeout, mode):
        self.timeout = timeout
        self.mode = mode

    def execute_securely(self, code, function_name, args, kwargs):
        return SimpleNamespace(
            success=True,
            result='analysis log\n{"result": {"a": 1}}',
            output="",
            error=None,
            execution_time=0.123,
        )


def test_python_analysis_simple_result(monkeypatch):
    _FakeSecureExecutor.last_mode = None
    monkeypatch.setattr(python_analysis_module, "SecureExecutor", _FakeSecureExecutor)

    resp = python_analysis_module.python_analysis(code='result = {"a": 1}')

    assert isinstance(resp, dict)
    assert resp.get("status") == "success"
    assert resp.get("result") == {"result": {"a": 1}}
    assert resp.get("stdout") == "analysis log"
    assert "output" not in resp
    assert _FakeSecureExecutor.last_mode == "auto"


def test_python_analysis_reads_result_field(monkeypatch):
    monkeypatch.setattr(python_analysis_module, "SecureExecutor", _ResultFieldSecureExecutor)

    resp = python_analysis_module.python_analysis(code='result = {"a": 1}')

    assert resp["status"] == "success"
    assert resp["result"] == {"result": {"a": 1}}
    assert resp["stdout"] == "analysis log"


def test_python_analysis_reports_executor_errors(monkeypatch):
    monkeypatch.setattr(python_analysis_module, "SecureExecutor", _FailingSecureExecutor)

    with pytest.raises(ToolError, match="Python execution failed: boom") as exc_info:
        python_analysis_module.python_analysis(code='result = {"a": 1}')

    assert exc_info.value.details["stdout"] == "partial output"
    assert exc_info.value.details["execution_time"] == 0.456


def test_python_analysis_returns_structured_error_for_backend_exceptions(monkeypatch):
    monkeypatch.setattr(python_analysis_module, "SecureExecutor", _RaisingSecureExecutor)

    with pytest.raises(ToolError, match="Python execution failed: sandbox backend exploded"):
        python_analysis_module.python_analysis(code='result = {"a": 1}')


def test_python_analysis_rejects_unsafe_table_name(monkeypatch):
    monkeypatch.setattr(python_analysis_module, "SecureExecutor", _FakeSecureExecutor)

    with pytest.raises(ToolError, match="bare DuckDB identifier"):
        python_analysis_module.python_analysis(code='result = {"a": 1}', table_name="data_1; DROP TABLE data_2")


def test_python_analysis_rejects_padded_table_name(monkeypatch):
    monkeypatch.setattr(python_analysis_module, "SecureExecutor", _FakeSecureExecutor)

    with pytest.raises(ToolError, match="canonical, unpadded DuckDB identifier"):
        python_analysis_module.python_analysis(code='result = {"a": 1}', table_name=" data_1 ")


def test_python_analysis_allows_exact_common_imports(monkeypatch):
    monkeypatch.setattr(python_analysis_module, "SecureExecutor", _FakeSecureExecutor)

    resp = python_analysis_module.python_analysis(
        code="""
import pandas as pd
import numpy as np
from collections import Counter
from decimal import Decimal
from fractions import Fraction
import operator
result = {"ok": True}
"""
    )

    assert resp["status"] == "success"


def test_python_analysis_rejects_unpinned_third_party_imports():
    with pytest.raises(ToolError, match="Import 'matplotlib.pyplot' is not allowed"):
        python_analysis_module.python_analysis(
            code="""
import matplotlib.pyplot as plt
result = {"ok": True}
"""
        )


@pytest.mark.parametrize(
    "code",
    [
        'import os\nresult = {"cwd": os.getcwd()}',
        'import numpy as np\nimport os\nresult = {"cwd": os.getcwd()}',
        'import importlib\nos = importlib.import_module("os")',
        'exec("result = 1")',
        'open("/tmp/python_analysis_escape", "w")',
    ],
)
def test_python_analysis_rejects_filesystem_and_dynamic_execution_escape_patterns(code: str, monkeypatch):
    monkeypatch.setattr(python_analysis_module, "SecureExecutor", _FakeSecureExecutor)

    with pytest.raises(ToolError, match="not allowed|unsafe"):
        python_analysis_module.python_analysis(code=code)


def test_python_analysis_redacts_and_bounds_executor_output(monkeypatch):
    class _SecretOutputExecutor:
        def __init__(self, timeout, mode):
            self.timeout = timeout
            self.mode = mode

        def execute_securely(self, code, function_name, args, kwargs):
            return SimpleNamespace(
                success=False,
                output="api_key=sk-testsecret1234567890\n" + ("x" * 100),  # pragma: allowlist secret
                error="password=supersecret",
                execution_time=0.456,
            )

    monkeypatch.setattr(python_analysis_module, "SecureExecutor", _SecretOutputExecutor)

    with pytest.raises(ToolError) as exc_info:
        python_analysis_module.python_analysis(code='result = {"a": 1}', max_output_chars=20)

    assert exc_info.value.details["stdout_char_limit"] == 20
    assert exc_info.value.details["stdout_truncated"] is True
    assert "sk-testsecret" not in exc_info.value.details["stdout"]
    assert "password=supersecret" not in exc_info.value.message


def test_python_analysis_rejects_invalid_output_limit():
    with pytest.raises(ToolError, match="max_output_chars must be between"):
        python_analysis_module.python_analysis(code="print('ok')", max_output_chars=0)


def test_python_analysis_bounds_structured_result(monkeypatch):
    class _LargeResultExecutor:
        def __init__(self, timeout, mode):
            self.timeout = timeout
            self.mode = mode

        def execute_securely(self, code, function_name, args, kwargs):
            return SimpleNamespace(
                success=True,
                output="log line\n" + json_result,
                error=None,
                execution_time=0.123,
            )

    json_result = '{"rows":["' + ("x" * 120_000) + '"]}'
    monkeypatch.setattr(python_analysis_module, "SecureExecutor", _LargeResultExecutor)

    resp = python_analysis_module.python_analysis(code='result = {"a": 1}')

    assert resp["status"] == "success"
    assert resp["result"]["truncated"] is True
    assert resp["result"]["original_type"] == "json"
    preview = resp["result"]["preview"]
    marker = re.search(r"\.\.\.<truncated (\d+) chars>$", preview)
    assert len(preview) <= python_analysis_module.MAX_RESULT_CHARS
    assert json_result.startswith(preview[: marker.start()])
    assert resp["result"]["omitted_chars"] == int(marker.group(1)) == len(json_result) - marker.start()
