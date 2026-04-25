import sys

import pytest

from framework.tools.discovery import ToolDiscoveryError, import_tool_modules

pytestmark = pytest.mark.unit


def test_import_tool_modules_recurses_into_nested_packages(tmp_path, monkeypatch):
    package_root = tmp_path / "sample_tools"
    nested = package_root / "alpha" / "beta"
    nested.mkdir(parents=True)
    (package_root / "__init__.py").write_text("", encoding="utf-8")
    (package_root / "alpha" / "__init__.py").write_text("", encoding="utf-8")
    (nested / "__init__.py").write_text("", encoding="utf-8")
    (nested / "deep_tool.py").write_text("VALUE = 1\n", encoding="utf-8")
    (nested / "_private_tool.py").write_text("VALUE = 2\n", encoding="utf-8")

    monkeypatch.syspath_prepend(str(tmp_path))

    result = import_tool_modules("sample_tools")

    assert "sample_tools.alpha.beta.deep_tool" in result.loaded_modules
    assert "sample_tools.alpha.beta._private_tool" not in result.loaded_modules
    assert result.failed_modules == {}

    for name in list(sys.modules):
        if name.startswith("sample_tools"):
            sys.modules.pop(name, None)


def test_import_tool_modules_can_report_or_raise_import_failures(tmp_path, monkeypatch):
    package_root = tmp_path / "broken_tools"
    package_root.mkdir()
    (package_root / "__init__.py").write_text("", encoding="utf-8")
    (package_root / "broken.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")

    monkeypatch.syspath_prepend(str(tmp_path))

    result = import_tool_modules("broken_tools", raise_on_failure=False)
    assert result.failed_modules == {"broken_tools.broken": "RuntimeError: boom"}

    with pytest.raises(ToolDiscoveryError, match="broken_tools.broken"):
        import_tool_modules("broken_tools")

    for name in list(sys.modules):
        if name.startswith("broken_tools"):
            sys.modules.pop(name, None)
