"""Core ships no customer-owned client or demo modules and no env-gated bundled skills."""

from importlib.util import find_spec
from pathlib import Path
import sys

import pytest

from framework.skills.document import parse_skill_document

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _import_locations(package: str) -> set[Path]:
    """Every directory a finder on ``sys.meta_path`` searches for ``<package>.*`` submodules."""
    locations: set[Path] = set()
    for finder in sys.meta_path:
        find = getattr(finder, "find_spec", None)
        if find is None:
            continue
        spec = find(package, None)
        if spec is not None and spec.submodule_search_locations:
            locations.update(Path(location) for location in spec.submodule_search_locations)
    return locations


def _importable_submodules(package: str) -> list[str]:
    candidates: set[str] = set()
    for location in _import_locations(package):
        for child in location.iterdir():
            if child.name.startswith(("_", ".")):
                continue
            if child.is_dir():
                candidates.add(child.name)
            elif child.suffix == ".py":
                candidates.add(child.stem)
    return sorted(f"{package}.{name}" for name in candidates if find_spec(f"{package}.{name}") is not None)


@pytest.mark.parametrize("package", ["clients", "demos"])
def test_core_distribution_ships_no_client_or_demo_modules(package: str) -> None:
    assert _importable_submodules(package) == []


def test_bundled_skills_declare_no_env_gate() -> None:
    gated: dict[str, str] = {}
    for skill_md in sorted((_REPO_ROOT / "skills").glob("*/SKILL.md*")):
        if skill_md.parent.name.startswith(("_", ".")):
            continue
        document = parse_skill_document(
            skill_md.read_text(encoding="utf-8"), source_name=skill_md.name, inferred_name=skill_md.parent.name
        )
        if document.enabled_env is not None:
            gated[skill_md.parent.name] = document.enabled_env

    assert gated == {}
