from pathlib import Path
import subprocess

import pytest

from scripts import check_dead_code as dead


def test_used_names_cover_imports_attributes_and_keywords(tmp_path: Path) -> None:
    (tmp_path / "ext.py").write_text(
        "from agentflow_core.x import helper as h\nimport agentflow_core.y\nagentflow_core.y.thing(flag=True)\nh()\n",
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


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True)


@pytest.fixture
def rename_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(dead, "ROOT", tmp_path)
    monkeypatch.setattr(dead, "PATHS", ("agentflow_core",))
    monkeypatch.setattr(dead, "BASELINE_PATH", tmp_path / "verification" / "baseline.json")
    dead.BASELINE_PATH.parent.mkdir()
    dead._write_baseline({"agentflow_core/old.py": 1})
    (tmp_path / "agentflow_core").mkdir()
    (tmp_path / "agentflow_core/old.py").write_text("def first(): pass\ndef second(): pass\n")
    (tmp_path / "agentflow_core/caller.py").write_text("first()\n")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", ".")
    _git(
        tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "--no-gpg-sign", "-qm", "base"
    )

    # Isolate the Git and accounting contract from the external vulture installation.
    def scan(root: Path = tmp_path) -> list[dict[str, str]]:
        caller = (root / "agentflow_core/caller.py").read_text()
        module = "agentflow_core/old.py" if (root / "agentflow_core/old.py").exists() else "agentflow_core/new.py"
        return [
            {"path": module, "line": str(line), "message": f"unused function '{name}'"}
            for line, name in enumerate(("first", "second"), start=1)
            if name not in caller
        ]

    monkeypatch.setattr(dead, "candidates", scan)
    _git(tmp_path, "mv", "agentflow_core/old.py", "agentflow_core/new.py")
    return tmp_path


def test_exact_rename_transfers_only_the_existing_findings(rename_repo: Path) -> None:
    assert dead.main([]) == 1
    assert dead.main(["--rename", "agentflow_core/old.py", "agentflow_core/new.py"]) == 0
    assert dead._load_baseline() == {"agentflow_core/new.py": 1}
    assert dead.main([]) == 0


@pytest.mark.parametrize("change", ["copy", "staged", "unstaged", "restored", "swap", "growth", "baseline"])
def test_invalid_rename_leaves_baseline_untouched(rename_repo: Path, change: str) -> None:
    old = rename_repo / "agentflow_core/old.py"
    new = rename_repo / "agentflow_core/new.py"
    if change in {"copy", "restored"}:
        old.write_bytes(new.read_bytes())
        if change == "copy":
            _git(rename_repo, "add", ".")
    elif change in {"staged", "unstaged"}:
        new.write_text(new.read_text() + "# edit\n")
        if change == "staged":
            _git(rename_repo, "add", ".")
    elif change == "baseline":
        dead._write_baseline({"agentflow_core/old.py": 2})
    else:
        (rename_repo / "agentflow_core/caller.py").write_text("second()\n" if change == "swap" else "")
    before = dead.BASELINE_PATH.read_bytes()
    assert dead.main(["--rename", "agentflow_core/old.py", "agentflow_core/new.py"]) == 1
    assert dead.BASELINE_PATH.read_bytes() == before


def test_rename_cannot_be_combined_with_another_update_mode(rename_repo: Path) -> None:
    before = dead.BASELINE_PATH.read_bytes()
    with pytest.raises(SystemExit, match="2"):
        dead.main(["--rename", "agentflow_core/old.py", "agentflow_core/new.py", "--update"])
    assert dead.BASELINE_PATH.read_bytes() == before
