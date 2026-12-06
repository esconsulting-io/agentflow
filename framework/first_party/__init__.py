"""Explicitly selected first-party contributions shipped in the Core distribution."""

from functools import cache
import importlib
from pathlib import Path

from config import settings

BRAND_MODULE = "framework.first_party.brand"
MODEL_COUNCIL_MODULE = "framework.first_party.model_council"


def configured_first_party_modules() -> tuple[str, ...]:

    return settings.AGENTFLOW_FIRST_PARTY_MODULES


def first_party_enabled(module_name: str) -> bool:
    """Identify the actual descriptor, including explicit extension-module composition."""
    from framework.extensions.loader import (  # noqa: PLC0415  # LAYER-1: cycle via framework.extensions.loader
        discover_extensions,
    )

    descriptor = importlib.import_module(module_name).extension
    modules = (*configured_first_party_modules(), *settings.AGENTFLOW_EXTENSION_MODULES)
    return any(loaded.descriptor is descriptor for loaded in discover_extensions(modules).loaded_extensions)


@cache
def default_content_roots() -> tuple[Path, ...]:
    """Selected descriptor roots keep their existing first-party precedence."""
    from framework.extensions.loader import (  # noqa: PLC0415  # LAYER-1: cycle via framework.extensions.loader
        discover_extensions,
    )

    return tuple(
        loaded.descriptor.content_root
        for loaded in discover_extensions(configured_first_party_modules()).loaded_extensions
        if loaded.descriptor.content_root is not None
    )
