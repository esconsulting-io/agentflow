import pytest

from tools.data.python_runner import python_runner

# Mark all tests in this module
pytestmark = [pytest.mark.unit, pytest.mark.smoke]


def test_python_runner_basic(tmp_path):
    code = """
print("hello from runner")
result_value = 2 + 3
print(result_value)
"""
    resp = python_runner(code=code, workspace_dir=str(tmp_path))
    assert resp["status"] == "success"
    assert "hello from runner" in (resp.get("stdout") or "")
    assert "5" in (resp.get("stdout") or "")
    assert resp.get("artifacts") is not None


def test_python_runner_writes_files(tmp_path):
    code = """
with open('outputs/result.txt', 'w') as f:
    f.write('ok')
print('written')
"""
    resp = python_runner(code=code, workspace_dir=str(tmp_path))
    assert resp["status"] == "success"
    assert "written" in (resp.get("stdout") or "")
    files = resp.get("artifacts", {}).get("files", [])
    paths = {f["path"] for f in files}
    assert "outputs/result.txt" in paths


def test_python_runner_injects_files(tmp_path):
    resp = python_runner(
        code="""
import json
with open('data/input.json', 'r') as f:
    obj = json.load(f)
print(obj['a'] + obj['b'])
""",
        workspace_dir=str(tmp_path),
        files={"data/input.json": '{"a": 2, "b": 3}'},
    )
    assert resp["status"] == "success"
    assert "5" in (resp.get("stdout") or "")
