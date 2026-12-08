from __future__ import annotations

from pathlib import Path
import re
import tomllib

import pytest


def _project_dependencies() -> set[str]:
    repo_root = Path(__file__).resolve().parents[2]
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    dependencies = pyproject["project"]["dependencies"]
    return {re.split(r"\s*(?:\[|<|>|=|!|~|;)", dependency, maxsplit=1)[0].lower() for dependency in dependencies}


@pytest.mark.parametrize(
    "dependency",
    [
        "litellm",
        "numpy",
        "pandas",
    ],
)
def test_imported_runtime_packages_are_required_dependencies(dependency: str) -> None:
    dependencies = _project_dependencies()

    assert dependency in dependencies


def test_vendor_observability_packages_are_an_optional_extra() -> None:
    """OBS-3: Datadog is the ``[datadog]`` extra, never a core dependency."""
    repo_root = Path(__file__).resolve().parents[2]
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    extra = {
        re.split(r"\s*(?:\[|<|>|=|!|~|;)", item, maxsplit=1)[0].lower()
        for item in pyproject["project"]["optional-dependencies"]["datadog"]
    }

    assert extra == {"datadog", "ddtrace"}
    assert not extra & _project_dependencies()
