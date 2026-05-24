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


def test_python_runner_blocks_materialized_file_traversal(tmp_path):
    resp = python_runner(
        code="print('should not run')",
        workspace_dir=str(tmp_path),
        files={"../outside.txt": "nope"},
    )

    assert resp["status"] == "error"
    assert "Path traversal attempt blocked" in resp["message"]
    assert not (tmp_path.parent / "outside.txt").exists()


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


def test_python_runner_redacts_and_bounds_output(tmp_path):
    resp = python_runner(
        code="print('api_key=sk-testsecret1234567890')\nprint('x' * 50)",
        workspace_dir=str(tmp_path),
        max_output_chars=20,
    )

    assert resp["status"] == "success"
    assert "sk-testsecret" not in resp["stdout"]
    assert "api_key=[REDACTED]" in resp["stdout"]
    assert resp["output_char_limit"] == 20
    assert resp["output_truncated"] is True


def test_python_runner_rejects_blank_filename(tmp_path):
    resp = python_runner(
        code="print('nope')",
        workspace_dir=str(tmp_path),
        filename="",
    )

    assert resp["status"] == "error"
    assert "filename must be a non-empty relative path" in resp["message"]


def test_python_runner_rejects_invalid_numeric_limits(tmp_path):
    timeout_response = python_runner(code="print('ok')", workspace_dir=str(tmp_path), timeout=0)
    assert timeout_response["status"] == "error"
    assert "timeout must be between 1 and 300" in timeout_response["message"]

    output_response = python_runner(code="print('ok')", workspace_dir=str(tmp_path), max_output_chars=0)
    assert output_response["status"] == "error"
    assert "max_output_chars must be between 1 and 100000" in output_response["message"]


def test_python_runner_rejects_non_string_injected_file_content(tmp_path):
    resp = python_runner(
        code="print('nope')",
        workspace_dir=str(tmp_path),
        files={"data/input.txt": 123},  # type: ignore[dict-item]
    )

    assert resp["status"] == "error"
    assert "files values must be strings" in resp["message"]


def test_python_runner_rejects_non_mapping_files(tmp_path):
    resp = python_runner(
        code="print('nope')",
        workspace_dir=str(tmp_path),
        files=[],  # type: ignore[arg-type]
    )

    assert resp["status"] == "error"
    assert "files must be a mapping" in resp["message"]


def test_python_runner_rejects_non_bool_save_artifacts(tmp_path):
    resp = python_runner(
        code="print('nope')",
        workspace_dir=str(tmp_path),
        save_artifacts="yes",  # type: ignore[arg-type]
    )

    assert resp["status"] == "error"
    assert "save_artifacts must be true or false" in resp["message"]
