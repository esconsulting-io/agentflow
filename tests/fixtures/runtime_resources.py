"""Bind a run's resource composition without a database for unit tests."""

from collections.abc import Iterable
from types import SimpleNamespace

from framework.context.tool_context import set_runtime_resources
from framework.services.runtime_resource_catalog import RuntimeResourceCatalog


def bind_runtime_artifact_types_fixture(artifact_types: Iterable[str] | None) -> None:
    """Bind exactly these artifact type names as the run's composition (``None`` unbinds)."""
    if artifact_types is None:
        set_runtime_resources(None)
        return
    set_runtime_resources(
        RuntimeResourceCatalog(skills=[], artifacts=[SimpleNamespace(name=name) for name in artifact_types])
    )
