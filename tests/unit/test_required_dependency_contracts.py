from __future__ import annotations

from pathlib import Path
import re
import tomllib

import pytest

pytestmark = pytest.mark.unit


def _project_dependencies() -> set[str]:
    repo_root = Path(__file__).resolve().parents[2]
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    dependencies = pyproject["project"]["dependencies"]
    return {re.split(r"\s*(?:\[|<|>|=|!|~|;)", dependency, maxsplit=1)[0].lower() for dependency in dependencies}


@pytest.mark.parametrize(
    "dependency",
    [
        "datadog",
        "ddtrace",
        "litellm",
        "numpy",
        "pandas",
        "restrictedpython",
    ],
)
def test_imported_runtime_packages_are_required_dependencies(dependency: str) -> None:
    dependencies = _project_dependencies()

    assert dependency in dependencies
