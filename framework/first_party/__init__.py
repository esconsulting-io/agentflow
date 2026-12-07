"""Explicitly selected first-party contributions shipped in the Core distribution."""

from functools import cache
import importlib
from pathlib import Path

from config import settings
from framework.extensions import loader

BRAND_MODULE = "framework.first_party.brand"
MODEL_COUNCIL_MODULE = "framework.first_party.model_council"


def configured_first_party_modules() -> tuple[str, ...]:

    return settings.AGENTFLOW_FIRST_PARTY_MODULES


def first_party_enabled(module_name: str) -> bool:
    """Identify the actual descriptor, including explicit extension-module composition."""
    descriptor = importlib.import_module(module_name).extension
    modules = (*configured_first_party_modules(), *settings.AGENTFLOW_EXTENSION_MODULES)
    return any(loaded.descriptor is descriptor for loaded in loader.discover_extensions(modules).loaded_extensions)


@cache
def default_content_roots() -> tuple[Path, ...]:
    """Selected descriptor roots keep their existing first-party precedence."""
    return tuple(
        loaded.descriptor.content_root
        for loaded in loader.discover_extensions(configured_first_party_modules()).loaded_extensions
        if loaded.descriptor.content_root is not None
    )
