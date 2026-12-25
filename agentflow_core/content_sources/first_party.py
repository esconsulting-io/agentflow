"""Explicitly selected first-party contributions shipped in the Core distribution."""

from functools import cache
import importlib
from pathlib import Path

from agentflow_core.config.settings import settings
from agentflow_core.content_sources import discovery

BRAND_MODULE = "agentflow_core.first_party.brand"


def configured_first_party_modules() -> tuple[str, ...]:
    return settings.AGENTFLOW_FIRST_PARTY_MODULES


def first_party_enabled(module_name: str) -> bool:
    """Identify the actual descriptor, including explicit extension-module composition."""
    descriptor = importlib.import_module(module_name).extension
    modules = (*configured_first_party_modules(), *settings.AGENTFLOW_EXTENSION_MODULES)
    return any(loaded.descriptor is descriptor for loaded in discovery.discover_extensions(modules).loaded_extensions)


@cache
def default_content_roots() -> tuple[Path, ...]:
    """Selected descriptor roots keep their existing first-party precedence."""
    return tuple(
        loaded.descriptor.content_root
        for loaded in discovery.discover_extensions(configured_first_party_modules()).loaded_extensions
        if loaded.descriptor.content_root is not None
    )
