from pathlib import Path

import pytest

from scripts import check_import_contracts as contracts


def _write(root: Path, rel: str, body: str = "") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    for package in (
        "agentflow_core/config",
        "agentflow_core",
        "agentflow_core/database",
        "agentflow_core/logging",
        "agentflow_core/utils",
        "agentflow_core/app",
    ):
        _write(tmp_path, f"{package}/__init__.py")
    _write(tmp_path, "agentflow_core/app/endpoints/__init__.py")
    _write(tmp_path, "agentflow_core/observability/__init__.py", "import ddtrace\n")
    _write(tmp_path, "agentflow_core/database/connection.py")
    _write(tmp_path, "agentflow_core/utils/clock.py")
    return tmp_path


def _edges(root: Path) -> set[tuple[str, str, str]]:
    return {(v.contract, v.source, v.target) for v in contracts.violations(root)}


def test_clean_tree_has_no_violations(tree: Path) -> None:
    _write(tree, "agentflow_core/config/settings.py", "import os\nfrom agentflow_core.config import tenant_database\n")
    _write(tree, "agentflow_core/config/tenant_database.py")
    _write(tree, "agentflow_core/logging/log.py", "from agentflow_core.utils import clock\n")

    assert _edges(tree) == set()


def test_config_importing_framework_breaks_config_is_leaf(tree: Path) -> None:
    _write(tree, "agentflow_core/config/settings.py", "def f():\n    from agentflow_core.utils.clock import now\n")

    assert ("config-is-leaf", "agentflow_core.config.settings", "agentflow_core.utils.clock") in _edges(tree)


def test_foundation_reaching_database_lazily_or_transitively(tree: Path) -> None:
    _write(tree, "agentflow_core/logging/lazy.py", "def f():\n    from agentflow_core.database.connection import x\n")
    _write(tree, "agentflow_core/utils/loads_db.py", "from agentflow_core.database import connection\n")
    _write(tree, "agentflow_core/logging/via.py", "from agentflow_core.utils import loads_db\n")

    found = _edges(tree)

    assert ("foundation-leaves", "agentflow_core.logging.lazy", "agentflow_core.database.connection") in found
    # agentflow_core.utils is itself constrained, so the edge is reported where utils enters the database.
    assert ("foundation-leaves", "agentflow_core.utils.loads_db", "agentflow_core.database.connection") in found
    assert not any(edge[1] == "agentflow_core.logging.via" for edge in found)


def test_transitive_reach_from_outside_the_foundation(tree: Path) -> None:
    _write(tree, "agentflow_core/services.py", "from agentflow_core.database import connection\n")
    _write(tree, "agentflow_core/logging/log.py", "from agentflow_core import services\n")

    assert ("foundation-leaves", "agentflow_core.logging.log", "agentflow_core.services") in _edges(tree)


def test_endpoint_sqlalchemy_and_vendor_imports(tree: Path) -> None:
    _write(
        tree, "agentflow_core/app/endpoints/items.py", "import sqlalchemy as sa\nfrom sqlalchemy.orm import Session\n"
    )
    _write(tree, "agentflow_core/app/lifespan.py", "def f():\n    import ddtrace\n")

    found = _edges(tree)

    assert ("endpoints-no-sqlalchemy", "agentflow_core.app.endpoints.items", "sqlalchemy") in found
    assert ("observability-vendor-confinement", "agentflow_core.app.lifespan", "ddtrace") in found
    assert not any(edge[1].startswith("agentflow_core.observability") for edge in found)


def test_baseline_only_shrinks(tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write(tree, "agentflow_core/app/endpoints/items.py", "import sqlalchemy\n")
    _write(tree, "agentflow_core/app/endpoints/new.py", "import sqlalchemy\n")
    baseline = tmp_path / "baseline.json"
    contracts.write_baseline(
        {
            "endpoints-no-sqlalchemy": {
                "agentflow_core.app.endpoints.items -> sqlalchemy",
                "agentflow_core.app.endpoints.gone -> sqlalchemy",
            }
        },
        baseline,
    )
    real = contracts.violations
    monkeypatch.setattr(contracts, "BASELINE_PATH", baseline)
    monkeypatch.setattr(contracts, "violations", lambda: real(tree))

    assert contracts.main([]) == 1  # new.py is new; gone.py is stale

    _write(tree, "agentflow_core/app/endpoints/new.py", "")
    assert contracts.main(["--update"]) == 0
    assert contracts.load_baseline(baseline)["endpoints-no-sqlalchemy"] == {
        "agentflow_core.app.endpoints.items -> sqlalchemy"
    }


def test_repository_holds_its_contracts() -> None:
    assert contracts.main([]) == 0
