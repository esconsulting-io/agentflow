from pathlib import Path

import pytest

from scripts import check_import_contracts as contracts


def _write(root: Path, rel: str, body: str = "") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for package in ("config", "framework", "framework/database", "framework/logging", "framework/utils", "app"):
        _write(tmp_path, f"{package}/__init__.py")
    _write(tmp_path, "app/endpoints/__init__.py")
    _write(tmp_path, "framework/observability/__init__.py", "import ddtrace\n")
    _write(tmp_path, "framework/database/connection.py")
    _write(tmp_path, "framework/utils/clock.py")
    return tmp_path


def _edges(root: Path) -> set[tuple[str, str, str]]:
    return {(v.contract, v.source, v.target) for v in contracts.violations(root)}


def test_clean_tree_has_no_violations(tree: Path) -> None:
    _write(tree, "config/settings.py", "import os\nfrom config import tenant_database\n")
    _write(tree, "config/tenant_database.py")
    _write(tree, "framework/logging/log.py", "from framework.utils import clock\n")

    assert _edges(tree) == set()


def test_config_importing_framework_breaks_config_is_leaf(tree: Path) -> None:
    _write(tree, "config/settings.py", "def f():\n    from framework.utils.clock import now\n")

    assert ("config-is-leaf", "config.settings", "framework.utils.clock") in _edges(tree)


def test_foundation_reaching_database_lazily_or_transitively(tree: Path) -> None:
    _write(tree, "framework/logging/lazy.py", "def f():\n    from framework.database.connection import x\n")
    _write(tree, "framework/utils/loads_db.py", "from framework.database import connection\n")
    _write(tree, "framework/logging/via.py", "from framework.utils import loads_db\n")

    found = _edges(tree)

    assert ("foundation-leaves", "framework.logging.lazy", "framework.database.connection") in found
    # framework.utils is itself constrained, so the edge is reported where utils enters the database.
    assert ("foundation-leaves", "framework.utils.loads_db", "framework.database.connection") in found
    assert not any(edge[1] == "framework.logging.via" for edge in found)


def test_transitive_reach_from_outside_the_foundation(tree: Path) -> None:
    _write(tree, "framework/services.py", "from framework.database import connection\n")
    _write(tree, "framework/logging/log.py", "from framework import services\n")

    assert ("foundation-leaves", "framework.logging.log", "framework.services") in _edges(tree)


def test_endpoint_sqlalchemy_and_vendor_imports(tree: Path) -> None:
    _write(tree, "app/endpoints/items.py", "import sqlalchemy as sa\nfrom sqlalchemy.orm import Session\n")
    _write(tree, "app/lifespan.py", "def f():\n    import ddtrace\n")

    found = _edges(tree)

    assert ("endpoints-no-sqlalchemy", "app.endpoints.items", "sqlalchemy") in found
    assert ("observability-vendor-confinement", "app.lifespan", "ddtrace") in found
    assert not any(edge[1].startswith("framework.observability") for edge in found)


def test_baseline_only_shrinks(tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(tree, "app/endpoints/items.py", "import sqlalchemy\n")
    _write(tree, "app/endpoints/new.py", "import sqlalchemy\n")
    baseline = tmp_path / "baseline.json"
    contracts.write_baseline(
        {"endpoints-no-sqlalchemy": {"app.endpoints.items -> sqlalchemy", "app.endpoints.gone -> sqlalchemy"}},
        baseline,
    )
    real = contracts.violations
    monkeypatch.setattr(contracts, "BASELINE_PATH", baseline)
    monkeypatch.setattr(contracts, "violations", lambda: real(tree))

    assert contracts.main([]) == 1  # new.py is new; gone.py is stale

    _write(tree, "app/endpoints/new.py", "")
    assert contracts.main(["--update"]) == 0
    assert contracts.load_baseline(baseline)["endpoints-no-sqlalchemy"] == {"app.endpoints.items -> sqlalchemy"}


def test_repository_holds_its_contracts() -> None:
    assert contracts.main([]) == 0
