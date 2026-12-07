from __future__ import annotations

import ast
import importlib.util
import json
from pathlib import Path
import sys
import textwrap

_SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_error_envelope.py"
_SPEC = importlib.util.spec_from_file_location("check_error_envelope", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
check_error_envelope = importlib.util.module_from_spec(_SPEC)
sys.modules["check_error_envelope"] = check_error_envelope
_SPEC.loader.exec_module(check_error_envelope)

_SOURCE = textwrap.dedent(
    """
    raise HTTPException(400, detail={"error_code": "bad", "message": "m"})
    raise HTTPException(409, detail={"code": "busy"})
    raise HTTPException(404, detail={"message": "missing"})
    raise HTTPException(404, detail="missing")
    code = response.headers.get("X-AgentFlow-Error-Code")
    code = exc.headers[AGENTFLOW_ERROR_CODE_HEADER]
    headers = {AGENTFLOW_ERROR_CODE_HEADER: "busy"}
    """
)


def _tree_root(tmp_path: Path, relative: str) -> Path:
    path = tmp_path / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_SOURCE, encoding="utf-8")
    return tmp_path


def test_finds_coded_detail_dicts_and_header_reads() -> None:
    tree = ast.parse(_SOURCE)
    assert list(check_error_envelope.detail_code_dicts(tree)) == [2, 3]
    assert sorted(check_error_envelope.header_reads(tree)) == [6, 7]


def test_baseline_holds_counts_and_only_asgi_may_read_the_header(tmp_path: Path) -> None:
    root = _tree_root(tmp_path, "app/endpoints/x.py")
    _tree_root(tmp_path, "app/asgi.py")
    baseline = tmp_path / "baseline.json"

    baseline.write_text(json.dumps({"app/endpoints/x.py": 2, "app/asgi.py": 2}), encoding="utf-8")
    assert check_error_envelope.main([], root=root, baseline_path=baseline) == 1  # x.py reads the header

    (tmp_path / "app/endpoints/x.py").write_text(_SOURCE.replace("code = ", "# "), encoding="utf-8")
    assert check_error_envelope.main([], root=root, baseline_path=baseline) == 0

    baseline.write_text(json.dumps({"app/endpoints/x.py": 1, "app/asgi.py": 2}), encoding="utf-8")
    assert check_error_envelope.main([], root=root, baseline_path=baseline) == 1  # a new coded detail


def test_update_lowers_the_baseline(tmp_path: Path) -> None:
    root = _tree_root(tmp_path, "app/asgi.py")
    baseline = tmp_path / "baseline.json"
    baseline.write_text(json.dumps({"app/asgi.py": 5, "app/gone.py": 1}), encoding="utf-8")

    assert check_error_envelope.main(["--update"], root=root, baseline_path=baseline) == 0
    assert json.loads(baseline.read_text(encoding="utf-8")) == {"app/asgi.py": 2}
