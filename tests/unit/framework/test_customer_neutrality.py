"""Core ships no customer-owned client or demo modules."""

from importlib.util import find_spec
from pathlib import Path
import sys

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.fast]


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
