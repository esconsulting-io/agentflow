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


def test_python_runner_rejects_main_filename_escape(tmp_path):
    resp = python_runner(
        code="print('nope')",
        workspace_dir=str(tmp_path),
        filename="../escape.py",
    )

    assert resp["status"] == "error"
    assert "Path traversal attempt blocked" in resp["message"]
    assert not (tmp_path.parent / "escape.py").exists()


def test_python_runner_rejects_injected_file_escape(tmp_path):
    resp = python_runner(
        code="print('nope')",
        workspace_dir=str(tmp_path),
        files={"../escape.txt": "secret"},
    )

    assert resp["status"] == "error"
    assert "Path traversal attempt blocked" in resp["message"]
    assert not (tmp_path.parent / "escape.txt").exists()


def test_python_runner_rejects_blank_filename(tmp_path):
    resp = python_runner(
        code="print('nope')",
        workspace_dir=str(tmp_path),
        filename="",
    )

    assert resp["status"] == "error"
    assert "filename must be a non-empty relative path" in resp["message"]


def test_python_runner_rejects_invalid_timeout(tmp_path):
    resp = python_runner(
        code="print('nope')",
        workspace_dir=str(tmp_path),
        timeout=0,
    )

    assert resp["status"] == "error"
    assert "timeout must be a positive integer" in resp["message"]


def test_python_runner_rejects_invalid_output_limit(tmp_path):
    resp = python_runner(
        code="print('nope')",
        workspace_dir=str(tmp_path),
        max_output_chars=0,
    )

    assert resp["status"] == "error"
    assert "max_output_chars must be a positive integer" in resp["message"]


def test_python_runner_rejects_non_string_injected_file_content(tmp_path):
    resp = python_runner(
        code="print('nope')",
        workspace_dir=str(tmp_path),
        files={"data/input.txt": 123},  # type: ignore[dict-item]
    )

    assert resp["status"] == "error"
    assert "files values must be strings" in resp["message"]
