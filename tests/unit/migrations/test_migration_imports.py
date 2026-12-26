"""Regenerate the historical module allowlist from the locked inputs."""

import ast
from importlib import import_module
import json
import sys

import pytest

from agentflow_core._legacy_names import PREFIXES, new_name
from rules._legacy_names import old_name
from scripts.check_migration_lock import LOCK_PATH, MIGRATIONS_DIR, parse_lock


def historical_names() -> set[str]:
    names = set()
    for path in parse_lock(LOCK_PATH.read_text()):
        source = MIGRATIONS_DIR.parent / path
        if source.suffix == ".json":
            names.update(entry["module"] for entry in json.loads(source.read_text())["frozen_executions"].values())
            continue
        for node in ast.walk(ast.parse(source.read_bytes())):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                if node.module == "migrations":
                    names.update(f"migrations.{alias.name}" for alias in node.names)
                else:
                    names.add(node.module)
            elif isinstance(node, ast.Call) and ast.unparse(node.func) in {
                "import_module",
                "importlib.import_module",
                "__import__",
            }:
                names.add(ast.literal_eval(node.args[0]))
    return {name for name in names if name.split(".")[0] in PREFIXES}


def test_only_locked_names_resolve_and_are_removed_on_failure():
    from agentflow_core._migration_imports import CORE_IMPORTS, migration_imports

    assert historical_names() == CORE_IMPORTS
    before = sys.meta_path.copy()
    with (
        pytest.raises(ModuleNotFoundError, match=old_name("agentflow_core.migrations.schema_contract")),
        migration_imports(),
    ):
        for name in CORE_IMPORTS:
            assert import_module(name) is import_module(new_name(name))
        import_module(old_name("agentflow_core.migrations.schema_contract"))
    assert sys.meta_path == before
    assert not any(key.split(".")[0] == "migrations" for key in sys.modules)
    with pytest.raises(ModuleNotFoundError):
        import_module(old_name("agentflow_core.migrations"))


def test_historical_extension_imports_only_resolve_during_migration():
    from agentflow_core._migration_imports import migration_imports

    module = "agentflow_core.extensions.migrations"
    legacy = old_name(module)
    with migration_imports(extension=True):
        assert import_module(legacy) is import_module(module)
    with pytest.raises(ModuleNotFoundError):
        import_module(legacy)
