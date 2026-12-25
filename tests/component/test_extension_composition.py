"""Extension composition through the configured loader path."""

from __future__ import annotations

from collections.abc import Iterator
import sys
from types import ModuleType

import pytest

from agentflow_core.config import settings as config_settings
from agentflow_core.content_sources.registry import ExtensionRegistry, extension_registry
from agentflow_core.extensions import AgentFlowExtension
from agentflow_core.extensions.contributions import (
    extension_contribution_registry,
    register_agent_tool_defaults,
    register_readiness_check,
)
from agentflow_core.extensions.loader import ExtensionLoadError, load_configured_extensions, load_extensions
from agentflow_core.plugins.registry import plugin_registry


@pytest.fixture
def extension_module() -> Iterator[ModuleType]:
    module = ModuleType("composition_probe_extension")
    sys.modules[module.__name__] = module
    contribution_snapshot = extension_contribution_registry.snapshot()
    extension_snapshot = extension_registry.snapshot()
    provider_snapshot = plugin_registry.snapshot()
    try:
        yield module
    finally:
        extension_contribution_registry.restore(contribution_snapshot)
        extension_registry.restore(extension_snapshot)
        plugin_registry.restore(provider_snapshot)
        sys.modules.pop(module.__name__, None)


def test_string_passed_for_a_name_list_fails_extension_registration(extension_module: ModuleType) -> None:
    extension_module.extension = AgentFlowExtension(
        id="composition-probe",
        version="1.0.0",
        register=lambda: register_agent_tool_defaults("MainAgent", "search"),
    )

    before = extension_contribution_registry.agent_tool_defaults()
    with pytest.raises(ExtensionLoadError, match="tool_names must be an iterable of .* not a string"):
        load_extensions([extension_module.__name__], registry=ExtensionRegistry())

    assert extension_contribution_registry.agent_tool_defaults() == before


def test_configured_composition_runs_readiness_checks_once_per_process(
    extension_module: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    readiness_runs: list[str] = []
    extension_module.extension = AgentFlowExtension(
        id="composition-probe",
        version="1.0.0",
        register=lambda: register_readiness_check("composition.probe", lambda: readiness_runs.append("checked")),
    )
    monkeypatch.setattr(config_settings.settings, "AGENTFLOW_EXTENSION_MODULES", [extension_module.__name__])
    monkeypatch.setattr(
        config_settings.settings,
        "AGENTFLOW_FIRST_PARTY_MODULES",
        ("agentflow_core.first_party.brand", "agentflow_core.first_party.model_council"),
    )
    extension_registry.restore(extension_registry.snapshot())

    first = load_configured_extensions()
    second = load_configured_extensions()

    assert [loaded.descriptor.id for loaded in first.loaded_extensions] == [
        "agentflow-brand",
        "agentflow-model-council",
        "composition-probe",
    ]
    assert second is first
    assert readiness_runs == ["checked"]
