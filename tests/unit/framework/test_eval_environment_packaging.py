from __future__ import annotations

from fnmatch import fnmatchcase
from pathlib import Path
import tomllib

import pytest

from framework.evals.builtin_environments import builtin_eval_environments

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _runtime_files() -> set[Path]:
    files: set[Path] = set()
    for contribution in builtin_eval_environments():
        files.add(contribution.environment_root / "ENVIRONMENT.json")
        files.update(dataset.scenario_file for dataset in contribution.datasets if dataset.scenario_file is not None)
    return {path.relative_to(_REPO_ROOT) for path in files}


def test_core_wheel_ships_exactly_the_builtin_eval_environment_files() -> None:
    setuptools = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["setuptools"]
    package_patterns = setuptools["packages"]["find"]["include"]
    package_data = setuptools["package-data"]
    runtime_files = _runtime_files()

    shipped: set[Path] = set()
    for package in {path.parts[0] for path in runtime_files}:
        assert any(fnmatchcase(package, pattern) for pattern in package_patterns), package
        for pattern in package_data[package]:
            shipped.update(path.relative_to(_REPO_ROOT) for path in (_REPO_ROOT / package).glob(pattern))

    assert shipped == runtime_files
