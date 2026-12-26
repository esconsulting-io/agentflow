from pathlib import Path

from agentflow_core.extensions.api.testing import check_extension


def test_northwind_extension(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    result = check_extension(
        "northwind_extension.extension",
        providers={"scope_directory": "northwind", "scope_resolver": "northwind", "tenant_mapping": "northwind"},
    )
    assert result.warnings == ()
    assert [(level.id, level.parent, level.can_enter) for level in result.scope_levels("northwind")] == [
        ("region", None, False),
        ("plant", "region", True),
    ]
