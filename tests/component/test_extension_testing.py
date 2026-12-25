"""Public extension author checks run against real composition in an isolated process."""

from pathlib import Path

import pytest

from agentflow_core.extensions.api.testing import ExtensionCheckError, check_extension


def test_extension_checks_are_isolated_and_only_return_owned_declarations(tmp_path: Path, monkeypatch):
    hello = Path(__file__).resolve().parents[2] / "examples/hello_extension"
    monkeypatch.syspath_prepend(str(hello))
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setenv("DATABASE_URL", "never-inherit")
    monkeypatch.setenv("PARENT_SECRET", "never-inherit")
    monkeypatch.setenv("TEST_LANGUAGE", "English")
    (tmp_path / "sample.py").write_text("""
import os
from hello_extension.extension import extension as hello, register as register_hello
from framework.extensions import (
    AgentFlowExtension, ScopeLevel, SettingsField, SettingsSection,
    register_scope_directory_provider, register_settings_section,
)

class Places:
    scope_levels = (
        ScopeLevel("area", "Area", can_enter=False), ScopeLevel("site", "Site", parent="area", can_enter=True),
    )
    async def list_scope_options(self, **kwargs):
        raise AssertionError("No requests during composition")

def register():
    assert "PARENT_SECRET" not in os.environ and "DATABASE_URL" not in os.environ
    register_hello()
    register_scope_directory_provider("places", Places())
    register_settings_section(SettingsSection("greetings", "Greetings", (
        SettingsField("language", "Language", "text", default=os.environ["TEST_LANGUAGE"]),
    )))
    if os.environ.get("FAIL_CHECK"):
        raise RuntimeError("api_key=hidden-value")

extension = AgentFlowExtension("sample", "1.0.0", register, content_root=hello.content_root)
""")
    card = hello / "hello_extension/content/artifacts/greeting_card"

    monkeypatch.setenv("FAIL_CHECK", "1")
    with pytest.raises(ExtensionCheckError, match="RuntimeError") as error:
        check_extension("sample", pass_env=("TEST_LANGUAGE", "FAIL_CHECK"))
    assert "hidden-value" not in str(error.value)
    result = check_extension("sample", pass_env=("TEST_LANGUAGE",), providers={"scope_directory": "places"})
    assert [(x.id, x.parent, x.can_enter) for x in result.scope_levels("places")] == [
        ("area", None, False),
        ("site", "area", True),
    ]
    assert result.settings_section("greetings").fields[0].default == "English"
    assert result.artifact_view("greeting_card").mdx_source == (card / "VIEW.a2mdx").read_text()
    assert result.artifact_view("greeting_card").example_data["language"] == "French"
    with pytest.raises(KeyError):
        result.artifact_view("chart")


def test_check_timeout_does_not_wait_for_extension_import(tmp_path: Path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / "waiting.py").write_text("import time; time.sleep(60)")
    with pytest.raises(ExtensionCheckError, match="timed out after 0.1 seconds"):
        check_extension("waiting", timeout=0.1)


def test_check_reports_version_and_inactive_providers_without_counting_alternatives(tmp_path: Path, monkeypatch):
    monkeypatch.syspath_prepend(str(tmp_path))
    (tmp_path / "directories.py").write_text("""
from framework.extensions import AgentFlowExtension, register_scope_directory_provider

class Directory:
    async def list_scope_options(self, **kwargs):
        return ()

class Legacy(Directory):
    scope_levels = [{"id": "area", "label": "Area"}]

def register():
    register_scope_directory_provider("empty", Directory())
    register_scope_directory_provider("legacy", Legacy())

extension = AgentFlowExtension("directories", "1.0.0", register=register, requires_core=">=99")
""")
    inactive = check_extension("directories")
    assert inactive.scope_levels("empty") == inactive.scope_levels("legacy") == ()
    assert any("requires Core >=99" in item for item in inactive.warnings)
    for name in ("empty", "legacy"):
        assert any(f"AGENTFLOW_SCOPE_DIRECTORY_PROVIDER={name}" in item for item in inactive.warnings)
    assert all(item in inactive.summary for item in inactive.warnings)
    selected = check_extension("directories", providers={"scope_directory": "legacy"})
    assert not any("AGENTFLOW_SCOPE_DIRECTORY_PROVIDER" in item for item in selected.warnings)
    assert any("requires Core >=99" in item for item in selected.warnings)
    assert any("Directory.scope_levels is missing" in item for item in selected.warnings)
