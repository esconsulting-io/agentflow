from __future__ import annotations

from pathlib import Path
import re
import tomllib

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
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


def test_orjson_constraint_rejects_affected_resolutions_and_accepts_current_lock() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    project = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    constraints = map(Requirement, project["tool"]["uv"]["constraint-dependencies"])
    allowed = SpecifierSet()
    for requirement in constraints:
        if requirement.name == "orjson" and requirement.marker is None:
            allowed &= requirement.specifier

    # Before #3399, langsmith 0.8.18 pulled in orjson 3.11.8. Check both
    # inclusive ends of the combined PYSEC ranges as well as that resolution.
    def rejected_versions(packages: list[dict]) -> list[str]:
        return [pkg["version"] for pkg in packages if pkg["name"] == "orjson" and pkg["version"] not in allowed]

    old_resolution = [
        {"name": "langsmith", "version": "0.8.18", "dependencies": [{"name": "orjson"}]},
        {"name": "orjson", "version": "3.11.8"},
    ]
    assert rejected_versions(old_resolution) == ["3.11.8"]
    assert "2.0.10" not in allowed
    assert "3.13.0" not in allowed
    assert "3.13.1" in allowed  # Hypothetical next patch, not a permanent ban.

    lock = tomllib.loads((repo_root / "uv.lock").read_text(encoding="utf-8"))
    assert not rejected_versions(lock["package"])
