from pathlib import Path

import pytest

from scripts import check_dead_code as dead


def test_used_names_cover_imports_attributes_and_keywords(tmp_path: Path) -> None:
    (tmp_path / "ext.py").write_text(
        "from framework.x import helper as h\nimport framework.y\nframework.y.thing(flag=True)\nh()\n",
        encoding="utf-8",
    )

    names = dead._used_names(tmp_path)

    assert {"helper", "thing", "flag", "h", "y"} <= names


def test_ratchet_fails_on_growth_and_update_only_shrinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(dead, "BASELINE_PATH", tmp_path / "baseline.json")
    dead._write_baseline({"a.py": 2, "b.py": 1})
    found = [
        {"path": "a.py", "line": "1", "message": "unused function 'x'", "kind": "function", "name": "x"},
        {"path": "b.py", "line": "1", "message": "unused function 'y'", "kind": "function", "name": "y"},
        {"path": "b.py", "line": "2", "message": "unused function 'z'", "kind": "function", "name": "z"},
    ]
    monkeypatch.setattr(dead, "candidates", lambda: found)

    assert dead.main([]) == 1  # b.py grew 1 -> 2

    found.pop()
    assert dead.main(["--update"]) == 0
    assert dead._load_baseline() == {"a.py": 1, "b.py": 1}
